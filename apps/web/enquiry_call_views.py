import io
from datetime import timedelta

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from django import forms
from django.contrib import messages
from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone

from apps.accounts.models import User
from apps.calls.api.enquiries import (
    OUTCOME_TO_LEAD_STATUS,
    _backfill_unlinked_calls_for_lead,
    _copy_enquiry_recording_to_call,
)
from apps.calls.api.views import _phone_regex_pattern
from apps.calls.models import Call, IncomingEnquiryCall
from apps.calls.phone import lock_phone_for_creation, matching_lead
from apps.calls.recordings import enquiry_playback, permitted_enquiry_call
from apps.leads.courses import Course, classify_course, validate_course
from apps.leads.models import Lead, LeadAssignmentHistory

from .export_utils import format_dt, format_duration, sanitize_cell
from .views import page, paginate, workspace


class EnquiryCallFilters(forms.Form):
    q = forms.CharField(required=False, label='Search')
    call_type = forms.ChoiceField(
        choices=[('', 'All types')] + list(IncomingEnquiryCall.CallType.choices),
        required=False,
    )
    status = forms.ChoiceField(
        choices=[
            ('', 'All statuses'),
            ('OPEN', 'Pending / Called Back'),
            *list(IncomingEnquiryCall.Status.choices),
        ],
        required=False,
    )
    caller = forms.ModelChoiceField(queryset=User.objects.none(), required=False)
    outcome = forms.ChoiceField(
        choices=[('', 'All outcomes')] + list(Call.Outcome.choices),
        required=False,
    )
    has_recording = forms.ChoiceField(
        choices=[('', 'Recording: Any'), ('1', 'Has Recording'), ('0', 'No Recording')],
        required=False,
    )
    start_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    end_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['caller'].queryset = (
            User.objects.filter(enquiry_calls__isnull=False)
            .distinct()
            .order_by('first_name', 'username')
        )

    def clean(self):
        data = super().clean()
        if data.get('start_date') and data.get('end_date') and data['start_date'] > data['end_date']:
            raise forms.ValidationError('End date must be on or after start date.')
        return data


def _base_enquiry_queryset():
    return (
        IncomingEnquiryCall.objects.select_related(
            'caller',
            'created_lead',
            'linked_call',
            'linked_call__recording',
            'followup',
        )
        .order_by('-started_at', '-pk')
    )


def _export_enquiries_xlsx(queryset):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Enquiry Calls'

    headers = [
        'Enquiry ID',
        'Phone Number',
        'Name',
        'Call Type',
        'Status',
        'Caller',
        'Date & Time',
        'Duration',
        'Callback Attempts',
        'Outcome',
        'Course',
        'Admission Year',
        'Has Recording',
        'Linked Lead ID',
        'Notes',
    ]
    header_fill = PatternFill(start_color='1E293B', end_color='1E293B', fill_type='solid')
    header_font = Font(bold=True, color='FFFFFF', size=11)
    for col_idx, label in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=label)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='left', vertical='center')
    ws.freeze_panes = 'A2'

    for row_idx, item in enumerate(queryset[:5000], start=2):
        caller_name = (item.caller.get_full_name() or item.caller.username) if item.caller_id else ''
        row_values = [
            item.pk,
            sanitize_cell(item.phone_number),
            sanitize_cell(item.display_name),
            item.get_call_type_display(),
            item.get_status_display(),
            sanitize_cell(caller_name),
            format_dt(item.started_at),
            format_duration(item.duration_seconds),
            item.callback_attempts,
            item.get_outcome_display() if item.outcome else '',
            sanitize_cell(item.selected_course_label or ''),
            item.expected_admission_year or '',
            'Yes' if item.has_recording else 'No',
            item.created_lead_id or '',
            sanitize_cell(item.notes),
        ]
        for col_idx, val in enumerate(row_values, start=1):
            ws.cell(row=row_idx, column=col_idx, value=val)

    widths = [12, 18, 22, 12, 14, 18, 20, 12, 16, 18, 18, 14, 14, 14, 42]
    for col_idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    stamp = timezone.localtime(timezone.now()).strftime('%Y%m%d-%H%M')
    response = HttpResponse(
        buf.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="vaani-enquiry-calls-{stamp}.xlsx"'
    return response


@workspace(management=True)
def enquiry_calls_list(request):
    form = EnquiryCallFilters(request.GET)
    query = _base_enquiry_queryset()
    if form.is_valid():
        data = form.cleaned_data
        if data['q']:
            term = data['q'].strip()
            query = query.filter(
                Q(phone_number__icontains=term)
                | Q(phone_identity__icontains=term)
                | Q(student_name__icontains=term)
                | Q(caller_contact_name__icontains=term)
                | Q(notes__icontains=term)
                | Q(caller__username__icontains=term)
                | Q(caller__first_name__icontains=term)
                | Q(caller__last_name__icontains=term)
            )
        if data['call_type']:
            query = query.filter(call_type=data['call_type'])
        if data['status'] == 'OPEN':
            query = query.filter(
                status__in=[IncomingEnquiryCall.Status.PENDING, IncomingEnquiryCall.Status.CALLED_BACK]
            )
        elif data['status']:
            query = query.filter(status=data['status'])
        if data['caller']:
            query = query.filter(caller=data['caller'])
        if data['outcome']:
            query = query.filter(outcome=data['outcome'])
        if data['has_recording'] == '1':
            query = query.filter(
                (~Q(recording_file='') & Q(recording_file__isnull=False)) | Q(linked_call__recording__isnull=False)
            )
        elif data['has_recording'] == '0':
            query = query.filter(
                (Q(recording_file='') | Q(recording_file__isnull=True)) & Q(linked_call__recording__isnull=True)
            )
        if data['start_date']:
            query = query.filter(started_at__date__gte=data['start_date'])
        if data['end_date']:
            query = query.filter(started_at__date__lte=data['end_date'])
    else:
        query = query.none()

    if request.GET.get('export') == 'xlsx':
        return _export_enquiries_xlsx(query)

    total_enquiries = query.count()
    received_count = query.filter(call_type=IncomingEnquiryCall.CallType.RECEIVED).count()
    missed_count = query.filter(call_type=IncomingEnquiryCall.CallType.MISSED).count()
    pending_count = query.filter(
        status__in=[IncomingEnquiryCall.Status.PENDING, IncomingEnquiryCall.Status.CALLED_BACK]
    ).count()
    resolved_count = query.filter(status=IncomingEnquiryCall.Status.RESOLVED).count()
    converted_leads_count = query.filter(created_lead__isnull=False).count()
    with_recording_count = query.filter(
        (~Q(recording_file='') & Q(recording_file__isnull=False)) | Q(linked_call__recording__isnull=False)
    ).count()

    total_sec = query.aggregate(s=Sum('duration_seconds'))['s'] or 0
    hours = total_sec // 3600
    minutes = (total_sec % 3600) // 60
    total_talk_time_display = f'{hours}h {minutes}m' if hours > 0 else f'{minutes}m {total_sec % 60}s'

    active_filters_count = sum(1 for k, v in request.GET.items() if v and k not in {'page', 'export'})
    export_qs = request.GET.copy()
    export_qs['export'] = 'xlsx'
    export_qs.pop('page', None)

    return page(
        request,
        'enquiry_calls',
        'enquiry-calls',
        form=form,
        records=paginate(request, query),
        total_enquiries=total_enquiries,
        received_count=received_count,
        missed_count=missed_count,
        pending_count=pending_count,
        resolved_count=resolved_count,
        converted_leads_count=converted_leads_count,
        with_recording_count=with_recording_count,
        total_talk_time_display=total_talk_time_display,
        active_filters_count=active_filters_count,
        export_query_string=export_qs.urlencode(),
    )


@workspace(management=True)
def enquiry_call_detail(request, pk):
    enquiry = get_object_or_404(_base_enquiry_queryset(), pk=pk)

    if request.method == 'POST':
        action = (request.POST.get('action') or 'save_outcome').strip()
        if action == 'ignore':
            enquiry.status = IncomingEnquiryCall.Status.IGNORED
            enquiry.ignored_reason = (request.POST.get('ignored_reason') or 'Marked personal by admin').strip()[:120]
            enquiry.save(update_fields=['status', 'ignored_reason', 'updated_at'])
            messages.success(request, 'Enquiry call marked as Ignored.')
            return redirect('web:enquiry-call-detail', pk=enquiry.pk)
        if action == 'restore':
            enquiry.status = (
                IncomingEnquiryCall.Status.CALLED_BACK
                if enquiry.callback_attempts > 0
                else IncomingEnquiryCall.Status.PENDING
            )
            enquiry.ignored_reason = ''
            enquiry.save(update_fields=['status', 'ignored_reason', 'updated_at'])
            messages.success(request, 'Enquiry call restored to active queue.')
            return redirect('web:enquiry-call-detail', pk=enquiry.pk)

        outcome = (request.POST.get('outcome') or '').strip()
        notes = (request.POST.get('notes') or '').strip()
        student_name = (request.POST.get('student_name') or '').strip()
        selected_course = (request.POST.get('selected_course') or '').strip() or None
        selected_course_custom = (request.POST.get('selected_course_custom') or '').strip()
        year_raw = (request.POST.get('expected_admission_year') or '').strip()
        expected_year = int(year_raw) if year_raw.isdigit() else None
        create_lead = request.POST.get('create_lead') == 'on'

        valid_outcomes = {k for k, _ in Call.Outcome.choices}
        if outcome not in valid_outcomes:
            messages.error(request, 'Select a valid outcome before saving.')
            return redirect('web:enquiry-call-detail', pk=enquiry.pk)

        if outcome == Call.Outcome.INTERESTED:
            try:
                selected_course, selected_course_custom = validate_course(selected_course, selected_course_custom)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('web:enquiry-call-detail', pk=enquiry.pk)
            if not expected_year:
                expected_year = timezone.localtime(timezone.now()).year
        elif selected_course:
            try:
                selected_course, selected_course_custom = validate_course(selected_course, selected_course_custom)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('web:enquiry-call-detail', pk=enquiry.pk)

        with transaction.atomic():
            locked = IncomingEnquiryCall.objects.select_for_update().get(pk=enquiry.pk)
            now = timezone.now()
            lead = locked.created_lead
            if lead is None and (create_lead or outcome == Call.Outcome.INTERESTED):
                lock_phone_for_creation(locked.phone_number)
                try:
                    lead = matching_lead(locked.phone_number, locked.caller)
                except Exception:
                    lead = None
                if lead is None:
                    lead = Lead(
                        name=student_name or locked.student_name or locked.caller_contact_name or locked.phone_number,
                        phone=locked.phone_number,
                        source='Incoming Enquiry Call',
                        assigned_caller=locked.caller,
                        assigned_at=now,
                        preferred_course=selected_course,
                        preferred_course_custom=selected_course_custom,
                        notes=notes,
                    )
                    lead._changed_by = request.user
                    lead.save()
                    LeadAssignmentHistory.objects.create(
                        lead=lead,
                        new_caller=locked.caller,
                        assigned_by=request.user,
                        reason='Converted from Enquiry Call by Admin',
                    )
            if lead is not None:
                new_status = OUTCOME_TO_LEAD_STATUS.get(outcome)
                if new_status:
                    lead.status = new_status
                if notes:
                    lead.notes = notes
                if student_name and (lead.name == lead.phone or not lead.name):
                    lead.name = student_name
                lead._changed_by = request.user
                lead.save(update_fields=['name', 'status', 'notes', 'updated_at'])

            classification = (
                classify_course(lead, selected_course, selected_course_custom)
                if outcome == Call.Outcome.INTERESTED
                else ''
            )
            pattern = _phone_regex_pattern(locked.phone_number)
            phone_match_q = Q(phone_number__regex=pattern)
            if lead is not None:
                phone_match_q |= Q(lead=lead)

            linked_call = locked.linked_call
            if linked_call is None and locked.call_type == IncomingEnquiryCall.CallType.RECEIVED:
                linked_call = (
                    Call.objects.filter(
                        caller_id=locked.caller_id,
                        direction=Call.Direction.INBOUND,
                        started_at__gte=locked.started_at - timedelta(seconds=15),
                        started_at__lte=locked.started_at + timedelta(seconds=15),
                    )
                    .filter(phone_match_q)
                    .order_by('-started_at', '-pk')
                    .first()
                )
            if linked_call is None:
                linked_call = Call.objects.create(
                    caller=locked.caller,
                    lead=lead,
                    phone_number=locked.phone_number,
                    direction=(
                        Call.Direction.INBOUND
                        if locked.call_type == IncomingEnquiryCall.CallType.RECEIVED
                        else Call.Direction.OUTBOUND
                    ),
                    started_at=locked.started_at,
                    ended_at=locked.ended_at or (locked.started_at + timedelta(seconds=locked.duration_seconds)),
                    duration_seconds=locked.duration_seconds,
                    outcome=outcome,
                    notes=notes,
                    selected_course=selected_course if outcome == Call.Outcome.INTERESTED else None,
                    selected_course_custom=selected_course_custom if outcome == Call.Outcome.INTERESTED else '',
                    expected_admission_year=expected_year if outcome == Call.Outcome.INTERESTED else None,
                    course_classification=classification,
                )
            else:
                linked_call.lead = lead or linked_call.lead
                linked_call.outcome = outcome
                linked_call.notes = notes
                linked_call.save(update_fields=['lead', 'outcome', 'notes'])

            if locked.has_own_recording:
                _copy_enquiry_recording_to_call(locked, linked_call)

            if lead is not None:
                _backfill_unlinked_calls_for_lead(locked.caller_id, locked.phone_number, lead)

            if student_name:
                locked.student_name = student_name
            locked.outcome = outcome
            locked.notes = notes
            locked.selected_course = selected_course
            locked.selected_course_custom = selected_course_custom
            locked.expected_admission_year = expected_year
            locked.created_lead = lead
            locked.linked_call = linked_call
            locked.status = IncomingEnquiryCall.Status.RESOLVED
            locked.resolved_at = now
            locked.ignored_reason = ''
            locked.save()

        messages.success(request, 'Enquiry outcome & CRM status saved.')
        return redirect('web:enquiry-call-detail', pk=enquiry.pk)

    related_enquiries = list(
        _base_enquiry_queryset()
        .filter(caller_id=enquiry.caller_id, phone_identity=enquiry.phone_identity)
        .exclude(pk=enquiry.pk)[:12]
    )
    pattern = _phone_regex_pattern(enquiry.phone_number)
    related_calls = list(
        Call.objects.select_related('caller', 'lead', 'recording')
        .filter(caller_id=enquiry.caller_id)
        .filter(Q(phone_number__regex=pattern) | Q(lead__phone__regex=pattern))
        .order_by('-started_at', '-pk')[:25]
    )
    connected_calls_count = sum(1 for c in related_calls if (c.duration_seconds or 0) > 0)
    return page(
        request,
        'enquiry_call_detail',
        'enquiry-calls',
        enquiry=enquiry,
        related_enquiries=related_enquiries,
        related_calls=related_calls,
        connected_calls_count=connected_calls_count,
        outcome_choices=[
            (code, label)
            for code, label in Call.Outcome.choices
            if code not in {Call.Outcome.CONVERTED, Call.Outcome.FOLLOW_UP_REQUIRED}
        ],
        course_choices=Course.choices,
        current_year=timezone.localtime(timezone.now()).year,
    )


@workspace()
def enquiry_call_recording(request, pk):
    enquiry = permitted_enquiry_call(request.user, pk)
    return enquiry_playback(enquiry, request=request)
