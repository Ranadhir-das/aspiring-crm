from datetime import datetime, time, timedelta
import hashlib
import logging
from uuid import NAMESPACE_DNS, uuid4, uuid5

from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.capabilities import is_caller_capable, is_management_user
from apps.accounts.models import User
from apps.calls.ai_transcription import should_auto_queue_recording
from apps.calls.audio_processing import process_uploaded_audio
from apps.calls.models import Call, CallRecording, IncomingEnquiryCall
from apps.calls.phone import lock_phone_for_creation, matching_lead, normalize_phone, phone_identity
from apps.calls.recordings import enquiry_playback, permitted_enquiry_call
from apps.followups.models import FollowUp
from apps.followups.services import complete_due_followups_for_call
from apps.leads.apostille_leads import is_apostille_caller, is_apostille_lead
from apps.leads.courses import BLOCKED_CONTACT_OUTCOMES, classify_course, validate_course
from apps.leads.models import Lead, LeadAssignmentHistory
from apps.leads.outcomes import apply_website_outcome

from .permissions import CanCreateCall
from .recordings import RecordingUploadSerializer
from .serializers import CallSerializer
from .views import _phone_regex_pattern

logger = logging.getLogger('apps.calls')

OUTCOME_TO_LEAD_STATUS = {
    Call.Outcome.INTERESTED: Lead.Status.INTERESTED,
    Call.Outcome.NOT_INTERESTED: Lead.Status.NOT_INTERESTED,
    Call.Outcome.NO_ANSWER: Lead.Status.NO_ANSWER,
    Call.Outcome.BUSY: Lead.Status.BUSY,
    Call.Outcome.CALL_BACK: Lead.Status.CALL_BACK,
    Call.Outcome.WRONG_NUMBER: Lead.Status.WRONG_NUMBER,
    Call.Outcome.FORWARDED_CALLS: Lead.Status.FORWARDED_CALLS,
    Call.Outcome.NO_CANDIDATE: Lead.Status.NO_CANDIDATE,
    Call.Outcome.DISCONNECTED: Lead.Status.DISCONNECTED,
    Call.Outcome.ADMISSION_DONE: Lead.Status.ADMISSION_DONE,
    Call.Outcome.ALL_WAITING: Lead.Status.ALL_WAITING,
    Call.Outcome.NOT_REACHABLE: Lead.Status.NOT_REACHABLE,
    Call.Outcome.RINGING: Lead.Status.RINGING,
    Call.Outcome.ADMISSION_DONE_BY_OTHER_CONSULTANCY: Lead.Status.ADMISSION_DONE_BY_OTHER_CONSULTANCY,
    Call.Outcome.B2B: Lead.Status.B2B,
    Call.Outcome.CONVERTED: Lead.Status.CONVERTED,
    Call.Outcome.FOLLOW_UP_REQUIRED: Lead.Status.FOLLOW_UP_REQUIRED,
}


def _build_enquiry_summary(qs):
    agg = qs.aggregate(
        total=Count('id'),
        received=Count('id', filter=Q(call_type=IncomingEnquiryCall.CallType.RECEIVED)),
        missed=Count('id', filter=Q(call_type=IncomingEnquiryCall.CallType.MISSED)),
        pending=Count('id', filter=Q(status=IncomingEnquiryCall.Status.PENDING)),
        called_back=Count('id', filter=Q(status=IncomingEnquiryCall.Status.CALLED_BACK)),
        open=Count(
            'id',
            filter=Q(status__in=[IncomingEnquiryCall.Status.PENDING, IncomingEnquiryCall.Status.CALLED_BACK]),
        ),
        resolved=Count('id', filter=Q(status=IncomingEnquiryCall.Status.RESOLVED)),
        ignored=Count('id', filter=Q(status=IncomingEnquiryCall.Status.IGNORED)),
        with_recording=Count(
            'id',
            filter=(~Q(recording_file='') & Q(recording_file__isnull=False)) | Q(linked_call__recording__isnull=False),
        ),
        pending_received=Count(
            'id',
            filter=Q(
                call_type=IncomingEnquiryCall.CallType.RECEIVED,
                status__in=[IncomingEnquiryCall.Status.PENDING, IncomingEnquiryCall.Status.CALLED_BACK],
            ),
        ),
        pending_missed=Count(
            'id',
            filter=Q(
                call_type=IncomingEnquiryCall.CallType.MISSED,
                status__in=[IncomingEnquiryCall.Status.PENDING, IncomingEnquiryCall.Status.CALLED_BACK],
            ),
        ),
    )
    return {
        'all': agg['total'] or 0,
        'received': agg['received'] or 0,
        'missed': agg['missed'] or 0,
        'pending': agg['pending'] or 0,
        'called_back': agg['called_back'] or 0,
        'open': agg['open'] or 0,
        'resolved': agg['resolved'] or 0,
        'ignored': agg['ignored'] or 0,
        'with_recording': agg['with_recording'] or 0,
        'pending_received': agg['pending_received'] or 0,
        'pending_missed': agg['pending_missed'] or 0,
    }


def _copy_enquiry_recording_to_call(enquiry, call):
    """Mirror an enquiry's audio recording onto a CallRecording so CRM Recordings & AI pick it up."""
    if not enquiry.has_own_recording or not call:
        return None
    if CallRecording.objects.filter(call=call).exists():
        return None
    try:
        with enquiry.recording_file.open('rb') as f:
            raw_bytes = f.read()
    except Exception:
        logger.warning('Could not read enquiry recording %s when mirroring to call %s', enquiry.pk, call.pk)
        return None
    if not raw_bytes:
        return None

    ext = enquiry.download_extension or '.m4a'
    rec = CallRecording(
        call=call,
        duration_seconds=enquiry.recording_duration_seconds or enquiry.duration_seconds or 0,
        file_size=len(raw_bytes),
        sha256=enquiry.recording_sha256 or hashlib.sha256(raw_bytes).hexdigest(),
        source_sha256=enquiry.recording_source_sha256 or enquiry.recording_sha256 or hashlib.sha256(raw_bytes).hexdigest(),
        source_type=enquiry.recording_source_type or CallRecording.SourceType.OEM_AUTO_SYNC,
        original_filename=enquiry.recording_original_filename or f'enquiry-{enquiry.pk}{ext}',
        original_format=enquiry.recording_original_format or ext.lstrip('.'),
        content_type=enquiry.recording_content_type or 'audio/mp4',
    )
    if should_auto_queue_recording(rec):
        rec.transcript_status = CallRecording.TranscriptStatus.PENDING
        rec.transcript_priority = 1
    rec.file.save(f'{uuid4().hex}{ext}', ContentFile(raw_bytes), save=False)
    rec.save()
    return rec


def _attach_matching_enquiry_recording_to_call(call):
    """If an INBOUND Call lacks a CallRecording, check whether an IncomingEnquiryCall
    from the same caller/number/timestamp already has an uploaded recording and mirror it.
    Also keeps enquiry.linked_call / created_lead consistent when a number later becomes a Lead.
    """
    if not call or call.direction != Call.Direction.INBOUND:
        return None
    if CallRecording.objects.filter(call=call).exists():
        return None
    phone = call.phone_number or (call.lead.phone if call.lead_id else '')
    identity = phone_identity(phone)
    if len(identity) < 7 or not call.started_at:
        return None

    matching_enq = (
        IncomingEnquiryCall.objects.filter(
            caller_id=call.caller_id,
            phone_identity=identity,
            call_type=IncomingEnquiryCall.CallType.RECEIVED,
            started_at__gte=call.started_at - timedelta(seconds=30),
            started_at__lte=call.started_at + timedelta(seconds=30),
        )
        .exclude(recording_file='')
        .filter(recording_file__isnull=False)
        .order_by('-started_at')
        .first()
    )
    if matching_enq is None:
        return None

    copied = _copy_enquiry_recording_to_call(matching_enq, call)
    enq_updates = []
    if matching_enq.linked_call_id is None:
        matching_enq.linked_call = call
        enq_updates.append('linked_call')
    if matching_enq.created_lead_id is None and call.lead_id is not None:
        matching_enq.created_lead_id = call.lead_id
        enq_updates.append('created_lead')
    if enq_updates:
        matching_enq.save(update_fields=[*enq_updates, 'updated_at'])
    return copied


def _backfill_unlinked_calls_for_lead(caller_id, phone_number, lead, lookback_days=14):
    """Attach any recent unlinked (lead=None) calls for this caller & phone to the resolved Lead,
    and mirror any matching enquiry audio recordings onto those inbound calls so nothing is orphaned.
    """
    if not lead or not caller_id or not phone_number:
        return 0
    pattern = _phone_regex_pattern(phone_number)
    since = timezone.now() - timedelta(days=lookback_days)
    unlinked_qs = Call.objects.filter(
        caller_id=caller_id,
        lead__isnull=True,
        phone_number__regex=pattern,
        started_at__gte=since,
    )
    unlinked_calls = list(unlinked_qs.select_related('recording'))
    if unlinked_calls:
        Call.objects.filter(pk__in=[c.pk for c in unlinked_calls]).update(lead=lead)
        for c in unlinked_calls:
            c.lead = lead
            if c.direction == Call.Direction.INBOUND:
                _attach_matching_enquiry_recording_to_call(c)

    # Also ensure any RECEIVED enquiries with uploaded recordings for this caller/number
    # are mirrored onto their matching INBOUND call on this lead (if any lacks a recording).
    identity = phone_identity(phone_number)
    if len(identity) >= 7:
        enqs_with_audio = list(
            IncomingEnquiryCall.objects.filter(
                caller_id=caller_id,
                phone_identity=identity,
                call_type=IncomingEnquiryCall.CallType.RECEIVED,
                started_at__gte=since,
            )
            .exclude(recording_file='')
            .filter(recording_file__isnull=False)
            .order_by('-started_at')[:10]
        )
        for enq in enqs_with_audio:
            target_call = (
                Call.objects.filter(
                    caller_id=caller_id,
                    direction=Call.Direction.INBOUND,
                    started_at__gte=enq.started_at - timedelta(seconds=30),
                    started_at__lte=enq.started_at + timedelta(seconds=30),
                )
                .filter(Q(lead=lead) | Q(phone_number__regex=pattern))
                .order_by('-started_at')
                .first()
            )
            if target_call is not None:
                if target_call.lead_id is None:
                    target_call.lead = lead
                    target_call.save(update_fields=['lead'])
                _copy_enquiry_recording_to_call(enq, target_call)
    return len(unlinked_calls)


def _find_overlapping_inbound_call(user_id, phone_match_q, started_at, source, device_call_log_id='', candidate_event_id=None):
    """Find an existing INBOUND Call that represents the SAME phone call without collapsing
    distinct rapid back-to-back calls (e.g., dropped call redialed 25 seconds later).
    """
    window_sec = 15 if source == 'CALL_LOG' else 60
    candidates = list(
        Call.objects.select_related('lead', 'caller', 'followup', 'recording')
        .prefetch_related('points_entries')
        .filter(
            caller_id=user_id,
            direction=Call.Direction.INBOUND,
            started_at__gte=started_at - timedelta(seconds=window_sec),
            started_at__lte=started_at + timedelta(seconds=window_sec),
        )
        .filter(phone_match_q)
        .order_by('-started_at')[:10]
    )
    for existing in candidates:
        # Never merge into a call that clearly finished BEFORE this call started
        if existing.duration_seconds > 0 and existing.ended_at:
            if existing.ended_at <= started_at and abs((existing.started_at - started_at).total_seconds()) > 5:
                continue
        # If both carry distinct CallLog-derived client_event_ids and aren't within 5s, treat as distinct calls
        if (
            device_call_log_id
            and candidate_event_id
            and existing.client_event_id
            and existing.client_event_id != candidate_event_id
            and abs((existing.started_at - started_at).total_seconds()) > 5
        ):
            continue
        return existing
    return None


def _classify_lead_ownership(phone, user):
    """Step 2 of the enquiry flow: determine whether `phone` already exists as a CRM Lead."""
    pattern = _phone_regex_pattern(phone)
    matches = list(Lead.objects.filter(phone__regex=pattern).order_by('pk')[:5])
    if not matches:
        return ('new_enquiry', None)

    caller_scoped = is_caller_capable(user) and not is_management_user(user)
    permitted = [
        item for item in matches
        if (
            not caller_scoped
            or (
                item.assigned_caller_id == user.pk
                and (not is_apostille_lead(item) or is_apostille_caller(user))
            )
        )
    ]
    if permitted:
        return ('existing_lead', permitted[0])
    return ('other_owner_lead', None)


def _sync_existing_lead_inbound_call(
    user,
    lead,
    phone,
    started_at,
    ended_at,
    duration_seconds,
    supplied_event_id,
    source,
    device_call_log_id='',
):
    """Keep existing CRM Lead incoming call auto-sync working identically without collapsing
    distinct back-to-back calls or losing already-uploaded enquiry recordings.
    """
    pattern = _phone_regex_pattern(phone)
    identity = phone_identity(phone)
    phone_match_q = Q(phone_number__regex=pattern) | Q(lead=lead)

    deterministic_log_uuid = (
        uuid5(NAMESPACE_DNS, f'vaani-inbound:{user.pk}:{identity}:log:{device_call_log_id}')
        if device_call_log_id
        else None
    )

    existing = None
    if supplied_event_id:
        existing = (
            Call.objects.select_related('lead', 'caller', 'followup', 'recording')
            .prefetch_related('points_entries')
            .filter(caller=user, client_event_id=supplied_event_id)
            .first()
        )
    if existing is None and deterministic_log_uuid:
        existing = (
            Call.objects.select_related('lead', 'caller', 'followup', 'recording')
            .prefetch_related('points_entries')
            .filter(caller=user, client_event_id=deterministic_log_uuid)
            .first()
        )
    if existing is None:
        existing = _find_overlapping_inbound_call(
            user.pk,
            phone_match_q,
            started_at,
            source=source,
            device_call_log_id=device_call_log_id,
            candidate_event_id=supplied_event_id or deterministic_log_uuid,
        )

    if existing is not None:
        updated_fields = []
        if existing.duration_seconds == 0 and duration_seconds > 0:
            existing.duration_seconds = duration_seconds
            existing.ended_at = ended_at
            updated_fields.extend(['duration_seconds', 'ended_at'])
        if existing.lead_id is None and lead is not None:
            existing.lead = lead
            updated_fields.append('lead')
        if updated_fields:
            existing.save(update_fields=updated_fields)
        _attach_matching_enquiry_recording_to_call(existing)
        # Reload recording relation if mirrored just now
        existing = (
            Call.objects.select_related('lead', 'caller', 'followup', 'recording')
            .prefetch_related('points_entries')
            .get(pk=existing.pk)
        )
        return existing, False

    event_id = supplied_event_id or deterministic_log_uuid
    if event_id is None:
        bucket = int(started_at.timestamp()) // 30
        candidate_uuid = uuid5(NAMESPACE_DNS, f'vaani-inbound:{user.pk}:{identity}:{bucket}')
        if not Call.objects.filter(caller=user, client_event_id=candidate_uuid).exists():
            event_id = candidate_uuid
    elif Call.objects.filter(caller=user, client_event_id=event_id).exists():
        event_id = None

    call = Call.objects.create(
        caller=user,
        lead=lead,
        phone_number=phone,
        direction=Call.Direction.INBOUND,
        started_at=started_at,
        ended_at=ended_at,
        duration_seconds=duration_seconds,
        outcome='',
        notes='Incoming callback auto-synced from device.',
        client_event_id=event_id,
    )
    _attach_matching_enquiry_recording_to_call(call)
    call = (
        Call.objects.select_related('lead', 'caller', 'followup', 'recording')
        .prefetch_related('points_entries')
        .get(pk=call.pk)
    )
    logger.info(
        'INBOUND_LEAD_SYNCED_FROM_ENQUIRY_SCAN call_id=%s lead_id=%s caller_id=%s duration=%s source=%s',
        call.pk,
        lead.pk,
        user.pk,
        duration_seconds,
        source,
    )
    return call, True


class IncomingEnquiryCallSerializer(serializers.ModelSerializer):
    caller_name = serializers.SerializerMethodField()
    display_name = serializers.CharField(read_only=True)
    call_type_display = serializers.CharField(source='get_call_type_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    outcome_display = serializers.SerializerMethodField()
    duration_display = serializers.CharField(read_only=True)
    selected_course_label = serializers.CharField(read_only=True)
    has_recording = serializers.BooleanField(read_only=True)
    recording_duration_seconds = serializers.SerializerMethodField()
    recording_duration_display = serializers.CharField(read_only=True)
    recording_url = serializers.SerializerMethodField()
    created_lead_name = serializers.CharField(source='created_lead.name', read_only=True, default=None)
    followup = serializers.SerializerMethodField()

    class Meta:
        model = IncomingEnquiryCall
        fields = [
            'id',
            'caller',
            'caller_name',
            'phone_number',
            'phone_identity',
            'caller_contact_name',
            'student_name',
            'display_name',
            'call_type',
            'call_type_display',
            'status',
            'status_display',
            'started_at',
            'ended_at',
            'duration_seconds',
            'duration_display',
            'device_call_log_id',
            'source',
            'has_recording',
            'recording_duration_seconds',
            'recording_duration_display',
            'recording_url',
            'recording_content_type',
            'recording_original_filename',
            'recording_uploaded_at',
            'outcome',
            'outcome_display',
            'notes',
            'selected_course',
            'selected_course_custom',
            'selected_course_label',
            'expected_admission_year',
            'callback_at',
            'callback_attempts',
            'last_called_back_at',
            'resolved_at',
            'ignored_reason',
            'created_lead',
            'created_lead_name',
            'linked_call',
            'followup',
            'created_at',
            'updated_at',
        ]

    def get_caller_name(self, obj):
        if not obj.caller_id:
            return ''
        return (obj.caller.get_full_name() or obj.caller.username or '').strip()

    def get_outcome_display(self, obj):
        return obj.get_outcome_display() if obj.outcome else ''

    def get_recording_duration_seconds(self, obj):
        return obj.effective_recording_duration if obj.has_recording else 0

    def get_recording_url(self, obj):
        if not obj.has_recording:
            return None
        return reverse('enquiry-call-recording', args=[obj.pk])

    def get_followup(self, obj):
        item = obj.followup
        if not item:
            return None
        return {
            'id': item.pk,
            'scheduled_at': item.scheduled_at,
            'status': item.status,
        }


class EnquiryScanItemSerializer(serializers.Serializer):
    phone_number = serializers.CharField(max_length=40)
    call_type = serializers.ChoiceField(
        choices=IncomingEnquiryCall.CallType.choices,
        default=IncomingEnquiryCall.CallType.RECEIVED,
    )
    started_at = serializers.DateTimeField()
    ended_at = serializers.DateTimeField(required=False, allow_null=True)
    duration_seconds = serializers.IntegerField(min_value=0, max_value=86400, default=0)
    cached_name = serializers.CharField(max_length=200, required=False, allow_blank=True, default='')
    device_call_log_id = serializers.CharField(max_length=64, required=False, allow_blank=True, default='')
    client_event_id = serializers.UUIDField(required=False, allow_null=True)
    source = serializers.ChoiceField(
        choices=[
            ('CALL_LOG', 'Android Call Log'),
            ('CALL_STATE', 'Live Call State'),
            ('MANUAL', 'Manual Entry'),
        ],
        required=False,
        default='CALL_LOG',
    )


class EnquiryScanRequestSerializer(serializers.Serializer):
    calls = EnquiryScanItemSerializer(many=True, allow_empty=True)

    def validate_calls(self, value):
        if len(value) > 100:
            raise serializers.ValidationError('A maximum of 100 calls can be synced per request.')
        return value


class IncomingEnquirySyncView(APIView):
    """Scan & classify device incoming/missed calls:
    1. Existing CRM Lead -> keep working as existing CRM Lead (auto-sync inbound Call if received).
    2. Other caller's Lead -> strictly excluded (privacy & ownership boundary).
    3. New incoming / missed number -> store/update as IncomingEnquiryCall.
    """
    permission_classes = (CanCreateCall,)

    @transaction.atomic
    def post(self, request):
        serializer = EnquiryScanRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Serialize concurrent scan requests per user to avoid race duplicates
        User.objects.select_for_update().get(pk=request.user.pk)

        enquiries_payload = []
        created_count = 0
        existing_count = 0
        existing_crm_synced = []
        existing_crm_count = 0
        existing_crm_other_owner_count = 0
        skipped_invalid_count = 0

        for item in serializer.validated_data['calls']:
            try:
                phone = normalize_phone(item['phone_number'])
            except DRFValidationError:
                skipped_invalid_count += 1
                continue

            identity = phone_identity(phone)
            if len(identity) < 7:
                skipped_invalid_count += 1
                continue

            started_at = item['started_at']
            duration_seconds = int(item.get('duration_seconds') or 0)
            ended_at = item.get('ended_at') or (started_at + timedelta(seconds=duration_seconds))
            if ended_at < started_at:
                ended_at = started_at
            call_type = item.get('call_type') or IncomingEnquiryCall.CallType.RECEIVED
            if call_type == IncomingEnquiryCall.CallType.MISSED:
                duration_seconds = 0
                ended_at = started_at
            cached_name = (item.get('cached_name') or '').strip()[:200]
            device_call_log_id = (item.get('device_call_log_id') or '').strip()[:64]
            supplied_event_id = item.get('client_event_id')
            source = item.get('source') or 'CALL_LOG'

            # Step 2: Check existing CRM Lead first
            classification, matched_lead = _classify_lead_ownership(phone, request.user)
            if classification == 'other_owner_lead':
                existing_crm_other_owner_count += 1
                continue
            if classification == 'existing_lead':
                existing_crm_count += 1
                if call_type == IncomingEnquiryCall.CallType.RECEIVED and duration_seconds > 0:
                    synced_call, created = _sync_existing_lead_inbound_call(
                        request.user,
                        matched_lead,
                        phone,
                        started_at,
                        ended_at,
                        duration_seconds,
                        supplied_event_id,
                        source,
                        device_call_log_id=device_call_log_id,
                    )
                    existing_crm_synced.append({**CallSerializer(synced_call).data, 'created': created})
                continue

            # Step 3: New incoming / missed number -> IncomingEnquiryCall
            existing = None
            base_qs = IncomingEnquiryCall.objects.select_related(
                'caller', 'created_lead', 'linked_call', 'linked_call__recording', 'followup'
            ).filter(caller=request.user)

            if supplied_event_id:
                existing = base_qs.filter(client_event_id=supplied_event_id).first()
            if existing is None and device_call_log_id:
                existing = base_qs.filter(device_call_log_id=device_call_log_id).first()
            if existing is None:
                # Never collapse two calls that have DIFFERENT non-empty Android CallLog IDs,
                # nor collapse a new call that started after an earlier received call already ended.
                fuzzy_window_sec = 15 if source == 'CALL_LOG' else 60
                fuzzy_qs = base_qs.filter(
                    phone_identity=identity,
                    call_type=call_type,
                    started_at__gte=started_at - timedelta(seconds=fuzzy_window_sec),
                    started_at__lte=started_at + timedelta(seconds=fuzzy_window_sec),
                ).order_by('-started_at')
                if device_call_log_id:
                    fuzzy_qs = fuzzy_qs.filter(Q(device_call_log_id='') | Q(device_call_log_id=device_call_log_id))
                for cand in fuzzy_qs[:10]:
                    if (
                        call_type == IncomingEnquiryCall.CallType.RECEIVED
                        and cand.duration_seconds > 0
                        and cand.ended_at
                        and cand.ended_at <= started_at
                        and abs((cand.started_at - started_at).total_seconds()) > 5
                    ):
                        continue
                    existing = cand
                    break

            if existing is not None:
                updated_fields = []
                if existing.duration_seconds == 0 and duration_seconds > 0:
                    existing.duration_seconds = duration_seconds
                    existing.ended_at = ended_at
                    updated_fields.extend(['duration_seconds', 'ended_at'])
                if not existing.caller_contact_name and cached_name:
                    existing.caller_contact_name = cached_name
                    updated_fields.append('caller_contact_name')
                if not existing.device_call_log_id and device_call_log_id:
                    existing.device_call_log_id = device_call_log_id
                    updated_fields.append('device_call_log_id')
                if updated_fields:
                    existing.save(update_fields=[*updated_fields, 'updated_at'])
                existing_count += 1
                enquiries_payload.append({**IncomingEnquiryCallSerializer(existing).data, 'created': False})
                continue

            event_id = supplied_event_id
            if event_id is None:
                bucket = int(started_at.timestamp()) // 30
                seed = f'vaani-enquiry:{request.user.pk}:{identity}:{call_type}:{device_call_log_id or bucket}'
                candidate_uuid = uuid5(NAMESPACE_DNS, seed)
                if not IncomingEnquiryCall.objects.filter(caller=request.user, client_event_id=candidate_uuid).exists():
                    event_id = candidate_uuid

            enquiry = IncomingEnquiryCall.objects.create(
                caller=request.user,
                phone_number=phone,
                phone_identity=identity,
                caller_contact_name=cached_name,
                call_type=call_type,
                status=IncomingEnquiryCall.Status.PENDING,
                started_at=started_at,
                ended_at=ended_at,
                duration_seconds=duration_seconds,
                device_call_log_id=device_call_log_id,
                client_event_id=event_id,
                source=source,
            )
            created_count += 1
            enquiries_payload.append({**IncomingEnquiryCallSerializer(enquiry).data, 'created': True})

        summary = _build_enquiry_summary(IncomingEnquiryCall.objects.filter(caller=request.user))
        return Response(
            {
                'enquiries': enquiries_payload,
                'created_count': created_count,
                'existing_count': existing_count,
                'existing_crm_synced': existing_crm_synced,
                'existing_crm_count': existing_crm_count,
                'existing_crm_other_owner_count': existing_crm_other_owner_count,
                'skipped_invalid_count': skipped_invalid_count,
                'summary': summary,
            },
            status=status.HTTP_200_OK,
        )


def _apply_date_window(qs, request):
    days_param = (request.query_params.get('days') or '').strip().lower()
    start_date_str = (request.query_params.get('start_date') or '').strip()
    end_date_str = (request.query_params.get('end_date') or '').strip()

    tz = timezone.get_current_timezone()
    if start_date_str:
        try:
            start_d = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            qs = qs.filter(started_at__gte=timezone.make_aware(datetime.combine(start_d, time.min), tz))
        except ValueError:
            pass
    if end_date_str:
        try:
            end_d = datetime.strptime(end_date_str, '%Y-%m-%d').date()
            qs = qs.filter(started_at__lte=timezone.make_aware(datetime.combine(end_d, time.max), tz))
        except ValueError:
            pass
    if not start_date_str and not end_date_str and days_param and days_param != 'all':
        try:
            days_int = int(days_param)
            if days_int == 1:
                today_start = timezone.localtime(timezone.now()).replace(hour=0, minute=0, second=0, microsecond=0)
                qs = qs.filter(started_at__gte=today_start)
            elif 1 < days_int <= 365:
                since = timezone.now() - timedelta(days=days_int)
                qs = qs.filter(started_at__gte=since)
        except ValueError:
            pass
    return qs


class IncomingEnquiryListView(APIView):
    permission_classes = (CanCreateCall,)

    def get(self, request):
        base_qs = IncomingEnquiryCall.objects.select_related(
            'caller', 'created_lead', 'linked_call', 'linked_call__recording', 'followup'
        )
        if is_management_user(request.user):
            caller_param = (request.query_params.get('caller') or '').strip()
            if caller_param.isdigit():
                base_qs = base_qs.filter(caller_id=int(caller_param))
        else:
            base_qs = base_qs.filter(caller=request.user)

        scoped_qs = _apply_date_window(base_qs, request)
        counts = _build_enquiry_summary(scoped_qs)

        filtered = scoped_qs
        call_type = (request.query_params.get('call_type') or '').strip().upper()
        if call_type in {IncomingEnquiryCall.CallType.RECEIVED, IncomingEnquiryCall.CallType.MISSED}:
            filtered = filtered.filter(call_type=call_type)

        status_param = (request.query_params.get('status') or '').strip().upper()
        if status_param == 'OPEN':
            filtered = filtered.filter(
                status__in=[IncomingEnquiryCall.Status.PENDING, IncomingEnquiryCall.Status.CALLED_BACK]
            )
        elif status_param in {
            IncomingEnquiryCall.Status.PENDING,
            IncomingEnquiryCall.Status.CALLED_BACK,
            IncomingEnquiryCall.Status.RESOLVED,
            IncomingEnquiryCall.Status.IGNORED,
        }:
            filtered = filtered.filter(status=status_param)

        outcome = (request.query_params.get('outcome') or '').strip().upper()
        if outcome:
            filtered = filtered.filter(outcome=outcome)

        has_rec = (request.query_params.get('has_recording') or '').strip().lower()
        if has_rec in {'1', 'true', 'yes'}:
            filtered = filtered.filter(
                (~Q(recording_file='') & Q(recording_file__isnull=False)) | Q(linked_call__recording__isnull=False)
            )
        elif has_rec in {'0', 'false', 'no'}:
            filtered = filtered.filter(
                (Q(recording_file='') | Q(recording_file__isnull=True)) & Q(linked_call__recording__isnull=True)
            )

        q = (request.query_params.get('q') or '').strip()
        if q:
            filtered = filtered.filter(
                Q(phone_number__icontains=q)
                | Q(phone_identity__icontains=q)
                | Q(student_name__icontains=q)
                | Q(caller_contact_name__icontains=q)
                | Q(notes__icontains=q)
            )

        try:
            limit = int(request.query_params.get('limit') or 150)
            limit = max(1, min(limit, 300))
        except ValueError:
            limit = 150

        items = list(filtered.order_by('-started_at', '-pk')[:limit])
        return Response(
            {
                'results': IncomingEnquiryCallSerializer(items, many=True).data,
                'counts': counts,
                'total_filtered': filtered.count(),
            },
            status=status.HTTP_200_OK,
        )


class IncomingEnquiryDetailView(APIView):
    permission_classes = (CanCreateCall,)

    def get(self, request, enquiry_id):
        enquiry = permitted_enquiry_call(request.user, enquiry_id)
        data = IncomingEnquiryCallSerializer(enquiry).data

        # Build timeline of all enquiry calls & CRM calls for this same phone number & caller
        related_enquiries = list(
            IncomingEnquiryCall.objects.select_related('caller', 'created_lead', 'linked_call', 'linked_call__recording', 'followup')
            .filter(caller_id=enquiry.caller_id, phone_identity=enquiry.phone_identity)
            .order_by('-started_at', '-pk')[:15]
        )
        pattern = _phone_regex_pattern(enquiry.phone_number)
        related_calls = list(
            Call.objects.select_related('lead', 'caller', 'followup', 'recording')
            .filter(caller_id=enquiry.caller_id)
            .filter(Q(phone_number__regex=pattern) | Q(lead__phone__regex=pattern))
            .order_by('-started_at', '-pk')[:15]
        )

        timeline = []
        # Only suppress a Call row from timeline when it is literally the SAME RECEIVED incoming
        # call already represented by an IncomingEnquiryCall row. NEVER suppress OUTBOUND callback calls!
        inbound_linked_call_ids = set()
        received_enq_timestamps = []
        for item in related_enquiries:
            if item.call_type == IncomingEnquiryCall.CallType.RECEIVED:
                if item.linked_call_id:
                    inbound_linked_call_ids.add(item.linked_call_id)
                if item.started_at:
                    received_enq_timestamps.append(item.started_at)
            has_own_or_inbound_rec = bool(item.has_own_recording) or (
                item.call_type == IncomingEnquiryCall.CallType.RECEIVED
                and item.linked_call_id is not None
                and getattr(item.linked_call, 'recording', None) is not None
            )
            timeline.append({
                'kind': 'ENQUIRY',
                'id': item.pk,
                'call_id': item.linked_call_id if item.call_type == IncomingEnquiryCall.CallType.RECEIVED else None,
                'is_current': item.pk == enquiry.pk,
                'call_type': item.call_type,
                'call_type_display': item.get_call_type_display(),
                'status': item.status,
                'status_display': item.get_status_display(),
                'started_at': item.started_at,
                'duration_seconds': item.duration_seconds,
                'duration_display': item.duration_display,
                'outcome': item.outcome,
                'outcome_display': item.get_outcome_display() if item.outcome else '',
                'notes': item.notes,
                'has_recording': has_own_or_inbound_rec,
                'recording_url': reverse('enquiry-call-recording', args=[item.pk]) if has_own_or_inbound_rec else None,
            })

        outbound_callbacks_count = 0
        connected_calls_count = 0
        for item in related_enquiries:
            if item.call_type == IncomingEnquiryCall.CallType.RECEIVED and (item.duration_seconds or 0) > 0:
                connected_calls_count += 1

        for call in related_calls:
            is_inbound = call.direction == Call.Direction.INBOUND
            if is_inbound and call.pk in inbound_linked_call_ids:
                continue
            if is_inbound and call.started_at and any(
                abs((call.started_at - ts).total_seconds()) <= 15 for ts in received_enq_timestamps
            ):
                continue
            if not is_inbound:
                outbound_callbacks_count += 1
            if (call.duration_seconds or 0) > 0:
                connected_calls_count += 1
            has_rec = getattr(call, 'recording', None) is not None
            timeline.append({
                'kind': 'CALL',
                'id': call.pk,
                'call_id': call.pk,
                'is_current': False,
                'call_type': 'OUTBOUND' if not is_inbound else 'INBOUND',
                'call_type_display': call.get_direction_display(),
                'status': 'LOGGED',
                'status_display': call.get_outcome_display() if call.outcome else ('Callback Call' if not is_inbound else 'Incoming Call'),
                'started_at': call.started_at,
                'duration_seconds': call.duration_seconds,
                'duration_display': f'{call.duration_seconds // 60:02d}:{call.duration_seconds % 60:02d}',
                'outcome': call.outcome,
                'outcome_display': call.get_outcome_display() if call.outcome else '',
                'notes': call.notes,
                'has_recording': has_rec,
                'recording_url': reverse('call-recording', args=[call.pk]) if has_rec else None,
            })

        timeline.sort(key=lambda row: row['started_at'], reverse=True)
        return Response(
            {
                **data,
                'total_calls_count': len(timeline),
                'connected_calls_count': connected_calls_count,
                'outbound_callbacks_count': outbound_callbacks_count,
                'call_history_for_number': timeline[:25],
            },
            status=status.HTTP_200_OK,
        )


class IncomingEnquiryRecordingView(APIView):
    permission_classes = (CanCreateCall,)
    parser_classes = (MultiPartParser, FormParser)

    def get(self, request, enquiry_id):
        enquiry = permitted_enquiry_call(request.user, enquiry_id)
        return enquiry_playback(enquiry, request=request)

    def post(self, request, enquiry_id):
        permitted_enquiry_call(request.user, enquiry_id)
        serializer = RecordingUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        file = serializer.validated_data['recording']
        duration = serializer.validated_data['duration_seconds']
        source_type = serializer.validated_data['source_type']
        original_filename = (serializer.validated_data.get('original_filename') or file.name or '')[:255]
        uploaded_size = file.size

        raw_digest = hashlib.sha256()
        for chunk in file.chunks():
            raw_digest.update(chunk)
        source_checksum = raw_digest.hexdigest()
        file.seek(0)

        existing_fast = IncomingEnquiryCall.objects.filter(pk=enquiry_id).first()
        if existing_fast and existing_fast.has_own_recording:
            matches = (
                existing_fast.recording_sha256 == source_checksum
                or (existing_fast.recording_source_sha256 and existing_fast.recording_source_sha256 == source_checksum)
            )
            if matches:
                return Response(
                    {
                        'enquiry_id': existing_fast.pk,
                        'has_recording': True,
                        'recording_duration_seconds': existing_fast.recording_duration_seconds,
                        'recording_url': reverse('enquiry-call-recording', args=[existing_fast.pk]),
                        'sha256': existing_fast.recording_sha256,
                        'file_size': existing_fast.recording_file_size,
                    },
                    status=status.HTTP_200_OK,
                )
            return Response(
                {'detail': 'This enquiry call already has a different recording attached.'},
                status=status.HTTP_409_CONFLICT,
            )

        processed = process_uploaded_audio(file, file.name)
        stored_bytes = processed.data
        stored_checksum = hashlib.sha256(stored_bytes).hexdigest()
        stored_size = len(stored_bytes)
        final_duration = duration if duration > 0 else (processed.probed_duration_seconds or 0)

        saved_name = None
        storage_ref = None
        try:
            with transaction.atomic():
                enquiry = permitted_enquiry_call(request.user, enquiry_id, lock=True)
                if enquiry.has_own_recording:
                    matches = (
                        enquiry.recording_sha256 == stored_checksum
                        or (enquiry.recording_source_sha256 and enquiry.recording_source_sha256 == source_checksum)
                    )
                    if matches:
                        return Response(
                            {
                                'enquiry_id': enquiry.pk,
                                'has_recording': True,
                                'recording_duration_seconds': enquiry.recording_duration_seconds,
                                'recording_url': reverse('enquiry-call-recording', args=[enquiry.pk]),
                                'sha256': enquiry.recording_sha256,
                                'file_size': enquiry.recording_file_size,
                            },
                            status=status.HTTP_200_OK,
                        )
                    return Response(
                        {'detail': 'This enquiry call already has a different recording attached.'},
                        status=status.HTTP_409_CONFLICT,
                    )

                enquiry.recording_file.save(f'{uuid4().hex}{processed.extension}', ContentFile(stored_bytes), save=False)
                saved_name = enquiry.recording_file.name
                storage_ref = enquiry.recording_file.storage
                enquiry.recording_duration_seconds = final_duration
                enquiry.recording_file_size = stored_size
                enquiry.recording_sha256 = stored_checksum
                enquiry.recording_source_sha256 = source_checksum
                enquiry.recording_source_type = source_type
                enquiry.recording_original_filename = original_filename
                enquiry.recording_original_format = processed.original_format
                enquiry.recording_content_type = processed.content_type
                enquiry.recording_uploaded_at = timezone.now()
                if enquiry.duration_seconds == 0 and final_duration > 0:
                    enquiry.duration_seconds = final_duration
                enquiry.save(
                    update_fields=[
                        'recording_file',
                        'recording_duration_seconds',
                        'recording_file_size',
                        'recording_sha256',
                        'recording_source_sha256',
                        'recording_source_type',
                        'recording_original_filename',
                        'recording_original_format',
                        'recording_content_type',
                        'recording_uploaded_at',
                        'duration_seconds',
                        'updated_at',
                    ]
                )
                # Mirror to matching INBOUND Call (preferring the actual inbound call over an outbound callback)
                target_call = None
                if enquiry.linked_call_id and enquiry.linked_call.direction == Call.Direction.INBOUND:
                    target_call = enquiry.linked_call
                else:
                    pattern = _phone_regex_pattern(enquiry.phone_number)
                    target_call = (
                        Call.objects.filter(
                            caller_id=enquiry.caller_id,
                            direction=Call.Direction.INBOUND,
                            started_at__gte=enquiry.started_at - timedelta(seconds=30),
                            started_at__lte=enquiry.started_at + timedelta(seconds=30),
                        )
                        .filter(Q(phone_number__regex=pattern) | (Q(lead_id=enquiry.created_lead_id) if enquiry.created_lead_id else Q()))
                        .order_by('-started_at')
                        .first()
                    )
                if target_call is None and enquiry.linked_call_id:
                    target_call = enquiry.linked_call
                if target_call is not None:
                    _copy_enquiry_recording_to_call(enquiry, target_call)
            return Response(
                {
                    'enquiry_id': enquiry.pk,
                    'has_recording': True,
                    'recording_duration_seconds': enquiry.recording_duration_seconds,
                    'recording_url': reverse('enquiry-call-recording', args=[enquiry.pk]),
                    'sha256': enquiry.recording_sha256,
                    'file_size': enquiry.recording_file_size,
                    'uploaded_file_size': uploaded_size,
                    'transcoded': processed.transcoded,
                },
                status=status.HTTP_201_CREATED,
            )
        except Exception:
            if saved_name and storage_ref:
                try:
                    storage_ref.delete(saved_name)
                except Exception:
                    pass
            raise


class IncomingEnquiryCallbackAttemptView(APIView):
    """Record that the caller placed a callback (1st, 2nd, 3rd...) for this enquiry."""
    permission_classes = (CanCreateCall,)

    @transaction.atomic
    def post(self, request, enquiry_id):
        enquiry = permitted_enquiry_call(request.user, enquiry_id, lock=True)
        enquiry.callback_attempts = int(enquiry.callback_attempts or 0) + 1
        enquiry.last_called_back_at = timezone.now()
        updated = ['callback_attempts', 'last_called_back_at', 'updated_at']
        if enquiry.status == IncomingEnquiryCall.Status.PENDING:
            enquiry.status = IncomingEnquiryCall.Status.CALLED_BACK
            updated.append('status')

        call_id = request.data.get('call_id') if isinstance(request.data, dict) else None
        if call_id:
            linked = Call.objects.filter(pk=call_id, caller_id=enquiry.caller_id).first()
            if linked:
                enquiry.linked_call = linked
                updated.append('linked_call')

        enquiry.save(update_fields=updated)
        return Response(IncomingEnquiryCallSerializer(enquiry).data, status=status.HTTP_200_OK)


class EnquiryCallbackCompleteInputSerializer(serializers.Serializer):
    started_at = serializers.DateTimeField()
    ended_at = serializers.DateTimeField(required=False, allow_null=True)
    duration_seconds = serializers.IntegerField(min_value=0, max_value=86400, default=0)
    client_event_id = serializers.UUIDField(required=False, allow_null=True)
    notes = serializers.CharField(required=False, allow_blank=True, default='', max_length=4000)
    increment_attempt = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        started_at = attrs['started_at']
        ended_at = attrs.get('ended_at')
        duration_seconds = int(attrs.get('duration_seconds') or 0)
        if ended_at is None:
            ended_at = started_at + timedelta(seconds=duration_seconds)
        elif ended_at < started_at:
            ended_at = started_at
        attrs['ended_at'] = ended_at
        attrs['duration_seconds'] = duration_seconds
        return attrs


class IncomingEnquiryCallbackCompleteView(APIView):
    """Log each completed outbound callback from an Incoming/Missed Enquiry as a real OUTBOUND Call.

    Ensures calling back 2 or 3 times creates 2 or 3 separate Call records with exact
    timestamps, durations, and recording upload targets instead of losing callbacks.
    """
    permission_classes = (CanCreateCall,)

    @transaction.atomic
    def post(self, request, enquiry_id):
        enquiry = permitted_enquiry_call(request.user, enquiry_id, lock=True)
        User.objects.select_for_update().get(pk=enquiry.caller_id)

        serializer = EnquiryCallbackCompleteInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        started_at = data['started_at']
        ended_at = data['ended_at']
        duration_seconds = data['duration_seconds']
        client_event_id = data.get('client_event_id')
        notes = (data.get('notes') or '').strip()
        increment_attempt = bool(data.get('increment_attempt', False))

        # Idempotency check on client_event_id
        if client_event_id:
            existing_call = (
                Call.objects.select_related('lead', 'caller', 'followup', 'recording')
                .prefetch_related('points_entries')
                .filter(caller_id=enquiry.caller_id, client_event_id=client_event_id)
                .first()
            )
            if existing_call is not None:
                return Response(
                    {
                        'enquiry': IncomingEnquiryCallSerializer(enquiry).data,
                        'call': CallSerializer(existing_call).data,
                        'call_id': existing_call.pk,
                        'created': False,
                    },
                    status=status.HTTP_200_OK,
                )

        # Resolve any existing Lead for this phone if enquiry doesn't have created_lead yet
        lead = enquiry.created_lead
        if lead is None:
            try:
                lead = matching_lead(enquiry.phone_number, enquiry.caller)
            except Exception:
                lead = None

        call = Call.objects.create(
            caller=enquiry.caller,
            lead=lead,
            phone_number=enquiry.phone_number,
            direction=Call.Direction.OUTBOUND,
            started_at=started_at,
            ended_at=ended_at,
            duration_seconds=duration_seconds,
            outcome='',
            notes=notes or 'Callback on incoming enquiry.',
            client_event_id=client_event_id,
        )

        # Count all outbound callback calls placed for this number since the enquiry arrived
        pattern = _phone_regex_pattern(enquiry.phone_number)
        outbound_count = Call.objects.filter(
            caller_id=enquiry.caller_id,
            direction=Call.Direction.OUTBOUND,
            started_at__gte=enquiry.started_at - timedelta(seconds=5),
        ).filter(Q(phone_number__regex=pattern) | (Q(lead=lead) if lead else Q())).count()

        updated = ['last_called_back_at', 'updated_at']
        if enquiry.last_called_back_at is None or ended_at > enquiry.last_called_back_at:
            enquiry.last_called_back_at = ended_at
        new_attempts = int(enquiry.callback_attempts or 0) + (1 if increment_attempt else 0)
        new_attempts = max(new_attempts, outbound_count)
        if new_attempts != int(enquiry.callback_attempts or 0):
            enquiry.callback_attempts = new_attempts
            updated.append('callback_attempts')
        if enquiry.status == IncomingEnquiryCall.Status.PENDING:
            enquiry.status = IncomingEnquiryCall.Status.CALLED_BACK
            updated.append('status')
        if lead is not None and enquiry.created_lead_id is None:
            enquiry.created_lead = lead
            updated.append('created_lead')
        # For MISSED enquiries, link the latest callback if none linked yet; for RECEIVED keep original inbound link
        if enquiry.call_type == IncomingEnquiryCall.CallType.MISSED and enquiry.linked_call_id is None:
            enquiry.linked_call = call
            updated.append('linked_call')
        enquiry.save(update_fields=updated)

        logger.info(
            'ENQUIRY_CALLBACK_COMPLETED enquiry_id=%s call_id=%s lead_id=%s caller_id=%s duration=%s attempts=%s',
            enquiry.pk,
            call.pk,
            lead.pk if lead else None,
            enquiry.caller_id,
            duration_seconds,
            enquiry.callback_attempts,
        )
        return Response(
            {
                'enquiry': IncomingEnquiryCallSerializer(enquiry).data,
                'call': CallSerializer(call).data,
                'call_id': call.pk,
                'created': True,
            },
            status=status.HTTP_201_CREATED,
        )


class EnquiryOutcomeInputSerializer(serializers.Serializer):
    outcome = serializers.ChoiceField(choices=Call.Outcome.choices)
    notes = serializers.CharField(required=False, allow_blank=True, default='', max_length=4000)
    student_name = serializers.CharField(required=False, allow_blank=True, default='', max_length=200)
    selected_course = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=20)
    selected_course_custom = serializers.CharField(required=False, allow_blank=True, default='', max_length=150)
    expected_admission_year = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=9999)
    callback_at = serializers.DateTimeField(required=False, allow_null=True)
    create_lead = serializers.BooleanField(required=False, default=False)
    call_id = serializers.IntegerField(required=False, allow_null=True)
    callback_started_at = serializers.DateTimeField(required=False, allow_null=True)
    callback_ended_at = serializers.DateTimeField(required=False, allow_null=True)
    callback_duration_seconds = serializers.IntegerField(required=False, allow_null=True, min_value=0, max_value=86400)
    callback_client_event_id = serializers.UUIDField(required=False, allow_null=True)
    resolve_related_missed = serializers.BooleanField(required=False, default=True)


class IncomingEnquiryOutcomeView(APIView):
    """Save call outcome, notes, optional follow-up & optional CRM Lead conversion for an enquiry call."""
    permission_classes = (CanCreateCall,)

    @transaction.atomic
    def post(self, request, enquiry_id):
        enquiry = permitted_enquiry_call(request.user, enquiry_id, lock=True)
        User.objects.select_for_update().get(pk=enquiry.caller_id)

        serializer = EnquiryOutcomeInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        outcome = data['outcome']
        notes = (data.get('notes') or '').strip()
        student_name = (data.get('student_name') or '').strip()
        callback_at = data.get('callback_at')
        create_lead_requested = bool(data.get('create_lead', False))
        selected_course = (data.get('selected_course') or '').strip() or None
        selected_course_custom = (data.get('selected_course_custom') or '').strip()
        expected_admission_year = data.get('expected_admission_year')

        caller_scoped = is_caller_capable(request.user) and not is_management_user(request.user)
        if outcome == Call.Outcome.ADMISSION_DONE and caller_scoped:
            return Response(
                {
                    'detail': (
                        'Callers are not allowed to mark leads as Admitted or submit Admission Done outcome. '
                        'Admission is an admin-only operation.'
                    )
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        if outcome in {Call.Outcome.CONVERTED, Call.Outcome.FOLLOW_UP_REQUIRED}:
            return Response(
                {'outcome': 'This outcome is only available for Apostille leads.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if outcome == Call.Outcome.CALL_BACK and callback_at is None:
            return Response(
                {'callback_at': 'Callback date and time are required when outcome is Call Back.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if outcome in BLOCKED_CONTACT_OUTCOMES and callback_at is not None:
            return Response(
                {'callback_at': 'Follow-up is not allowed for this outcome.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if outcome == Call.Outcome.INTERESTED:
            try:
                selected_course, selected_course_custom = validate_course(selected_course, selected_course_custom)
            except ValueError as exc:
                return Response({'selected_course': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            if not expected_admission_year:
                return Response(
                    {'expected_admission_year': 'Enter a valid admission year (1-9999).'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        elif selected_course:
            try:
                selected_course, selected_course_custom = validate_course(selected_course, selected_course_custom)
            except ValueError as exc:
                return Response({'selected_course': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()
        should_create_or_link_lead = create_lead_requested or outcome == Call.Outcome.INTERESTED

        # Resolve or create Lead
        lead = enquiry.created_lead
        lead_created = False
        if lead is None and should_create_or_link_lead:
            lock_phone_for_creation(enquiry.phone_number)
            try:
                lead = matching_lead(enquiry.phone_number, enquiry.caller)
            except Exception:
                lead = None
            if lead is not None:
                lead = Lead.objects.select_for_update().get(pk=lead.pk)
            else:
                final_name = student_name or enquiry.student_name or enquiry.caller_contact_name or enquiry.phone_number
                lead = Lead(
                    name=final_name,
                    phone=enquiry.phone_number,
                    source='Incoming Enquiry Call',
                    assigned_caller=enquiry.caller,
                    assigned_at=now,
                    preferred_course=selected_course,
                    preferred_course_custom=selected_course_custom,
                    notes=notes,
                )
                lead._changed_by = request.user
                lead.save()
                LeadAssignmentHistory.objects.create(
                    lead=lead,
                    new_caller=enquiry.caller,
                    assigned_by=request.user,
                    reason='Lead saved from Incoming Enquiry Call',
                )
                lead_created = True
        elif lead is not None:
            lead = Lead.objects.select_for_update().get(pk=lead.pk)
            if student_name and (lead.name == lead.phone or not lead.name):
                lead.name = student_name
                lead._changed_by = request.user
                lead.save(update_fields=['name', 'updated_at'])

        # Link or create Call record(s) without duplicating the original INBOUND call
        # or losing/overwriting multiple outbound callback calls.
        classification = (
            classify_course(lead, selected_course, selected_course_custom)
            if outcome == Call.Outcome.INTERESTED and not is_apostille_lead(lead)
            else ''
        )
        pattern = _phone_regex_pattern(enquiry.phone_number)
        phone_match_q = Q(phone_number__regex=pattern)
        if lead is not None:
            phone_match_q |= Q(lead=lead)

        supplied_call_id = data.get('call_id')
        cb_started_at = data.get('callback_started_at')
        cb_ended_at = data.get('callback_ended_at')
        cb_duration = data.get('callback_duration_seconds')
        cb_event_id = data.get('callback_client_event_id')

        # 1. If a fallback callback payload arrived (e.g. offline when callback ended), ensure that OUTBOUND Call exists
        callback_call = None
        if supplied_call_id:
            callback_call = Call.objects.filter(pk=supplied_call_id, caller_id=enquiry.caller_id).first()
        if callback_call is None and cb_event_id:
            callback_call = Call.objects.filter(caller_id=enquiry.caller_id, client_event_id=cb_event_id).first()
        if callback_call is None and cb_started_at is not None:
            dur = int(cb_duration or 0)
            end_dt = cb_ended_at if (cb_ended_at and cb_ended_at >= cb_started_at) else (cb_started_at + timedelta(seconds=dur))
            callback_call = Call.objects.create(
                caller=enquiry.caller,
                lead=lead,
                phone_number=enquiry.phone_number,
                direction=Call.Direction.OUTBOUND,
                started_at=cb_started_at,
                ended_at=end_dt,
                duration_seconds=dur,
                outcome=outcome,
                notes=notes,
                selected_course=selected_course if outcome == Call.Outcome.INTERESTED else None,
                selected_course_custom=selected_course_custom if outcome == Call.Outcome.INTERESTED else '',
                expected_admission_year=expected_admission_year if outcome == Call.Outcome.INTERESTED else None,
                course_classification=classification,
                client_event_id=cb_event_id,
            )

        # If caller recently completed an outbound callback on this enquiry that has no outcome yet, pick it
        if callback_call is None:
            callback_call = (
                Call.objects.filter(
                    caller_id=enquiry.caller_id,
                    direction=Call.Direction.OUTBOUND,
                    outcome='',
                    started_at__gte=enquiry.started_at - timedelta(seconds=5),
                )
                .filter(phone_match_q)
                .order_by('-started_at', '-pk')
                .first()
            )

        inbound_call = None
        if enquiry.call_type == IncomingEnquiryCall.CallType.RECEIVED:
            # Find or create the original INBOUND Call (deduped against IncomingCallsSyncView!)
            if enquiry.linked_call_id and enquiry.linked_call.direction == Call.Direction.INBOUND:
                inbound_call = enquiry.linked_call
            if inbound_call is None:
                inbound_call = (
                    Call.objects.filter(
                        caller_id=enquiry.caller_id,
                        direction=Call.Direction.INBOUND,
                        started_at__gte=enquiry.started_at - timedelta(seconds=15),
                        started_at__lte=enquiry.started_at + timedelta(seconds=15),
                    )
                    .filter(phone_match_q)
                    .order_by('-started_at', '-pk')
                    .first()
                )
            if inbound_call is None:
                inbound_call = Call.objects.create(
                    caller=enquiry.caller,
                    lead=lead,
                    phone_number=enquiry.phone_number,
                    direction=Call.Direction.INBOUND,
                    started_at=enquiry.started_at,
                    ended_at=enquiry.ended_at or (enquiry.started_at + timedelta(seconds=enquiry.duration_seconds)),
                    duration_seconds=enquiry.duration_seconds,
                    outcome='' if callback_call is not None else outcome,
                    notes='' if callback_call is not None else notes,
                    selected_course=(selected_course if outcome == Call.Outcome.INTERESTED and callback_call is None else None),
                    selected_course_custom=(selected_course_custom if outcome == Call.Outcome.INTERESTED and callback_call is None else ''),
                    expected_admission_year=(expected_admission_year if outcome == Call.Outcome.INTERESTED and callback_call is None else None),
                    course_classification=(classification if callback_call is None else ''),
                )
            else:
                inbound_updates = []
                if lead is not None and inbound_call.lead_id is None:
                    inbound_call.lead = lead
                    inbound_updates.append('lead')
                if inbound_call.duration_seconds == 0 and enquiry.duration_seconds > 0:
                    inbound_call.duration_seconds = enquiry.duration_seconds
                    inbound_call.ended_at = enquiry.ended_at or (enquiry.started_at + timedelta(seconds=enquiry.duration_seconds))
                    inbound_updates.extend(['duration_seconds', 'ended_at'])
                if callback_call is None:
                    inbound_call.outcome = outcome
                    inbound_call.notes = notes
                    inbound_call.selected_course = selected_course if outcome == Call.Outcome.INTERESTED else None
                    inbound_call.selected_course_custom = selected_course_custom if outcome == Call.Outcome.INTERESTED else ''
                    inbound_call.expected_admission_year = expected_admission_year if outcome == Call.Outcome.INTERESTED else None
                    inbound_call.course_classification = classification
                    inbound_updates.extend([
                        'outcome',
                        'notes',
                        'selected_course',
                        'selected_course_custom',
                        'expected_admission_year',
                        'course_classification',
                    ])
                if inbound_updates:
                    inbound_call.save(update_fields=inbound_updates)

            # Mirror incoming enquiry audio directly onto the INBOUND Call
            if enquiry.has_own_recording:
                _copy_enquiry_recording_to_call(enquiry, inbound_call)

        if callback_call is not None:
            callback_call.lead = lead or callback_call.lead
            callback_call.outcome = outcome
            callback_call.notes = notes
            callback_call.selected_course = selected_course if outcome == Call.Outcome.INTERESTED else None
            callback_call.selected_course_custom = selected_course_custom if outcome == Call.Outcome.INTERESTED else ''
            callback_call.expected_admission_year = expected_admission_year if outcome == Call.Outcome.INTERESTED else None
            callback_call.course_classification = classification
            callback_call.save(
                update_fields=[
                    'lead',
                    'outcome',
                    'notes',
                    'selected_course',
                    'selected_course_custom',
                    'expected_admission_year',
                    'course_classification',
                ]
            )
            linked_call = callback_call
        elif inbound_call is not None:
            linked_call = inbound_call
        elif enquiry.linked_call_id:
            linked_call = enquiry.linked_call
            linked_call.lead = lead or linked_call.lead
            linked_call.outcome = outcome
            linked_call.notes = notes
            linked_call.selected_course = selected_course if outcome == Call.Outcome.INTERESTED else None
            linked_call.selected_course_custom = selected_course_custom if outcome == Call.Outcome.INTERESTED else ''
            linked_call.expected_admission_year = expected_admission_year if outcome == Call.Outcome.INTERESTED else None
            linked_call.course_classification = classification
            linked_call.save(
                update_fields=[
                    'lead',
                    'outcome',
                    'notes',
                    'selected_course',
                    'selected_course_custom',
                    'expected_admission_year',
                    'course_classification',
                ]
            )
        else:
            fallback_start = enquiry.last_called_back_at or enquiry.started_at
            linked_call = Call.objects.create(
                caller=enquiry.caller,
                lead=lead,
                phone_number=enquiry.phone_number,
                direction=Call.Direction.OUTBOUND,
                started_at=fallback_start,
                ended_at=fallback_start,
                duration_seconds=0,
                outcome=outcome,
                notes=notes,
                selected_course=selected_course if outcome == Call.Outcome.INTERESTED else None,
                selected_course_custom=selected_course_custom if outcome == Call.Outcome.INTERESTED else '',
                expected_admission_year=expected_admission_year if outcome == Call.Outcome.INTERESTED else None,
                course_classification=classification,
            )

        # Propagate recording onto linked_call if not already mirrored onto inbound_call
        if enquiry.has_own_recording and inbound_call is None:
            _copy_enquiry_recording_to_call(enquiry, linked_call)

        # Backfill lead onto ALL prior/callback unlinked calls for this phone so Lead 360 shows every call & recording
        if lead is not None:
            _backfill_unlinked_calls_for_lead(enquiry.caller_id, enquiry.phone_number, lead)

        # Sync Lead status & workload
        new_status = OUTCOME_TO_LEAD_STATUS.get(outcome)
        if new_status and lead is not None:
            prev_status = lead.status
            should_eval = prev_status != new_status and (
                prev_status == Lead.Status.PENDING or new_status == Lead.Status.PENDING
            )
            lead.status = new_status
            if notes:
                lead.notes = notes
            if selected_course and not lead.preferred_course:
                lead.preferred_course = selected_course
                lead.preferred_course_custom = selected_course_custom
            lead._changed_by = request.user
            lead._workload_should_evaluate = False
            lead._workload_callers_to_eval = set()
            lead.save(update_fields=['status', 'notes', 'preferred_course', 'preferred_course_custom', 'updated_at'])
            if lead.assigned_caller_id and should_eval:
                try:
                    from apps.leads.workload import evaluate_caller_workload
                    evaluate_caller_workload(enquiry.caller)
                except Exception as exc:
                    logger.exception('Failed to evaluate caller workload after enquiry outcome: %s', exc)

        complete_due_followups_for_call(linked_call)
        apply_website_outcome(lead, linked_call, callback_at=callback_at)

        followup = enquiry.followup
        if callback_at:
            if followup is not None:
                followup.scheduled_at = callback_at
                followup.notes = notes
                followup.lead = lead or followup.lead
                followup.call = linked_call
                followup.save(update_fields=['scheduled_at', 'notes', 'lead', 'call'])
            else:
                followup = FollowUp.objects.create(
                    lead=lead,
                    caller=enquiry.caller,
                    call=linked_call,
                    phone_number=enquiry.phone_number,
                    scheduled_at=callback_at,
                    notes=notes,
                )

        # Save resolved enquiry state
        if student_name:
            enquiry.student_name = student_name
        enquiry.outcome = outcome
        enquiry.notes = notes
        enquiry.selected_course = selected_course
        enquiry.selected_course_custom = selected_course_custom
        enquiry.expected_admission_year = expected_admission_year
        enquiry.callback_at = callback_at
        enquiry.created_lead = lead
        # Keep enquiry.linked_call anchored to inbound_call for RECEIVED enquiries so the
        # incoming enquiry always links to its incoming call, while callback calls stay linked to the lead/number.
        enquiry.linked_call = inbound_call or linked_call
        enquiry.followup = followup
        enquiry.status = IncomingEnquiryCall.Status.RESOLVED
        enquiry.resolved_at = now
        enquiry.ignored_reason = ''
        enquiry.save()

        # Also clean up earlier pending missed duplicates from the same number in the last 24h
        resolved_related_count = 0
        if data.get('resolve_related_missed', True):
            resolved_related_count = (
                IncomingEnquiryCall.objects.filter(
                    caller_id=enquiry.caller_id,
                    phone_identity=enquiry.phone_identity,
                    call_type=IncomingEnquiryCall.CallType.MISSED,
                    status__in=[IncomingEnquiryCall.Status.PENDING, IncomingEnquiryCall.Status.CALLED_BACK],
                    started_at__lte=enquiry.started_at,
                    started_at__gte=enquiry.started_at - timedelta(hours=24),
                )
                .exclude(pk=enquiry.pk)
                .update(
                    status=IncomingEnquiryCall.Status.RESOLVED,
                    outcome=outcome,
                    created_lead=lead,
                    linked_call=linked_call,
                    resolved_at=now,
                    updated_at=now,
                )
            )

        return Response(
            {
                'enquiry': IncomingEnquiryCallSerializer(enquiry).data,
                'lead_created': lead_created,
                'lead_id': lead.pk if lead else None,
                'call_id': linked_call.pk if linked_call else None,
                'followup_id': followup.pk if followup else None,
                'resolved_related_count': resolved_related_count,
            },
            status=status.HTTP_200_OK,
        )


class IncomingEnquiryStatusView(APIView):
    """Mark an enquiry call as Ignored (Personal/Spam) or restore it back to Pending."""
    permission_classes = (CanCreateCall,)

    @transaction.atomic
    def post(self, request, enquiry_id):
        enquiry = permitted_enquiry_call(request.user, enquiry_id, lock=True)
        desired = str(request.data.get('status') or '').strip().upper()
        reason = str(request.data.get('ignored_reason') or '').strip()[:120]

        if desired not in {IncomingEnquiryCall.Status.IGNORED, IncomingEnquiryCall.Status.PENDING}:
            return Response(
                {'status': 'Status must be IGNORED or PENDING.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if desired == IncomingEnquiryCall.Status.IGNORED:
            enquiry.status = IncomingEnquiryCall.Status.IGNORED
            enquiry.ignored_reason = reason or 'Personal / Not an enquiry'
        else:
            enquiry.status = (
                IncomingEnquiryCall.Status.CALLED_BACK
                if enquiry.callback_attempts > 0
                else IncomingEnquiryCall.Status.PENDING
            )
            enquiry.ignored_reason = ''

        enquiry.save(update_fields=['status', 'ignored_reason', 'updated_at'])
        return Response(IncomingEnquiryCallSerializer(enquiry).data, status=status.HTTP_200_OK)
