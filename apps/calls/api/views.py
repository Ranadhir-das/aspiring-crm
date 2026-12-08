from datetime import timedelta
import hashlib
import json
import logging
from uuid import NAMESPACE_DNS, UUID, uuid5
from apps.calls.phone import matching_lead, phone_identity, phone_variants
from django.db import transaction
from django.db.models import Q

logger = logging.getLogger('apps.calls')

from rest_framework import status
from rest_framework.generics import ListAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.calls.models import Call
from apps.followups.models import FollowUp
from apps.leads.models import Lead
from apps.leads.outcomes import apply_website_outcome
from apps.leads.apostille_leads import is_apostille_lead, is_apostille_caller, restrict_apostille, has_active_website_claim

from .permissions import CanCreateCall
from .serializers import CallSerializer, IncomingCallsSyncRequestSerializer, ResolvePhoneSerializer


class CallCreateView(APIView):
    permission_classes = (CanCreateCall,)

    @transaction.atomic
    def post(self, request):
        # Old saved requests must remain replayable after the new required fields ship.
        # The fingerprint below still rejects changes; this exemption cannot create a new call.
        from uuid import UUID
        legacy_replay = False
        try:
            event_id = UUID(str(request.data.get('client_event_id')))
        except (ValueError, TypeError, AttributeError):
            event_id = None
        if event_id:
            legacy_replay = Call.objects.filter(caller=request.user, client_event_id=event_id,
                                                selected_course__isnull=True).exists()
        serializer = CallSerializer(data=request.data, context={"request": request, "legacy_replay": legacy_replay})

        if not serializer.is_valid():
            return Response(
                serializer.errors,
                status=status.HTTP_400_BAD_REQUEST,
            )

        data = serializer.validated_data
        # Lock the caller before replay checks and creation. One event ID = one saved call.
        User.objects.select_for_update().get(pk=request.user.pk)
        event_id = data.get('client_event_id')
        canonical = {key: str(data.get(key) or '') for key in
                     ['lead', 'phone_number', 'started_at', 'ended_at', 'duration_seconds', 'outcome', 'notes', 'callback_at']}
        canonical['lead'] = data['lead'].pk if data.get('lead') else None
        # Keep legacy fingerprints identical when new optional fields are absent.
        if data.get('direction') and data['direction'] != Call.Direction.OUTBOUND:
            canonical['direction'] = str(data['direction'])
        for field in ('selected_course', 'selected_course_custom', 'expected_admission_year', 'whatsapp_message', 'whatsapp_template', 'create_lead', 'student_name', 'preferred_course', 'preferred_course_custom', 'lead_source'):
            if data.get(field):
                value = data[field]
                canonical[field] = str(value.pk if field == 'whatsapp_template' else value)
        fingerprint = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
        if event_id:
            existing = (
                Call.objects.select_related('lead', 'caller', 'followup')
                .prefetch_related('points_entries')
                .filter(caller=request.user, client_event_id=event_id)
                .first()
            )
            if existing:
                if existing.submission_fingerprint:
                    same = existing.submission_fingerprint == fingerprint
                else:
                    same = all(getattr(existing, field) == data[field] for field in
                               ['lead', 'phone_number', 'started_at', 'ended_at', 'duration_seconds', 'outcome', 'notes', 'selected_course', 'selected_course_custom', 'expected_admission_year', 'whatsapp_message', 'whatsapp_template'] if field in data)
                if not same:
                    return Response({'detail': 'This client_event_id was already used with different call data.'}, status=409)
                return Response(CallSerializer(existing).data, status=200)
        elif fingerprint:
            existing = (
                Call.objects.select_related('lead', 'caller', 'followup')
                .prefetch_related('points_entries')
                .filter(caller=request.user, submission_fingerprint=fingerprint)
                .first()
            )
            if existing:
                return Response(CallSerializer(existing).data, status=status.HTTP_200_OK)

        if legacy_replay and data.get('outcome') == 'INTERESTED' and not data.get('selected_course'):
            return Response({'selected_course': 'Course is required for a new Interested outcome.'}, status=400)

        create_lead_requested = bool(data.get('create_lead', False))
        student_name = (data.get('student_name') or '').strip()
        pref_course = data.get('preferred_course') or data.get('selected_course')
        pref_course_custom = data.get('preferred_course_custom') or data.get('selected_course_custom', '')
        lead_source = (data.get('lead_source') or 'Direct Call').strip()

        lead = data.get('lead')
        if lead:
            lead = Lead.objects.select_for_update().get(pk=lead.pk)
        elif data.get('phone_number'):
            from apps.accounts.capabilities import is_caller_capable
            if (create_lead_requested or data.get('outcome') == 'INTERESTED') and is_caller_capable(request.user):
                from apps.calls.phone import lock_phone_for_creation
                lock_phone_for_creation(data['phone_number'])
            lead = matching_lead(data['phone_number'], request.user)
            if lead:
                lead = Lead.objects.select_for_update().get(pk=lead.pk)
        from apps.accounts.capabilities import is_caller_capable
        if lead and is_caller_capable(request.user) and (lead.assigned_caller_id != request.user.pk or
                (is_apostille_lead(lead) and not is_apostille_caller(request.user))):
            return Response({'detail': 'You can only create calls for your assigned leads.'}, status=status.HTTP_404_NOT_FOUND)
        # Keep the dialed number snapshot even if the lead phone later changes.
        phone = data.get('phone_number') or (lead.phone if lead else '')

        # IMPORTANT:
        # Capture callback_at BEFORE serializer.save()
        callback_at = serializer.validated_data.get("callback_at")

        outcome = serializer.validated_data.get("outcome")

        # Business Rule 1: Admission is Admin Only — Callers cannot mark Admission Done
        from apps.accounts.capabilities import is_caller_capable
        if outcome == Call.Outcome.ADMISSION_DONE and is_caller_capable(request.user):
            return Response(
                {
                    "detail": "Callers are not allowed to mark leads as Admitted or submit Admission Done outcome. Admission is an admin-only operation."
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        # Safety check
        if (
            outcome == Call.Outcome.CALL_BACK
            and callback_at is None
        ):
            return Response(
                {
                    "callback_at": (
                        "Callback date and time are required "
                        "when outcome is Call Back."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        lead_created = False
        from apps.accounts.capabilities import is_caller_capable
        if lead is None and (create_lead_requested or (outcome == 'INTERESTED' and is_caller_capable(request.user))):
            from django.utils import timezone
            from apps.leads.models import LeadAssignmentHistory
            final_name = student_name or phone
            final_source = lead_source if create_lead_requested else 'EXTERNAL'
            final_course = pref_course if create_lead_requested else data.get('selected_course')
            final_custom = pref_course_custom if create_lead_requested else data.get('selected_course_custom', '')
            lead = Lead(name=final_name, phone=phone, source=final_source,
                        assigned_caller=request.user, assigned_at=timezone.now(),
                        preferred_course=final_course,
                        preferred_course_custom=final_custom,
                        notes=data.get('notes', ''))
            lead._changed_by = request.user
            lead.save()
            reason = 'Caller-created lead from call/enquiry' if create_lead_requested else 'Direct Dialer Interested contact'
            LeadAssignmentHistory.objects.create(lead=lead, new_caller=request.user,
                assigned_by=request.user, reason=reason)
            lead_created = True
        elif lead and student_name and (lead.name == lead.phone or not lead.name):
            lead.name = student_name
            lead._changed_by = request.user
            lead.save(update_fields=['name', 'updated_at'])

        # Create the Call
        from apps.leads.courses import classify_course
        classification = classify_course(lead, data.get('selected_course'), data.get('selected_course_custom', '')) if outcome == 'INTERESTED' and not is_apostille_lead(lead) else ''
        call = serializer.save(course_classification=classification,
            caller=request.user, lead=lead, phone_number=phone, submission_fingerprint=fingerprint
        )
        from .enquiries import _attach_matching_enquiry_recording_to_call, _backfill_unlinked_calls_for_lead
        if lead is not None and phone:
            _backfill_unlinked_calls_for_lead(request.user.pk, phone, lead)
        if call.direction == Call.Direction.INBOUND:
            _attach_matching_enquiry_recording_to_call(call)
        logger.info(
            "CALL_ENDED lead_id=%s caller_id=%s outcome=%s duration=%s",
            lead.pk if lead else None, request.user.pk, call.outcome, call.duration_seconds,
        )

        # Sync Call outcome → Lead status
        outcome_to_status = {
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

        new_status = outcome_to_status.get(call.outcome)

        if new_status and lead:
            prev_status = lead.status
            should_eval_workload = (
                prev_status != new_status
                and (prev_status == Lead.Status.PENDING or new_status == Lead.Status.PENDING)
            )
            lead.status = new_status
            lead.notes = data.get('notes', lead.notes)
            lead._changed_by = request.user
            lead._workload_should_evaluate = False
            lead._workload_callers_to_eval = set()
            lead.save(
                update_fields=[
                    "status",
                    "notes",
                    "updated_at",
                ]
            )
            if lead.assigned_caller_id and should_eval_workload:
                try:
                    from apps.leads.workload import evaluate_caller_workload
                    assigned_caller = (
                        request.user
                        if lead.assigned_caller_id == request.user.pk
                        else lead.assigned_caller
                    )
                    evaluate_caller_workload(assigned_caller)
                except Exception as exc:
                    logger.exception(
                        "Failed to evaluate caller workload after call logging for caller_id=%s lead_id=%s: %s",
                        lead.assigned_caller_id,
                        lead.pk,
                        exc,
                    )

        from apps.followups.services import complete_due_followups_for_call
        completed_followup_ids = complete_due_followups_for_call(call)
        apply_website_outcome(lead, call, callback_at=callback_at)

        # If Call Back → create FollowUp
        created_followup = None
        if callback_at:
            created_followup = FollowUp.objects.create(
                lead=lead,
                caller=(
                    request.user
                    if (lead and lead.assigned_caller_id == request.user.pk)
                    else ((lead.assigned_caller if lead else None) or request.user)
                ),
                call=call, phone_number=phone,
                scheduled_at=callback_at,
                notes=call.notes,
            )
        call._state.fields_cache['followup'] = created_followup

        return Response(
            {**CallSerializer(call).data, "completed_followup_ids": completed_followup_ids, "lead_created": lead_created},
            status=status.HTTP_201_CREATED,
        )


class LeadCallHistoryView(ListAPIView):
    serializer_class = CallSerializer
    permission_classes = (CanCreateCall,)

    def get_queryset(self):
        user = self.request.user
        lead_id = self.kwargs["lead_id"]

        queryset = (
            Call.objects
            .select_related("lead", "caller", "followup", "recording")
            .prefetch_related("points_entries")
            .filter(lead_id=lead_id)
            .order_by("-started_at")
        )

        # Caller can only see calls for their own leads
        from apps.accounts.capabilities import is_caller_capable
        if is_caller_capable(user):
            return restrict_apostille(queryset.filter(lead__assigned_caller=user, caller=user), user, 'lead__')

        # Management can see all call history
        if user.role in {
            User.Role.SUPER_ADMIN,
            User.Role.ADMIN,
            User.Role.MANAGER,
        }:
            return queryset

        return Call.objects.none()

class MyCallHistoryView(ListAPIView):
    """Personal history is scoped to the author, even after lead reassignment."""
    serializer_class = CallSerializer
    permission_classes = (CanCreateCall,)
    pagination_class = None

    def get_queryset(self):
        qs = (
            Call.objects.select_related('lead', 'caller', 'followup', 'recording')
            .prefetch_related('points_entries')
            .filter(caller=self.request.user)
            .order_by('-started_at', '-pk')
        )
        limit_param = self.request.query_params.get('limit')
        if limit_param:
            try:
                limit = int(limit_param)
                if 0 < limit <= 5000:
                    return qs[:limit]
            except (TypeError, ValueError):
                pass
        return qs


class ResolvePhoneView(APIView):
    permission_classes = (CanCreateCall,)

    def post(self, request):
        serializer = ResolvePhoneSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        lead = serializer.validated_data.get('lead')
        if lead:
            from apps.accounts.capabilities import is_caller_capable
            if is_apostille_lead(lead) and is_caller_capable(request.user) and not is_apostille_caller(request.user):
                return Response({"detail": "This lead is not available to your account."}, status=404)
            if is_caller_capable(request.user) and lead.assigned_caller_id != request.user.pk:
                return Response({'detail': 'This lead is not available to your account.'}, status=404)
            return Response({'phone_number': lead.phone, 'lead': lead.pk, 'lead_name': lead.name,
                             'service_code': lead.service_type.code if lead.service_type_id else '',
                             'is_claimed': has_active_website_claim(lead)})
        phone = serializer.validated_data['phone_number']
        lead = matching_lead(phone, request.user)
        return Response({'phone_number': phone, 'lead': lead.pk if lead else None,
                         'lead_name': lead.name if lead else None, 'service_code': lead.service_type.code if lead and lead.service_type_id else '',
                         'is_claimed': has_active_website_claim(lead) if lead else False})


def _phone_regex_pattern(phone):
    variants = phone_variants(phone)
    separators = r'[ +().\-]*'
    return '^' + separators + '(' + '|'.join(separators.join(v) for v in sorted(variants)) + ')' + separators + '$'


def _resolve_inbound_target(phone, user):
    """Authoritatively match an incoming caller phone number to this user's CRM scope.

    Privacy & isolation guarantee:
    - Personal numbers (never assigned as a lead and never dialed by this user) return ('personal', None)
      and are NEVER persisted to the CRM database or synced for recordings.
    - Leads owned by another caller return ('other_owner', None) without leaking lead metadata.
    """
    from apps.accounts.capabilities import is_caller_capable

    pattern = _phone_regex_pattern(phone)
    matches = list(Lead.objects.filter(phone__regex=pattern).order_by('pk')[:5])
    caller_scoped = is_caller_capable(user)

    if matches:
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
            return ('lead', permitted[0])
        return ('other_owner', None)

    # Secondary check: did this caller previously dial this external/direct number via Vaani?
    prior = (
        Call.objects.select_related('lead')
        .filter(caller=user)
        .filter(Q(phone_number__regex=pattern) | Q(lead__phone__regex=pattern))
        .order_by('-started_at', '-pk')
        .first()
    )
    if prior:
        if prior.lead_id:
            if not caller_scoped or (
                prior.lead.assigned_caller_id == user.pk
                and (not is_apostille_lead(prior.lead) or is_apostille_caller(user))
            ):
                return ('lead', prior.lead)
            return ('other_owner', None)
        return ('external_contact', None)

    return ('personal', None)


class IncomingCallsSyncView(APIView):
    """Batch-sync device incoming calls (callbacks) that belong to this caller's CRM contacts.

    Returns created/existing INBOUND Call records (with `has_recording`) so the mobile app
    can immediately upload matching OEM call recordings without touching personal calls.
    """
    permission_classes = (CanCreateCall,)

    @transaction.atomic
    def post(self, request):
        serializer = IncomingCallsSyncRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Serialize concurrent sync triggers per user to eliminate duplicate rows.
        User.objects.select_for_update().get(pk=request.user.pk)

        synced = []
        created_count = 0
        existing_count = 0
        ignored_count = 0

        for item in serializer.validated_data['calls']:
            phone = item['phone_number']
            started_at = item['started_at']
            duration_seconds = int(item.get('duration_seconds') or 0)
            ended_at = item.get('ended_at') or (started_at + timedelta(seconds=duration_seconds))
            source = item.get('source', 'CALL_LOG')
            device_call_log_id = (item.get('device_call_log_id') or '').strip()[:64]
            supplied_event_id = item.get('client_event_id')

            match_kind, matched_lead = _resolve_inbound_target(phone, request.user)
            if match_kind not in ('lead', 'external_contact'):
                ignored_count += 1
                continue

            pattern = _phone_regex_pattern(phone)
            identity = phone_identity(phone)
            phone_match_q = Q(phone_number__regex=pattern)
            if matched_lead is not None:
                phone_match_q |= Q(lead=matched_lead)

            from .enquiries import _attach_matching_enquiry_recording_to_call, _find_overlapping_inbound_call

            # Guard against misclassifying an already-logged outbound call's recording
            # when incoming discovery runs via filename fallback without CallLog permission.
            if source == 'MEDIASTORE_RECORDING':
                overlapping_any = (
                    Call.objects.select_related('lead', 'caller', 'followup', 'recording')
                    .prefetch_related('points_entries')
                    .filter(caller=request.user)
                    .filter(phone_match_q)
                    .filter(
                        started_at__gte=started_at - timedelta(seconds=180),
                        started_at__lte=ended_at + timedelta(seconds=180),
                    )
                    .order_by('-started_at')
                    .first()
                )
                if overlapping_any is not None:
                    if overlapping_any.direction == Call.Direction.INBOUND:
                        _attach_matching_enquiry_recording_to_call(overlapping_any)
                        overlapping_any = (
                            Call.objects.select_related('lead', 'caller', 'followup', 'recording')
                            .prefetch_related('points_entries')
                            .get(pk=overlapping_any.pk)
                        )
                        existing_count += 1
                        synced.append({**CallSerializer(overlapping_any).data, 'created': False})
                    else:
                        ignored_count += 1
                    continue

            deterministic_log_uuid = (
                uuid5(NAMESPACE_DNS, f'vaani-inbound:{request.user.pk}:{identity}:log:{device_call_log_id}')
                if device_call_log_id
                else None
            )

            # Idempotency check against existing INBOUND calls for this caller & contact
            existing = None
            if supplied_event_id:
                existing = (
                    Call.objects.select_related('lead', 'caller', 'followup', 'recording')
                    .prefetch_related('points_entries')
                    .filter(caller=request.user, client_event_id=supplied_event_id)
                    .first()
                )
            if existing is None and deterministic_log_uuid:
                existing = (
                    Call.objects.select_related('lead', 'caller', 'followup', 'recording')
                    .prefetch_related('points_entries')
                    .filter(caller=request.user, client_event_id=deterministic_log_uuid)
                    .first()
                )
            if existing is None:
                existing = _find_overlapping_inbound_call(
                    request.user.pk,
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
                if existing.lead_id is None and matched_lead is not None:
                    existing.lead = matched_lead
                    updated_fields.append('lead')
                if updated_fields:
                    existing.save(update_fields=updated_fields)
                _attach_matching_enquiry_recording_to_call(existing)
                existing = (
                    Call.objects.select_related('lead', 'caller', 'followup', 'recording')
                    .prefetch_related('points_entries')
                    .get(pk=existing.pk)
                )
                existing_count += 1
                synced.append({**CallSerializer(existing).data, 'created': False})
                continue

            event_id = supplied_event_id or deterministic_log_uuid
            if event_id is None:
                bucket = int(started_at.timestamp()) // 30
                candidate_uuid = uuid5(NAMESPACE_DNS, f'vaani-inbound:{request.user.pk}:{identity}:{bucket}')
                if not Call.objects.filter(caller=request.user, client_event_id=candidate_uuid).exists():
                    event_id = candidate_uuid
            elif Call.objects.filter(caller=request.user, client_event_id=event_id).exists():
                event_id = None

            call = Call.objects.create(
                caller=request.user,
                lead=matched_lead,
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
                "INBOUND_CALL_SYNCED call_id=%s lead_id=%s caller_id=%s duration=%s source=%s",
                call.pk,
                matched_lead.pk if matched_lead else None,
                request.user.pk,
                duration_seconds,
                source,
            )
            created_count += 1
            synced.append({**CallSerializer(call).data, 'created': True})

        return Response(
            {
                'synced': synced,
                'created_count': created_count,
                'existing_count': existing_count,
                'ignored_count': ignored_count,
            },
            status=status.HTTP_200_OK,
        )
