from django.utils.html import format_html_join
from django.template.loader import render_to_string
import csv
import calendar
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import wraps
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Sum, Q, Value
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from apps.accounts.models import User
from apps.calls.models import Call
from apps.followups.models import FollowUp
from apps.leads.models import Lead
from apps.leads.services import bulk_assign_leads
from .forms import MANAGEMENT
from .views import workspace, page, paginate, visible_leads
from .models import (LeaveRequest, Attendance, Holiday, WorkReport, Project, ProjectDueDateExtensionRequest, ProjectWorkReport, Expense,
                     Payroll, PayrollQuery, AuditEvent, LeadCollaboration, LeadQualification,
                     Customer, Invoice, Payment, FEEDBACK, AttendanceCorrectionRequest)
from .workforce_forms import (RegistrationForm, EmployeeForm, LeaveForm, ReportForm, HolidayForm,
                             ProjectForm, ExpenseForm, PayrollForm, CustomerForm, InvoiceForm,
                             InvoiceItemFormSet, PaymentForm, QualificationForm, DistributionForm)

FINANCE = {'SUPER_ADMIN', 'ADMIN', 'ACCOUNTANT'}
ADMINS = {'SUPER_ADMIN', 'ADMIN'}
ATTENDANCE_ORG_ROLES = MANAGEMENT | FINANCE


def roles(allowed):
    def decorate(view):
        @login_required
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if request.user.role not in allowed:
                raise PermissionDenied
            return view(request, *args, **kwargs)
        return wrapped
    return decorate


def audit(request, category, description):
    AuditEvent.objects.create(actor=request.user, category=category, description=description[:500])


def scoped(query, user, field='employee', managers=MANAGEMENT):
    return query if user.role in managers else query.filter(**{field: user})


def employee_name(user):
    return user.get_full_name() or user.username


class PeriodForm(forms.Form):
    start_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    end_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    employee = forms.ModelChoiceField(queryset=User.objects.all(), required=False)
    def clean(self):
        data = super().clean()
        if data.get('start_date') and data.get('end_date') and data['end_date'] < data['start_date']:
            raise forms.ValidationError('End date must follow start date.')
        return data


def filtered(request, query, field='date', managers=MANAGEMENT):
    form = PeriodForm(request.GET)
    if request.user.role not in managers:
        form.fields.pop('employee')
    if form.is_valid():
        if form.cleaned_data.get('start_date'):
            query = query.filter(**{field+'__gte': form.cleaned_data['start_date']})
        if form.cleaned_data.get('end_date'):
            query = query.filter(**{field+'__lte': form.cleaned_data['end_date']})
        if form.cleaned_data.get('employee'):
            query = query.filter(employee=form.cleaned_data['employee'])
    else:
        query = query.none()
    return query, form


def table_page(request, title, section, headers, rows, **kwargs):
    return page(request, 'records', section, title=title, headers=headers, rows=rows, **kwargs)


def form_page(request, title, form, section, **kwargs):
    return page(request, 'workforce_form', section, title=title, form=form, **kwargs)


def register(request):
    form = RegistrationForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        user = form.save(commit=False)
        user.role = 'EMPLOYEE'
        user.is_active = False
        user.save()
        return render(request, 'web/register.html', {'submitted': True})
    return render(request, 'web/register.html', {'form': form})


@workspace(employee=True)
def employee_home(request):
    from apps.accounts.capabilities import is_caller_capable
    from apps.activity.models import DesktopDailySummary, DesktopDevice, EmployeeOfficeAssignment, WorkSession
    from apps.calls.models import CallRecording
    from .attendance_services import (
        build_payroll_attendance_report,
        get_attendance_records,
        parse_month_bounds,
    )

    today = timezone.localdate()
    now = timezone.now()
    tz = timezone.get_current_timezone()
    today_start = timezone.make_aware(datetime.combine(today, time.min), tz)

    att_records = get_attendance_records(
        user=request.user, start_date=today, end_date=today, employee_id=request.user.pk, now=now
    )
    today_att_record = att_records[0] if att_records else None
    active_shift = WorkSession.objects.filter(user=request.user, date=today).order_by('-started_at').first()

    month_start, month_end, month_key, month_label, month_calendar_days = parse_month_bounds(None, today=today)
    payroll_report = build_payroll_attendance_report(
        user=request.user, start_date=month_start, end_date=month_end, employee_id=request.user.pk, now=now
    )
    monthly_payroll = payroll_report.rows[0] if payroll_report.rows else None

    pc_today = DesktopDailySummary.objects.filter(user=request.user, date=today).first()
    pc_sec = pc_today.total_active_seconds if pc_today else 0
    pc_active_display = (
        f"{pc_sec // 3600}h {(pc_sec % 3600) // 60}m"
        if pc_sec >= 3600 else (f"{pc_sec // 60}m" if pc_sec >= 60 else ('0m' if pc_sec == 0 else f"{pc_sec}s"))
    )
    pc_online = DesktopDevice.objects.filter(
        user=request.user,
        is_active=True,
        is_revoked=False,
        last_seen_at__gte=now - timedelta(minutes=5),
    ).exists()
    primary_office_assign = EmployeeOfficeAssignment.objects.filter(
        user=request.user, is_active=True
    ).select_related('office').order_by('-is_primary', 'office__name').first()

    caller_capable = is_caller_capable(request.user)
    today_call_stats = None
    if caller_capable:
        agg = Call.objects.filter(caller=request.user, started_at__gte=today_start).aggregate(
            total=Count('id'),
            outbound=Count('id', filter=Q(direction=Call.Direction.OUTBOUND)),
            inbound=Count('id', filter=Q(direction=Call.Direction.INBOUND)),
            recordings=Count('id', filter=Q(recording__isnull=False)),
            ai_analyzed=Count(
                'id',
                filter=Q(recording__transcript_status=CallRecording.TranscriptStatus.COMPLETED),
            ),
        )
        today_call_stats = {k: (v or 0) for k, v in agg.items()}

    today_work_report_submitted = WorkReport.objects.filter(employee=request.user, date=today).exists()

    from apps.accounts.capabilities import is_it_team_lead, it_team_members_qs
    it_lead_active = is_it_team_lead(request.user)
    it_team_members = list(it_team_members_qs(request.user)) if it_lead_active else []
    it_team_pending_reviews = 0
    it_team_pending_due_requests = 0
    if it_lead_active and it_team_members:
        team_projects_qs = Project.objects.filter(employee__in=it_team_members)
        it_team_pending_reviews = team_projects_qs.filter(status=Project.Status.PENDING_REVIEW).count()
        it_team_pending_due_requests = ProjectDueDateExtensionRequest.objects.filter(
            project__in=team_projects_qs,
            status=ProjectDueDateExtensionRequest.Status.PENDING,
        ).count()

    return page(
        request,
        'employee_home',
        'employee-home',
        today=today,
        attendance=Attendance.objects.filter(employee=request.user, date=today).first(),
        today_att_record=today_att_record,
        active_shift=active_shift,
        monthly_payroll=monthly_payroll,
        month_key=month_key,
        month_label=month_label,
        month_calendar_days=month_calendar_days,
        pc_active_seconds=pc_sec,
        pc_active_display=pc_active_display,
        pc_online=pc_online,
        primary_branch=primary_office_assign.office.name if primary_office_assign else '',
        is_caller_capable=caller_capable,
        today_call_stats=today_call_stats,
        today_work_report_submitted=today_work_report_submitted,
        it_team_members=it_team_members,
        it_team_pending_reviews=it_team_pending_reviews,
        it_team_pending_due_requests=it_team_pending_due_requests,
        leave_counts=LeaveRequest.objects.filter(employee=request.user).values('status').annotate(count=Count('id')),
        projects=Project.objects.filter(employee=request.user).exclude(status='COMPLETED').order_by('due_date')[:8],
        recent_reports=WorkReport.objects.filter(employee=request.user).defer('photo').order_by('-date')[:5],
        reminders=FollowUp.objects.filter(
            caller=request.user,
            lead__assigned_caller=request.user,
            status='PENDING',
            scheduled_at__lte=timezone.now() + timedelta(days=1),
        ).filter(
            Q(lead__qualification__isnull=True) | Q(lead__qualification__reminder_enabled=True)
        ).select_related('lead').order_by('scheduled_at')[:10],
        next_holidays=Holiday.objects.filter(date__gte=today).order_by('date')[:4],
    )


@workspace(management=True)
def employees(request):
    from apps.tenants.scoping import org_qs
    query = org_qs(User.objects.select_related('manager'), request).order_by('is_active', 'first_name', 'username')
    if request.GET.get('status') == 'inactive':
        query = query.filter(is_active=False)
    if request.GET.get('q'):
        q = request.GET['q']
        query = query.filter(Q(username__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q))
    if request.GET.get('role') in User.Role.values:
        query = query.filter(role=request.GET['role'])
    records = paginate(request, query)
    rows = []
    for user in records:
        can_edit = request.user.role in ADMINS and user.pk != request.user.pk and (request.user.role == 'SUPER_ADMIN' or user.role not in ADMINS)
        role_display = 'IT · Team Lead' if user.is_it_team_lead_active else user.get_role_display()
        manager_display = (
            f"{employee_name(user.manager)} (IT Lead)" if user.manager and user.manager.is_it_team_lead_active
            else (employee_name(user.manager) if user.manager else '—')
        )
        rows.append({'cells': [user, user.username, user.email, role_display, manager_display, 'Active' if user.is_active else 'Inactive / awaiting approval'],
                     'url': reverse('web:employee-edit', args=[user.pk]) if can_edit else '', 'label': 'Manage'})
    return table_page(request, 'All employees', 'employees', ['Name', 'Username', 'Email', 'Role', 'Reports To', 'Account'], rows, records=records,
                      search=True, subtitle='All departments, employee approvals, IT team leadership and account roles.')


@roles(ADMINS)
def employee_edit(request, pk):
    from apps.accounts.capabilities import it_team_members_qs
    from apps.billing.entitlements import check_seat_limit
    from apps.tenants.scoping import assert_same_org
    employee = get_object_or_404(User, pk=pk)
    assert_same_org(employee, request)
    if employee.pk == request.user.pk or (request.user.role != 'SUPER_ADMIN' and employee.role in ADMINS):
        raise PermissionDenied
    was_active = employee.is_active
    old_shift_workflow_enabled = employee.shift_workflow_enabled
    old_geofence_enforced = employee.shift_geofence_enforced
    old_is_it_team_lead = employee.is_it_team_lead
    form = EmployeeForm(request.POST or None, instance=employee, actor=request.user)
    if request.method == 'POST' and form.is_valid():
        will_be_active = bool(form.cleaned_data.get('is_active', employee.is_active))
        if not was_active and will_be_active:
            seat_ok, used_seats, max_seats = check_seat_limit(getattr(request, 'organization', None), additional=1)
            if not seat_ok:
                messages.error(
                    request,
                    f'Seat limit reached ({used_seats}/{max_seats} active employees on your plan). '
                    f'Upgrade your subscription under Billing to activate additional employees.',
                )
                return redirect('web:employee-edit', pk=employee.pk)
        form.save()
        if 'shift_workflow_enabled' in form.cleaned_data:
            new_wf = form.cleaned_data['shift_workflow_enabled']
            if old_shift_workflow_enabled != new_wf:
                audit(request, 'POLICY', f'Admin {request.user.username} changed shift_workflow_enabled for {employee.username} (id={employee.pk}) from {old_shift_workflow_enabled} to {new_wf}')
        if 'shift_geofence_enforced' in form.cleaned_data:
            new_geofence_enforced = form.cleaned_data['shift_geofence_enforced']
            if old_geofence_enforced != new_geofence_enforced:
                audit(request, 'POLICY', f'Admin {request.user.username} changed shift_geofence_enforced for {employee.username} (id={employee.pk}) from {old_geofence_enforced} to {new_geofence_enforced}')
        if 'is_it_team_lead' in form.cleaned_data and old_is_it_team_lead != employee.is_it_team_lead:
            audit(request, 'POLICY', f'Admin {request.user.username} changed is_it_team_lead for {employee.username} (id={employee.pk}) from {old_is_it_team_lead} to {employee.is_it_team_lead}')
        team_count = it_team_members_qs(employee).count()
        audit(request, 'EMPLOYEE', f'Updated account {employee.pk}; role {employee.role}; it_team_lead={employee.is_it_team_lead}; it_team_members={team_count}; caller_cap={employee.can_act_as_caller}; counselor_cap={employee.can_act_as_counselor}; message_cap={employee.can_contact_via_message}; shift_workflow_enabled={employee.shift_workflow_enabled}; shift_geofence_enforced={employee.shift_geofence_enforced}; active {employee.is_active}')
        messages.success(request, 'Employee account updated.')
        return redirect('web:employees')

    from apps.activity.models import EmployeeOfficeAssignment
    primary_assignment = EmployeeOfficeAssignment.objects.filter(
        user=employee, is_active=True, is_primary=True
    ).select_related('office').first()
    additional_assignments = list(EmployeeOfficeAssignment.objects.filter(
        user=employee, is_active=True, is_primary=False
    ).select_related('office'))

    return page(
        request,
        'employee_manage',
        'employees',
        title=f'Manage {employee_name(employee)}',
        form=form,
        employee=employee,
        direct_it_team_members=list(it_team_members_qs(employee)),
        primary_office=primary_assignment.office if primary_assignment else None,
        additional_offices=[a.office for a in additional_assignments],
        subtitle='Activate an approved employee account and assign their department role.',
    )


@workspace(employee=True)
def leaves(request):
    base_query = scoped(LeaveRequest.objects.select_related('employee', 'reviewer'), request.user)
    date_filtered_query, filters = filtered(request, base_query, 'start_date')
    query = date_filtered_query

    q = request.GET.get('q', '').strip()
    if q:
        query = query.filter(
            Q(employee__username__icontains=q)
            | Q(employee__first_name__icontains=q)
            | Q(employee__last_name__icontains=q)
            | Q(reason__icontains=q)
        )

    status = request.GET.get('status', '').strip()
    if status in LeaveRequest.Status.values:
        query = query.filter(status=status)

    stats_query = date_filtered_query
    if q:
        stats_query = stats_query.filter(
            Q(employee__username__icontains=q)
            | Q(employee__first_name__icontains=q)
            | Q(employee__last_name__icontains=q)
            | Q(reason__icontains=q)
        )

    total_requests = stats_query.count()
    pending_requests = stats_query.filter(status=LeaveRequest.Status.PENDING).count()
    approved_requests = stats_query.filter(status=LeaveRequest.Status.APPROVED).count()
    rejected_requests = stats_query.filter(status__in=[LeaveRequest.Status.REJECTED, LeaveRequest.Status.CANCELLED]).count()

    active_filters_count = sum(
        1 for v in [
            q,
            status,
            request.GET.get('period'),
            request.GET.get('start_date'),
            request.GET.get('end_date'),
            request.GET.get('employee'),
        ] if v
    )

    return page(
        request,
        'leaves',
        'leaves',
        records=paginate(request, query.order_by('-created_at')),
        filters=filters,
        selected_status=status,
        search_query=q,
        total_requests=total_requests,
        pending_requests=pending_requests,
        approved_requests=approved_requests,
        rejected_requests=rejected_requests,
        active_filters_count=active_filters_count,
    )


@workspace(employee=True)
def leave_apply(request):
    with transaction.atomic():
        employee = User.objects.select_for_update().get(pk=request.user.pk)
        form = LeaveForm(request.POST or None, employee=employee)
        if request.method == 'POST' and form.is_valid():
            leave = form.save(commit=False)
            leave.employee = employee
            leave.save()
            from apps.notifications.services import notify_admins_about_leave_request
            transaction.on_commit(lambda: notify_admins_about_leave_request(leave))
            audit(request, 'LEAVE', f'Applied for leave #{leave.pk}: {leave.start_date} to {leave.end_date}')
            messages.success(request, 'Leave application submitted for review.')
            return redirect('web:leaves')
    return form_page(request, 'Apply for leave', form, 'leaves', subtitle='Your request goes to management for approval. Days shown are calendar days.')


@require_POST
@workspace(employee=True)
@transaction.atomic
def leave_action(request, pk):
    leave = get_object_or_404(LeaveRequest.objects.select_for_update(), pk=pk)
    action = request.POST.get('action')
    if leave.status != 'PENDING':
        messages.error(request, 'This request has already been reviewed or cancelled.')
    elif action == 'cancel' and leave.employee_id == request.user.pk:
        leave.status = 'CANCELLED'
        leave.save(update_fields=['status'])
        audit(request, 'LEAVE', f'Cancelled leave #{pk}')
    elif action in {'approve', 'reject'} and request.user.role in MANAGEMENT and leave.employee_id != request.user.pk:
        leave.status = 'APPROVED' if action == 'approve' else 'REJECTED'
        leave.reviewer = request.user
        leave.review_note = request.POST.get('review_note', '').strip()[:2000]
        leave.reviewed_at = timezone.now()
        leave.save()
        audit(request, 'LEAVE', f'{leave.status} leave #{pk}')
        messages.success(request, 'Leave decision saved.')
    else:
        raise PermissionDenied
    return redirect('web:leaves')


@workspace(employee=True)
def attendance(request):
    from .attendance_services import (
        ATTENDANCE_SOURCE_CHOICES,
        ATTENDANCE_STATUS_CHOICES,
        PAYROLL_MATRIX_CODES,
        build_payroll_attendance_report,
        get_attendance_leaderboard,
        get_attendance_records,
        get_daily_summary_kpis,
        get_monthly_totals_from_records,
        get_next_month_key,
        get_previous_month_key,
        parse_month_bounds,
    )

    today = timezone.localdate()
    view_param = request.GET.get('view', '').strip().lower()
    month_param = request.GET.get('month', '').strip()
    date_str = request.GET.get('date', '').strip()
    date_from_str = request.GET.get('date_from', '').strip()
    date_to_str = request.GET.get('date_to', '').strip()
    only_needs_review = request.GET.get('review', '').strip().lower() in {'1', 'true', 'needs_review'}

    # 1. Determine view mode & parse period bounds cleanly
    if view_param == 'payroll':
        view_mode = 'payroll'
    elif view_param == 'range' or (not view_param and (date_from_str or date_to_str)):
        view_mode = 'range'
    elif view_param == 'daily' or (not view_param and date_str):
        view_mode = 'daily'
    else:
        view_mode = 'payroll'

    # Month bounds (always available for Payment Report switching & export)
    month_hint = month_param or (
        date_str[:7] if len(date_str) >= 7 else (date_from_str[:7] if len(date_from_str) >= 7 else None)
    )
    month_start, month_end, selected_month_key, selected_month_label, month_calendar_days = parse_month_bounds(
        month_hint,
        today=today,
    )
    this_month_key = today.strftime('%Y-%m')
    prev_month_key = get_previous_month_key(this_month_key)
    prev_nav_month_key = get_previous_month_key(selected_month_key)
    next_nav_month_key = get_next_month_key(selected_month_key)

    if view_mode == 'payroll':
        target_date = today
        start_date = month_start
        end_date = month_end
    elif view_mode == 'daily':
        if date_str:
            try:
                target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                messages.warning(request, f"Invalid date '{date_str}'. Expected format YYYY-MM-DD. Showing today's records.")
                target_date = today
        else:
            target_date = today
        start_date = target_date
        end_date = target_date
    else:
        target_date = today
        if date_from_str:
            try:
                start_date = datetime.strptime(date_from_str, '%Y-%m-%d').date()
            except ValueError:
                messages.warning(request, f"Invalid 'From' date '{date_from_str}'. Expected format YYYY-MM-DD.")
                start_date = month_start
        else:
            start_date = month_start

        if date_to_str:
            try:
                end_date = datetime.strptime(date_to_str, '%Y-%m-%d').date()
            except ValueError:
                messages.warning(request, f"Invalid 'To' date '{date_to_str}'. Expected format YYYY-MM-DD.")
                end_date = today
        else:
            end_date = today

        if start_date > end_date:
            messages.info(request, f"Reversed date range detected. Automatically adjusted from {end_date} to {start_date}.")
            start_date, end_date = end_date, start_date

    # 2. Employee filter with validation & authorization (Admins, Managers, and Accountants)
    can_view_org_attendance = (
        request.user.role in ATTENDANCE_ORG_ROLES or getattr(request.user, "is_superuser", False)
    )
    employee_param = request.GET.get('employee', '').strip() or request.GET.get('employee_id', '').strip()
    employee_id = None
    if employee_param:
        if employee_param.isdigit():
            req_emp_id = int(employee_param)
            if not can_view_org_attendance:
                if req_emp_id != request.user.pk:
                    messages.error(request, "Access denied: You are only authorized to view your own attendance records.")
                    req_emp_id = request.user.pk
                employee_id = req_emp_id
            elif request.user.role == User.Role.MANAGER:
                from apps.activity.models import EmployeeOfficeAssignment
                mgr_branch_ids = list(EmployeeOfficeAssignment.objects.filter(
                    user=request.user, is_active=True
                ).values_list('office_id', flat=True))
                if mgr_branch_ids:
                    is_allowed = EmployeeOfficeAssignment.objects.filter(
                        user_id=req_emp_id, office_id__in=mgr_branch_ids, is_active=True
                    ).exists()
                    if not is_allowed and req_emp_id != request.user.pk:
                        messages.error(request, "Access denied: Selected employee is not assigned to your authorized branch.")
                        req_emp_id = -1
                employee_id = req_emp_id
            else:
                employee_id = req_emp_id
        else:
            messages.warning(request, f"Invalid employee ID '{employee_param}'.")
            employee_id = -1
    elif not can_view_org_attendance:
        employee_id = request.user.pk

    # 3. Branch filter with validation & authorization
    from apps.activity.models import OfficeLocation
    branch_param = request.GET.get('branch', '').strip() or request.GET.get('branch_id', '').strip()
    branch_id = None
    if branch_param:
        branch_obj = OfficeLocation.objects.filter(id=branch_param, is_active=True).first()
        if not branch_obj:
            messages.warning(request, f"Branch '{branch_param}' not found.")
            branch_id = "00000000-0000-0000-0000-000000000000"
        elif request.user.role == User.Role.MANAGER:
            from apps.activity.models import EmployeeOfficeAssignment
            is_mgr_branch = EmployeeOfficeAssignment.objects.filter(
                user=request.user, office_id=branch_param, is_active=True
            ).exists()
            if not is_mgr_branch:
                messages.error(request, "Access denied: You are not authorized to view this branch.")
                branch_id = "00000000-0000-0000-0000-000000000000"
            else:
                branch_id = branch_param
        else:
            branch_id = branch_param

    # 4. Status & Source filter validation
    status_filter = request.GET.get('status', '').strip().upper()
    valid_status_codes = {c[0] for c in ATTENDANCE_STATUS_CHOICES} | {"ACTIVE", "ON_LEAVE"}
    if status_filter and status_filter not in valid_status_codes:
        messages.warning(request, f"Unknown attendance status filter '{status_filter}'.")

    source_filter = request.GET.get('source', '').strip().upper()
    valid_source_codes = {c[0] for c in ATTENDANCE_SOURCE_CHOICES}
    if source_filter and source_filter not in valid_source_codes:
        messages.warning(request, f"Unknown attendance source filter '{source_filter}'.")
        source_filter = ""

    # 5. Free-text search filter
    search_q = request.GET.get('q', '').strip()

    # 6. Exports & Primary Data Fetch
    export_format = request.GET.get('export', '').strip().lower()
    valid_branch_id = branch_id if branch_id != "00000000-0000-0000-0000-000000000000" else None

    if export_format in {'payroll_xlsx', 'payroll_csv'} or (view_mode == 'payroll' and export_format in {'xlsx', 'csv'}):
        p_start = start_date if view_mode == 'range' else month_start
        p_end = end_date if view_mode == 'range' else month_end
        payroll_export_report = build_payroll_attendance_report(
            user=request.user,
            start_date=p_start,
            end_date=p_end,
            employee_id=employee_id,
            branch_id=branch_id,
            q=search_q if search_q else None,
            only_needs_review=only_needs_review,
            source_filter=source_filter if source_filter else None,
        )
        fname_base = (
            f"attendance_payroll_{payroll_export_report.month_key}"
            if payroll_export_report.is_full_month
            else f"attendance_payroll_{p_start.isoformat()}_to_{p_end.isoformat()}"
        )
        if export_format in {'payroll_csv', 'csv'}:
            from .export_utils import export_payroll_attendance_csv
            return export_payroll_attendance_csv(payroll_export_report, filename=f"{fname_base}.csv")
        from .export_utils import export_payroll_attendance_excel
        return export_payroll_attendance_excel(payroll_export_report, filename=f"{fname_base}.xlsx")

    payroll_report = None
    records = []
    kpis = None
    monthly_totals = None

    if view_mode == 'payroll':
        payroll_report = build_payroll_attendance_report(
            user=request.user,
            start_date=month_start,
            end_date=month_end,
            employee_id=employee_id,
            branch_id=branch_id,
            q=search_q if search_q else None,
            only_needs_review=only_needs_review,
            source_filter=source_filter if source_filter else None,
        )
        records = payroll_report.daily_records
    else:
        records = get_attendance_records(
            user=request.user,
            start_date=start_date,
            end_date=end_date,
            employee_id=employee_id,
            branch_id=branch_id,
            status_filter=status_filter if status_filter else None,
            q=search_q if search_q else None,
            source_filter=source_filter if source_filter else None,
        )

        # Daily/Range exports preserve exact Attendance Records format
        if export_format in {'csv', 'xlsx'}:
            filename_base = f"attendance_{start_date.isoformat()}" if start_date == end_date else f"attendance_{start_date.isoformat()}_to_{end_date.isoformat()}"
            if export_format == 'csv':
                from .export_utils import export_attendance_csv
                return export_attendance_csv(records, filename=f"{filename_base}.csv")
            from .export_utils import export_attendance_excel
            return export_attendance_excel(records, filename=f"{filename_base}.xlsx")

        if view_mode == 'daily':
            kpis = get_daily_summary_kpis(
                user=request.user,
                target_date=start_date,
                branch_id=valid_branch_id,
                employee_id=employee_id if employee_id and employee_id > 0 else None,
                source_filter=source_filter if source_filter else None,
            )
        else:
            monthly_totals = get_monthly_totals_from_records(records)

    # 8b. Employee Attendance Leaderboard
    leaderboard_period = request.GET.get('leaderboard_period', 'this_month').strip().lower()
    lb_date_from_str = request.GET.get('lb_date_from', '').strip()
    lb_date_to_str = request.GET.get('lb_date_to', '').strip()
    lb_date_from = None
    lb_date_to = None
    if lb_date_from_str and lb_date_to_str:
        try:
            lb_date_from = datetime.strptime(lb_date_from_str, '%Y-%m-%d').date()
            lb_date_to = datetime.strptime(lb_date_to_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    attendance_leaderboard = get_attendance_leaderboard(
        user=request.user,
        period=leaderboard_period,
        date_from=lb_date_from,
        date_to=lb_date_to,
        branch_id=valid_branch_id,
        top_n=50,
    )

    # 9. Accessible employees and branches for filter dropdowns
    if can_view_org_attendance:
        if request.user.role == User.Role.MANAGER:
            from apps.activity.models import EmployeeOfficeAssignment
            mgr_branch_ids = list(EmployeeOfficeAssignment.objects.filter(
                user=request.user, is_active=True
            ).values_list('office_id', flat=True))
            all_branches = OfficeLocation.objects.filter(id__in=mgr_branch_ids, is_active=True).order_by('name')
            assigned_user_ids = EmployeeOfficeAssignment.objects.filter(
                office_id__in=mgr_branch_ids, is_active=True
            ).values_list('user_id', flat=True)
            all_employees = User.objects.filter(pk__in=assigned_user_ids, is_active=True).order_by('first_name', 'username')
        else:
            all_branches = OfficeLocation.objects.filter(is_active=True).order_by('name')
            all_employees = User.objects.filter(is_active=True).order_by('first_name', 'username')
    else:
        all_branches = OfficeLocation.objects.none()
        all_employees = User.objects.filter(pk=request.user.pk)

    # 10. Query string builders for pagination and export preservation
    filter_params_dict = request.GET.copy()
    filter_params_dict.pop('page', None)
    filter_params_dict.pop('export', None)
    filter_params_dict.pop('leaderboard_period', None)
    filter_params_dict['view'] = view_mode
    if view_mode == 'payroll':
        filter_params_dict['month'] = selected_month_key
        filter_params_dict.pop('date', None)
        filter_params_dict.pop('date_from', None)
        filter_params_dict.pop('date_to', None)
    elif view_mode == 'daily':
        filter_params_dict['date'] = start_date.strftime('%Y-%m-%d')
        filter_params_dict.pop('date_from', None)
        filter_params_dict.pop('date_to', None)
        filter_params_dict.pop('month', None)
    else:
        filter_params_dict['date_from'] = start_date.strftime('%Y-%m-%d')
        filter_params_dict['date_to'] = end_date.strftime('%Y-%m-%d')
        filter_params_dict.pop('date', None)
        filter_params_dict.pop('month', None)

    filter_params = filter_params_dict.urlencode()
    export_query_string = filter_params

    source_base_dict = filter_params_dict.copy()
    source_base_dict.pop('source', None)
    source_base_qs = source_base_dict.urlencode()

    payroll_qs_dict = request.GET.copy()
    payroll_qs_dict.pop('page', None)
    payroll_qs_dict.pop('export', None)
    payroll_qs_dict.pop('leaderboard_period', None)
    payroll_qs_dict['month'] = selected_month_key
    payroll_export_query_string = payroll_qs_dict.urlencode()

    # 11. Pagination
    paginated_records = paginate(request, records)
    page_obj = paginated_records

    pending_corrections_count = (
        AttendanceCorrectionRequest.objects.filter(status='PENDING').count()
        if request.user.role in MANAGEMENT or getattr(request.user, "is_superuser", False) else 0
    )

    return page(
        request,
        'attendance_dashboard',
        'attendance',
        page_obj=page_obj,
        records=page_obj,
        payroll_report=payroll_report,
        kpis=kpis,
        monthly_totals=monthly_totals,
        view_mode=view_mode,
        target_date=target_date,
        selected_date_str=target_date.strftime('%Y-%m-%d'),
        selected_date_from_str=start_date.strftime('%Y-%m-%d'),
        selected_date_to_str=end_date.strftime('%Y-%m-%d'),
        selected_month_key=selected_month_key,
        selected_month_label=selected_month_label,
        month_start_iso=month_start.isoformat(),
        month_end_iso=month_end.isoformat(),
        month_calendar_days=month_calendar_days,
        this_month_key=this_month_key,
        prev_month_key=prev_month_key,
        prev_nav_month_key=prev_nav_month_key,
        next_nav_month_key=next_nav_month_key,
        only_needs_review=only_needs_review,
        selected_employee=employee_id if employee_id and employee_id > 0 else None,
        selected_employee_id=str(employee_id) if employee_id and employee_id > 0 else "",
        selected_branch=valid_branch_id,
        selected_branch_id=str(valid_branch_id) if valid_branch_id else "",
        selected_status=status_filter,
        status_choices=ATTENDANCE_STATUS_CHOICES,
        selected_source=source_filter,
        source_choices=ATTENDANCE_SOURCE_CHOICES,
        source_base_qs=source_base_qs,
        payroll_matrix_codes=PAYROLL_MATRIX_CODES,
        all_branches=all_branches,
        all_employees=all_employees,
        can_view_org_attendance=can_view_org_attendance,
        filter_params=filter_params,
        export_query_string=export_query_string,
        payroll_export_query_string=payroll_export_query_string,
        search_q=search_q,
        pending_corrections_count=pending_corrections_count,
        attendance_leaderboard=attendance_leaderboard,
        leaderboard_period=leaderboard_period,
        leaderboard_open=bool(request.GET.get('leaderboard_period')),
    )


@workspace(employee=True)
def employee_attendance_history(request, user_id):
    from .attendance_services import (
        ATTENDANCE_SOURCE_CHOICES,
        ATTENDANCE_STATUS_CHOICES,
        build_payroll_attendance_report,
        get_attendance_records,
        get_monthly_totals_from_records,
        get_previous_month_key,
        parse_month_bounds,
    )

    target_employee = get_object_or_404(User, pk=user_id)
    can_view_org_attendance = (
        request.user.role in ATTENDANCE_ORG_ROLES or getattr(request.user, "is_superuser", False)
    )
    if request.user.pk != target_employee.pk and not can_view_org_attendance:
        raise PermissionDenied

    today = timezone.localdate()
    month_param = request.GET.get('month', '').strip()
    date_from_str = request.GET.get('date_from', '').strip()
    date_to_str = request.GET.get('date_to', '').strip()
    status_filter = request.GET.get('status', '').strip().upper()
    source_filter = request.GET.get('source', '').strip().upper()
    valid_source_codes = {c[0] for c in ATTENDANCE_SOURCE_CHOICES}
    if source_filter and source_filter not in valid_source_codes:
        source_filter = ""
    export_format = request.GET.get('export', '').strip().lower()

    this_month_key = today.strftime('%Y-%m')
    prev_month_key = get_previous_month_key(this_month_key)

    if month_param:
        start_date, end_date, selected_month_key, selected_month_label, _ = parse_month_bounds(month_param, today=today)
    elif date_from_str or date_to_str:
        try:
            start_date = datetime.strptime(date_from_str, '%Y-%m-%d').date() if date_from_str else today.replace(day=1)
        except ValueError:
            start_date = today.replace(day=1)
        try:
            end_date = datetime.strptime(date_to_str, '%Y-%m-%d').date() if date_to_str else today
        except ValueError:
            end_date = today
        selected_month_key = start_date.strftime('%Y-%m')
        selected_month_label = f"{start_date.strftime('%d %b %Y')} – {end_date.strftime('%d %b %Y')}"
    else:
        start_date, end_date, selected_month_key, selected_month_label, _ = parse_month_bounds(this_month_key, today=today)

    if end_date < start_date:
        start_date, end_date = end_date, start_date

    emp_payroll_report = build_payroll_attendance_report(
        user=request.user,
        start_date=start_date,
        end_date=end_date,
        employee_id=target_employee.pk,
    )
    employee_payroll_row = emp_payroll_report.rows[0] if emp_payroll_report.rows else None

    records = get_attendance_records(
        user=request.user,
        start_date=start_date,
        end_date=end_date,
        employee_id=target_employee.pk,
        status_filter=status_filter if status_filter else None,
        source_filter=source_filter if source_filter else None,
    )

    if export_format == 'payroll_xlsx':
        from .export_utils import export_payroll_attendance_excel
        fname = f"attendance_payroll_{target_employee.username}_{start_date.isoformat()}_to_{end_date.isoformat()}.xlsx"
        return export_payroll_attendance_excel(emp_payroll_report, filename=fname)

    if export_format in {'csv', 'xlsx'}:
        filename_base = f"attendance_{target_employee.username}_{start_date.isoformat()}_to_{end_date.isoformat()}"
        if export_format == 'csv':
            from .export_utils import export_attendance_csv
            return export_attendance_csv(records, filename=f"{filename_base}.csv")
        from .export_utils import export_attendance_excel
        return export_attendance_excel(records, filename=f"{filename_base}.xlsx")

    monthly_totals = get_monthly_totals_from_records(records)

    from apps.activity.models import EmployeeOfficeAssignment
    primary_assignment = EmployeeOfficeAssignment.objects.filter(
        user=target_employee, is_active=True, is_primary=True
    ).select_related('office').first()

    history_params = request.GET.copy()
    history_params.pop('export', None)
    history_params['date_from'] = start_date.strftime('%Y-%m-%d')
    history_params['date_to'] = end_date.strftime('%Y-%m-%d')
    if status_filter:
        history_params['status'] = status_filter
    if source_filter:
        history_params['source'] = source_filter
    export_query_string = history_params.urlencode()

    is_admin_or_manager = (request.user.role in MANAGEMENT or getattr(request.user, 'is_superuser', False))
    is_own_history = (request.user.pk == target_employee.pk)
    has_pc_tracking = bool(
        (employee_payroll_row and employee_payroll_row.has_pc_attendance)
        or getattr(target_employee, 'desktop_tracking_enabled', False)
    )

    return page(
        request,
        'employee_attendance_history',
        'attendance',
        target_employee=target_employee,
        primary_branch=primary_assignment.office if primary_assignment else None,
        records=records,
        monthly_totals=monthly_totals,
        employee_payroll_row=employee_payroll_row,
        selected_date_from=start_date,
        selected_date_to=end_date,
        selected_date_from_str=start_date.isoformat(),
        selected_date_to_str=end_date.isoformat(),
        selected_month_key=selected_month_key,
        selected_month_label=selected_month_label,
        this_month_key=this_month_key,
        prev_month_key=prev_month_key,
        selected_status=status_filter,
        status_choices=ATTENDANCE_STATUS_CHOICES,
        selected_source=source_filter,
        source_choices=ATTENDANCE_SOURCE_CHOICES,
        has_pc_tracking=has_pc_tracking,
        export_query_string=export_query_string,
        is_admin_or_manager=is_admin_or_manager,
        is_own_history=is_own_history,
    )


@workspace(management=True)
def attendance_corrections_list(request):
    selected_status = request.GET.get('status', '').strip()
    query = AttendanceCorrectionRequest.objects.select_related('employee', 'reviewed_by').order_by('-pk')
    is_admin = request.user.role in ADMINS or getattr(request.user, 'is_superuser', False)
    if not is_admin and request.user.role == 'MANAGER':
        query = query.filter(Q(employee__manager=request.user) | Q(employee=request.user))
    if selected_status:
        query = query.filter(status=selected_status)

    return page(
        request,
        'attendance_corrections',
        'attendance',
        requests=list(query),
        selected_status=selected_status,
    )


@require_POST
@workspace(management=True)
@transaction.atomic
def attendance_correction_action(request, pk):
    correction = get_object_or_404(AttendanceCorrectionRequest.objects.select_for_update(), pk=pk)

    # Prevent re-reviewing already resolved requests
    if correction.status != AttendanceCorrectionRequest.Status.PENDING:
        messages.error(request, f'Attendance request #{correction.pk} has already been {correction.status.lower()}.')
        return redirect('web:attendance-corrections')

    # Prevent self-approval (managers or admins cannot approve their own requests)
    if correction.employee_id == request.user.id:
        messages.error(request, 'You cannot review your own attendance request.')
        return redirect('web:attendance-corrections')

    # Enforce team scoping: managers can only approve/reject requests for employees in their team
    is_admin = request.user.role in ADMINS or getattr(request.user, 'is_superuser', False)
    if not is_admin:
        if request.user.role == 'MANAGER':
            if correction.employee.manager_id != request.user.id:
                messages.error(request, 'You can only review attendance requests for employees in your team.')
                return redirect('web:attendance-corrections')
        else:
            messages.error(request, 'You do not have permission to review attendance requests.')
            return redirect('web:attendance-corrections')

    action = request.POST.get('action', '').strip().upper()
    notes = request.POST.get('review_notes', '').strip()

    if action not in {'APPROVE', 'REJECT'}:
        messages.error(request, 'Invalid action specified.')
        return redirect('web:attendance-corrections')

    new_status = AttendanceCorrectionRequest.Status.APPROVED if action == 'APPROVE' else AttendanceCorrectionRequest.Status.REJECTED
    correction.status = new_status
    correction.reviewed_by = request.user
    correction.reviewed_at = timezone.now()
    correction.review_notes = notes
    correction.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'review_notes'])

    if action == 'APPROVE':
        if correction.request_type == AttendanceCorrectionRequest.RequestType.EARLY_SHIFT_END:
            from apps.activity.models import PolicyException, WorkSession
            from datetime import datetime, time

            # Bind to employee session on requested date if not already bound
            if not correction.session:
                sess = WorkSession.objects.filter(
                    user=correction.employee,
                    date=correction.date,
                    status=WorkSession.Status.ACTIVE,
                ).first()
                if not sess:
                    sess = WorkSession.objects.filter(
                        user=correction.employee,
                        date=correction.date,
                    ).order_by('-started_at').first()
                if sess:
                    correction.session = sess
                    correction.save(update_fields=['session'])

            start_of_day = timezone.make_aware(datetime.combine(correction.date, time.min))
            end_of_day = timezone.make_aware(datetime.combine(correction.date, time.max))
            valid_from = correction.requested_end or start_of_day

            PolicyException.objects.create(
                user=correction.employee,
                rule_type=PolicyException.RuleType.MIN_DURATION,
                reason=f"Approved Early Shift-End Request #{correction.pk} by {request.user.username}: {correction.reason}",
                requested_by=correction.employee,
                approved_by=request.user,
                is_approved=True,
                approved_at=timezone.now(),
                valid_from=valid_from,
                valid_until=end_of_day,
                is_active=True,
            )
        elif correction.request_type == AttendanceCorrectionRequest.RequestType.LATE_ARRIVAL:
            att = Attendance.objects.filter(employee=correction.employee, date=correction.date).first()
            if att:
                approval_note = f"Late Arrival Approved by {request.user.get_role_display()} {request.user.username}"
                if notes:
                    approval_note += f": {notes}"
                if att.login_remark:
                    if approval_note not in att.login_remark:
                        att.login_remark = f"{att.login_remark} | {approval_note}"[:500]
                else:
                    att.login_remark = approval_note[:500]
                att.save(update_fields=['login_remark'])
        elif correction.request_type == AttendanceCorrectionRequest.RequestType.MISSING_CHECKOUT:
            from apps.activity.models import WorkSession
            sess = correction.session or WorkSession.objects.filter(
                user=correction.employee, date=correction.date
            ).order_by('-started_at').first()
            if sess and correction.requested_end:
                sess.ended_at = correction.requested_end
                sess.status = WorkSession.Status.COMPLETED
                sess.closure_reason = WorkSession.ClosureReason.ADMIN_OVERRIDE
                sess.closed_by = request.user
                sess.admin_closure_note = f"Approved missing checkout #{correction.pk} by {request.user.username}: {notes or correction.reason}"
                sess.save(update_fields=['ended_at', 'status', 'closure_reason', 'closed_by', 'admin_closure_note'])
            att = correction.attendance or Attendance.objects.filter(
                employee=correction.employee, date=correction.date
            ).first()
            if att and correction.requested_end:
                if not att.checked_out or att.checked_out > correction.requested_end:
                    att.checked_out = correction.requested_end
                    remark = f"Missing Checkout Approved by {request.user.get_role_display()} {request.user.username}"
                    if notes:
                        remark += f": {notes}"
                    att.login_remark = f"{att.login_remark} | {remark}".strip(' |')[:500]
                    att.save(update_fields=['checked_out', 'login_remark'])

    reviewer_role = request.user.get_role_display()
    verb = "approved" if action == "APPROVE" else "rejected"
    audit(request, 'POLICY', f'{reviewer_role} {request.user.username} {verb} attendance correction #{correction.pk} ({correction.get_request_type_display()}) for {correction.employee.username}')
    messages.success(request, f'Attendance request #{correction.pk} ({correction.get_request_type_display()}) marked as {new_status}.')
    return redirect('web:attendance-corrections')


@workspace(employee=True)
def attendance_correction_submit(request):
    from .workforce_forms import AttendanceCorrectionRequestForm
    from apps.activity.models import WorkSession

    initial = {}
    if request.method == 'GET':
        if request.GET.get('date'):
            initial['date'] = request.GET.get('date')
        if request.GET.get('type'):
            initial['request_type'] = request.GET.get('type')
        elif request.GET.get('request_type'):
            initial['request_type'] = request.GET.get('request_type')

    form = AttendanceCorrectionRequestForm(request.POST or None, initial=initial, user=request.user)
    if request.method == 'POST' and form.is_valid():
        correction = form.save(commit=False)
        correction.employee = request.user
        correction.status = AttendanceCorrectionRequest.Status.PENDING

        # Associate matching session / attendance on requested date
        target_d = correction.date
        sess = WorkSession.objects.filter(user=request.user, date=target_d, status=WorkSession.Status.ACTIVE).first()
        if not sess:
            sess = WorkSession.objects.filter(user=request.user, date=target_d).order_by('-started_at').first()
        correction.session = sess

        att = Attendance.objects.filter(employee=request.user, date=target_d).first()
        correction.attendance = att

        correction.save()
        from apps.notifications.services import notify_admins_about_attendance_correction
        transaction.on_commit(lambda: notify_admins_about_attendance_correction(correction))
        audit(request, 'POLICY', f'Employee {request.user.username} submitted attendance correction #{correction.pk} for {correction.date} ({correction.request_type})')
        messages.success(request, f'Attendance correction request #{correction.pk} submitted successfully.')
        return redirect('web:attendance-corrections' if request.user.role in MANAGEMENT else 'web:attendance')

    return page(
        request,
        'attendance_correction_form',
        'attendance',
        form=form,
        is_admin_mode=False,
    )


@workspace(management=True)
@transaction.atomic
def attendance_correction_admin_create(request):
    from .workforce_forms import AdminAttendanceCorrectionForm
    from apps.activity.models import PolicyException, WorkSession
    from datetime import datetime, time

    initial = {}
    if request.method == 'GET':
        if request.GET.get('employee'):
            initial['employee'] = request.GET.get('employee')
        if request.GET.get('date'):
            initial['date'] = request.GET.get('date')
        if request.GET.get('type'):
            initial['request_type'] = request.GET.get('type')
        elif request.GET.get('request_type'):
            initial['request_type'] = request.GET.get('request_type')

    form = AdminAttendanceCorrectionForm(request.POST or None, initial=initial, actor=request.user)
    if request.method == 'POST' and form.is_valid():
        correction = form.save(commit=False)
        target_emp = correction.employee
        target_d = correction.date

        # Scope check: Managers can only adjust their direct reports
        is_admin = request.user.role in ADMINS or getattr(request.user, 'is_superuser', False)
        if not is_admin and request.user.role == 'MANAGER':
            if target_emp.manager_id != request.user.id and target_emp.id != request.user.id:
                messages.error(request, 'You do not have permission to adjust attendance for employees outside your team.')
                return redirect('web:attendance-corrections')

        sess = WorkSession.objects.filter(user=target_emp, date=target_d, status=WorkSession.Status.ACTIVE).first()
        if not sess:
            sess = WorkSession.objects.filter(user=target_emp, date=target_d).order_by('-started_at').first()
        correction.session = sess

        att = Attendance.objects.filter(employee=target_emp, date=target_d).first()
        correction.attendance = att

        correction.reviewed_by = request.user
        correction.reviewed_at = timezone.now()
        if not correction.review_notes:
            correction.review_notes = f"Direct administrative adjustment by {request.user.get_role_display()} {request.user.username}"

        correction.save()

        if correction.status == AttendanceCorrectionRequest.Status.APPROVED:
            if correction.request_type == AttendanceCorrectionRequest.RequestType.EARLY_SHIFT_END:
                start_of_day = timezone.make_aware(datetime.combine(correction.date, time.min))
                end_of_day = timezone.make_aware(datetime.combine(correction.date, time.max))
                valid_from = correction.requested_end or start_of_day
                PolicyException.objects.create(
                    user=target_emp,
                    rule_type=PolicyException.RuleType.MIN_DURATION,
                    reason=f"Admin Adjustment #{correction.pk} by {request.user.username}: {correction.reason}",
                    requested_by=request.user,
                    approved_by=request.user,
                    is_approved=True,
                    approved_at=timezone.now(),
                    valid_from=valid_from,
                    valid_until=end_of_day,
                    is_active=True,
                )
            elif correction.request_type == AttendanceCorrectionRequest.RequestType.MISSING_CHECKOUT:
                if sess and correction.requested_end:
                    sess.ended_at = correction.requested_end
                    sess.status = WorkSession.Status.COMPLETED
                    sess.closure_reason = WorkSession.ClosureReason.ADMIN_OVERRIDE
                    sess.closed_by = request.user
                    sess.admin_closure_note = f"Admin adjustment #{correction.pk}: {correction.reason}"
                    sess.save(update_fields=['ended_at', 'status', 'closure_reason', 'closed_by', 'admin_closure_note'])
                if att and correction.requested_end:
                    att.checked_out = correction.requested_end
                    remark = f"Checkout adjusted by {request.user.get_role_display()} {request.user.username}: {correction.reason}"
                    att.login_remark = f"{att.login_remark} | {remark}".strip(' |')[:500]
                    att.save(update_fields=['checked_out', 'login_remark'])

        audit(request, 'POLICY', f'{request.user.get_role_display()} {request.user.username} created attendance adjustment #{correction.pk} for {target_emp.username} on {target_d} ({correction.status})')
        messages.success(request, f'Attendance adjustment #{correction.pk} for {target_emp.username} on {target_d} saved successfully.')
        return redirect('web:attendance-corrections')

    return page(
        request,
        'attendance_correction_form',
        'attendance',
        form=form,
        is_admin_mode=True,
    )


@require_POST
@workspace(employee=True)
@transaction.atomic
def attendance_action(request):
    User.objects.select_for_update().get(pk=request.user.pk)
    today = timezone.localdate()
    action = request.POST.get('action')
    record = Attendance.objects.filter(employee=request.user, date=today).first()
    if action == 'in' and not record:
        if Attendance.objects.filter(employee=request.user, checked_in__isnull=False, checked_out__isnull=True).exists():
            messages.error(request, 'Check out of your previous attendance session first.')
        elif LeaveRequest.objects.filter(employee=request.user, status='APPROVED', start_date__lte=today, end_date__gte=today).exists():
            messages.error(request, 'You have approved leave today. Ask management to review it before checking in.')
        else:
            mode = request.POST.get('status', 'PRESENT')
            if mode not in {'PRESENT', 'WFH', 'WEEK_OFF'}:
                mode = 'PRESENT'
            login_remark = request.POST.get('login_remark', '').strip()[:500]
            Attendance.objects.create(employee=request.user, date=today, status=mode, checked_in=timezone.now() if mode != 'WEEK_OFF' else None, login_remark=login_remark)
            audit(request, 'ATTENDANCE', f'Marked {mode} for {today}')
    elif action == 'out':
        record = Attendance.objects.filter(employee=request.user, date=today, checked_in__isnull=False, checked_out__isnull=True).first()
        if record:
            record.checked_out = timezone.now()
            record.save(update_fields=['checked_out'])
            audit(request, 'ATTENDANCE', f'Checked out for {record.date}')
        else:
            past_unclosed = Attendance.objects.filter(employee=request.user, checked_in__isnull=False, checked_out__isnull=True).order_by('-date').first()
            if past_unclosed:
                messages.error(request, f'Cannot check out past attendance for {past_unclosed.date} using current time. Please submit an attendance correction request.')
            else:
                messages.error(request, 'No active attendance check-in found for today.')
    return redirect('web:attendance')


@workspace(employee=True)
def holidays(request):
    records = paginate(request, Holiday.objects.order_by('-date'))
    today = timezone.localdate()
    try:
        year, month = int(request.GET.get('year', today.year)), int(request.GET.get('month', today.month))
        if not (1900 <= year <= 2100 and 1 <= month <= 12):
            raise ValueError
    except ValueError:
        year, month = today.year, today.month
    names = dict(Holiday.objects.filter(date__year=year, date__month=month).values_list('date', 'name'))
    weeks = [[{'day': day.day, 'name': names.get(day, ''), 'current': day.month == month, 'today': day == today} for day in week]
             for week in calendar.Calendar().monthdatescalendar(year, month)]
    return table_page(request, 'Holiday calendar', 'holidays', ['Date', 'Holiday'], [{'cells': [r.date, r.name],
        'url': reverse('web:holiday-edit', args=[r.pk]) if request.user.role in MANAGEMENT else '', 'label': 'Edit',
        'post_url': reverse('web:holiday-remove', args=[r.pk]) if request.user.role in MANAGEMENT else '', 'post_label': 'Remove holiday'} for r in records],
        records=records, create_url=reverse('web:holiday-new') if request.user.role in MANAGEMENT else None,
        calendar_weeks=weeks, calendar_month=month, calendar_year=year, calendar_label=f'{calendar.month_name[month]} {year}')


@workspace(management=True)
def holiday_new(request, pk=None):
    obj = get_object_or_404(Holiday, pk=pk) if pk else None
    form = HolidayForm(request.POST or None, instance=obj)
    if request.method == 'POST' and form.is_valid():
        obj = form.save()
        audit(request, 'HOLIDAY', f'Saved holiday {obj.name} on {obj.date}')
        return redirect('web:holidays')
    return form_page(request, 'Edit holiday' if pk else 'Add holiday', form, 'holidays')


@require_POST
@workspace(management=True)
def holiday_remove(request, pk):
    holiday = get_object_or_404(Holiday, pk=pk)
    audit(request, 'HOLIDAY', f'Removed holiday #{pk}: {holiday.name} ({holiday.date})')
    holiday.delete()
    return redirect('web:holidays')


@workspace(employee=True)
def projects(request):
    from apps.accounts.capabilities import (
        assignable_project_employees_qs,
        can_manage_project,
        can_review_due_date_request,
        can_review_project_completion,
        is_it_team_lead,
        is_management_user,
        it_team_members_qs,
        visible_projects_qs,
    )
    from apps.web.project_services import attach_due_date_request_summaries, format_minutes_to_duration

    is_mgmt = is_management_user(request.user)
    is_lead = is_it_team_lead(request.user)
    base_query = (
        Project.objects.select_related('employee', 'created_by', 'assigned_by', 'reviewed_by')
        .annotate(
            total_duration_minutes=Coalesce(Sum('work_reports__duration_minutes'), Value(0))
        )
    )
    query = visible_projects_qs(request.user, base_query).order_by('-created_at')

    scope_filter = (request.GET.get('scope') or 'all').strip().lower()
    if is_lead:
        if scope_filter == 'team':
            query = query.filter(employee__role=User.Role.IT, employee__manager=request.user).exclude(employee=request.user)
        elif scope_filter == 'mine':
            query = query.filter(employee=request.user)
        else:
            scope_filter = 'all'
    else:
        scope_filter = 'all'

    status_filter = request.GET.get('status')
    if status_filter in dict(Project.Status.choices):
        query = query.filter(status=status_filter)

    emp_filter = request.GET.get('employee')
    if emp_filter and (is_mgmt or is_lead):
        query = query.filter(employee_id=emp_filter)

    priority_filter = request.GET.get('priority')
    if priority_filter in dict(Project.Priority.choices):
        query = query.filter(priority=priority_filter)

    extension_filter = request.GET.get('extension', '').strip().upper()
    if extension_filter == 'PENDING':
        query = query.filter(
            due_date_requests__status=ProjectDueDateExtensionRequest.Status.PENDING
        ).distinct()

    q = request.GET.get('q', '').strip()
    if q:
        query = query.filter(Q(title__icontains=q) | Q(description__icontains=q))

    # Calculate overview metrics for workspace
    accessible_projects = visible_projects_qs(request.user, Project.objects.all())
    metrics_agg = accessible_projects.aggregate(
        total=Count('id'),
        pending_review=Count('id', filter=Q(status=Project.Status.PENDING_REVIEW)),
        needs_changes=Count('id', filter=Q(status=Project.Status.NEEDS_CHANGES)),
        in_progress=Count('id', filter=Q(status__in=[Project.Status.STARTED, Project.Status.IN_PROGRESS])),
        completed=Count('id', filter=Q(status=Project.Status.COMPLETED)),
    )
    pending_due_date_requests = ProjectDueDateExtensionRequest.objects.filter(
        project__in=accessible_projects,
        status=ProjectDueDateExtensionRequest.Status.PENDING,
    ).count()

    # Calculate duration exclusively from ProjectWorkReport.duration_minutes
    accessible_pwr = ProjectWorkReport.objects.filter(project__in=accessible_projects)
    total_minutes = accessible_pwr.aggregate(total=Coalesce(Sum('duration_minutes'), Value(0)))['total']

    metrics = {
        'total': metrics_agg['total'] or 0,
        'pending_review': metrics_agg['pending_review'] or 0,
        'needs_changes': metrics_agg['needs_changes'] or 0,
        'in_progress': metrics_agg['in_progress'] or 0,
        'completed': metrics_agg['completed'] or 0,
        'pending_due_date_requests': pending_due_date_requests,
        'total_duration_display': format_minutes_to_duration(total_minutes),
        'total_hours': round(total_minutes / 60.0, 1),
    }

    it_team_members = list(it_team_members_qs(request.user)) if is_lead else []
    if is_mgmt:
        assignable_employees = list(assignable_project_employees_qs(request.user))
    elif is_lead:
        assignable_employees = [request.user] + it_team_members
    else:
        assignable_employees = []

    records_page = paginate(request, query)
    page_projects = list(records_page.object_list)
    attach_due_date_request_summaries(page_projects)
    for proj in page_projects:
        proj_can_manage = can_manage_project(request.user, proj)
        proj.user_can_manage = proj_can_manage
        proj.user_can_review_ext = bool(
            proj.pending_due_date_request_obj
            and proj.can_request_due_date_extension
            and can_review_due_date_request(request.user, proj, proj.pending_due_date_request_obj)
        )
        proj.user_can_adjust_due = bool(proj_can_manage and proj.can_request_due_date_extension)
        proj.user_can_review_completion = bool(
            proj.status == Project.Status.PENDING_REVIEW
            and can_review_project_completion(request.user, proj)
        )
        proj.user_can_reopen = bool(proj.status == Project.Status.COMPLETED and proj_can_manage)
        proj.user_can_request_ext = bool(
            not proj_can_manage
            and proj.can_request_due_date_extension
            and (proj.employee_id == request.user.pk or proj.created_by_id == request.user.pk)
        )

    return page(
        request, 'projects', 'projects',
        records=records_page,
        metrics=metrics,
        status_filter=status_filter,
        emp_filter=emp_filter,
        priority_filter=priority_filter,
        extension_filter=extension_filter,
        scope_filter=scope_filter,
        q=q,
        assignable_employees=assignable_employees,
        it_team_members=it_team_members,
        status_choices=Project.Status.choices,
        priority_choices=Project.Priority.choices,
        today_iso=timezone.localdate().isoformat(),
    )


@workspace(employee=True)
def project_new(request):
    from apps.accounts.capabilities import can_assign_projects, is_it_team_lead, it_team_members_qs
    from apps.notifications.services import notify_employee_about_project_assigned

    if not can_assign_projects(request.user):
        raise PermissionDenied

    is_lead = is_it_team_lead(request.user)
    team_members = list(it_team_members_qs(request.user)) if is_lead else []
    form = ProjectForm(request.POST or None, actor=request.user)

    if request.method == 'POST' and form.is_valid():
        project = form.save(commit=False)
        project.assigned_by = request.user
        project.created_by = request.user
        project.save()
        actor_label = 'IT Team Lead' if is_lead else 'Management'
        audit(
            request,
            'PROJECT',
            f'{actor_label} {request.user.username} assigned project #{project.pk} ("{project.title}") to employee #{project.employee_id}',
        )
        notify_employee_about_project_assigned(project, assigned_by=request.user)
        messages.success(request, f'Project "{project.title}" assigned to {employee_name(project.employee)}.')
        return redirect('web:projects')

    info_banner = (
        'No IT team members are assigned to you yet. Ask an Administrator to assign IT employees under you in Manage Employee.'
        if is_lead and not team_members
        else ''
    )
    subtitle = (
        f'Assign a new IT project to one of your {len(team_members)} assigned IT team member(s).'
        if is_lead and team_members
        else (
            'Manage project assignments for your IT team.'
            if is_lead
            else 'Assign a new project, priority, and target due date to an employee.'
        )
    )
    return form_page(
        request,
        'Assign a project',
        form,
        'projects',
        subtitle=subtitle,
        back_url=reverse('web:projects'),
        back_label='Back to Projects',
        submit_label='Assign Project →',
        info_banner=info_banner,
    )


@workspace(employee=True)
def project_detail(request, pk):
    from apps.accounts.capabilities import (
        can_manage_project,
        can_review_due_date_request as can_review_ext_fn,
        can_review_project_completion,
        is_it_team_lead,
        is_management_user,
        visible_projects_qs,
    )
    from apps.web.project_services import format_minutes_to_duration

    base_query = Project.objects.select_related('employee', 'assigned_by', 'created_by', 'reviewed_by')
    project = get_object_or_404(visible_projects_qs(request.user, base_query), pk=pk)

    work_sessions = project.work_reports.select_related('employee').order_by('-work_date', '-created_at')
    total_duration_minutes = work_sessions.aggregate(total=Coalesce(Sum('duration_minutes'), Value(0)))['total']
    total_duration_formatted = format_minutes_to_duration(total_duration_minutes)

    # Database-level word-boundary regex filtering before applying the 50-event limit
    from django.db import connection
    if connection.vendor == 'postgresql':
        regex_pattern = rf'\yproject #{project.pk}\y'
    else:
        regex_pattern = rf'\bproject #{project.pk}\b'

    audit_events = list(
        AuditEvent.objects.filter(
            category='PROJECT',
            description__iregex=regex_pattern,
        )
        .select_related('actor')
        .order_by('-created_at')[:50]
    )

    is_management = is_management_user(request.user)
    is_lead = is_it_team_lead(request.user)
    can_manage_this = can_manage_project(request.user, project)
    is_self = project.employee_id == request.user.id
    can_review = project.status == Project.Status.PENDING_REVIEW and can_review_project_completion(request.user, project)
    can_reopen = can_manage_this and project.status == Project.Status.COMPLETED
    self_review_blocked = (is_management or is_lead) and project.status == Project.Status.PENDING_REVIEW and is_self and request.user.role != 'SUPER_ADMIN'

    due_date_requests = list(
        project.due_date_requests.select_related('requested_by', 'reviewed_by')
        .order_by('-created_at', '-id')[:25]
    )
    pending_due_date_request = next(
        (r for r in due_date_requests if r.status == ProjectDueDateExtensionRequest.Status.PENDING),
        None,
    )
    can_request_due_date_extension = (
        project.can_request_due_date_extension
        and pending_due_date_request is None
        and (project.employee_id == request.user.id or project.created_by_id == request.user.id)
    )
    can_cancel_due_date_request = (
        pending_due_date_request is not None
        and (pending_due_date_request.requested_by_id == request.user.id or can_manage_this)
    )
    can_review_due_date_request = (
        project.can_request_due_date_extension
        and pending_due_date_request is not None
        and can_review_ext_fn(request.user, project, pending_due_date_request)
    )
    due_date_self_review_blocked = (
        (is_management or is_lead)
        and pending_due_date_request is not None
        and pending_due_date_request.requested_by_id == request.user.id
        and request.user.role != 'SUPER_ADMIN'
    )
    can_adjust_due_date = can_manage_this and project.can_request_due_date_extension

    today = timezone.localdate()
    min_extension_date = (
        max(today, project.due_date + timedelta(days=1)).isoformat()
        if project.due_date
        else today.isoformat()
    )

    # Compute remaining characters for comments and reopen reasons based on AuditEvent.description (max 500)
    audit_desc_max = AuditEvent._meta.get_field('description').max_length or 500
    actor_label = 'IT Team Lead' if is_lead else 'Management'
    review_prefix_len = len(f'{actor_label} {request.user.username} reviewed project #{project.pk} (NEEDS_CHANGES): "')
    max_comment_length = max(0, audit_desc_max - review_prefix_len - 1)
    reopen_prefix_len = len(f"Project #{project.pk} reopened by {request.user.username}: ")
    max_reason_length = max(0, audit_desc_max - reopen_prefix_len)

    return page(
        request, 'project_detail', 'projects',
        project=project,
        work_sessions=work_sessions,
        total_duration_minutes=total_duration_minutes,
        total_duration_formatted=total_duration_formatted,
        audit_events=audit_events,
        can_manage_this_project=can_manage_this,
        can_review=can_review,
        can_reopen=can_reopen,
        self_review_blocked=self_review_blocked,
        max_comment_length=max_comment_length,
        max_reason_length=max_reason_length,
        due_date_requests=due_date_requests,
        pending_due_date_request=pending_due_date_request,
        can_request_due_date_extension=can_request_due_date_extension,
        can_cancel_due_date_request=can_cancel_due_date_request,
        can_review_due_date_request=can_review_due_date_request,
        due_date_self_review_blocked=due_date_self_review_blocked,
        can_adjust_due_date=can_adjust_due_date,
        min_extension_date=min_extension_date,
        today_iso=today.isoformat(),
    )


@require_POST
@workspace(employee=True)
def project_review(request, pk):
    from apps.accounts.capabilities import can_manage_project, is_it_team_lead, is_management_user

    if not (is_management_user(request.user) or is_it_team_lead(request.user)):
        raise PermissionDenied

    action = request.POST.get('action', '').strip().upper()
    comments = request.POST.get('comments', '').strip()

    if action not in {'APPROVE', 'NEEDS_CHANGES', 'REJECT'}:
        messages.error(request, f"Invalid review action '{action}'. Action must be APPROVE, NEEDS_CHANGES, or REJECT.")
        return redirect('web:project-detail', pk=pk)

    if action == 'NEEDS_CHANGES' and not comments:
        messages.error(request, "Feedback comments are required when requesting changes.")
        return redirect('web:project-detail', pk=pk)

    actor_label = 'IT Team Lead' if is_it_team_lead(request.user) else 'Management'
    audit_prefix = f'{actor_label} {request.user.username} reviewed project #{pk} ({action}): "'
    audit_suffix = '"'
    max_audit_desc_len = AuditEvent._meta.get_field('description').max_length or 500
    max_comment_length = max_audit_desc_len - len(audit_prefix) - len(audit_suffix)

    if comments and len(comments) > max_comment_length:
        messages.error(request, f"Review comments cannot exceed {max_comment_length} characters (currently {len(comments)}).")
        return redirect('web:project-detail', pk=pk)

    with transaction.atomic():
        project = get_object_or_404(Project.objects.select_for_update().select_related('employee'), pk=pk)
        if not can_manage_project(request.user, project) and project.employee_id != request.user.pk:
            raise PermissionDenied
        try:
            project.review_completion(request.user, action, comments)
            if comments:
                desc = f'{audit_prefix}{comments}{audit_suffix}'
            else:
                desc = f"{actor_label} {request.user.username} reviewed project #{pk} ({action})"
            audit(request, 'PROJECT', desc)
            action_display = 'Approved' if action == 'APPROVE' else ('Changes Requested' if action == 'NEEDS_CHANGES' else 'Rejected')
            messages.success(request, f"Project review submitted: {action_display} (Status: {project.get_status_display()}).")
        except (ValueError, PermissionError) as e:
            messages.error(request, str(e))

    return redirect('web:project-detail', pk=pk)


@require_POST
@workspace(employee=True)
def project_reopen(request, pk):
    from apps.accounts.capabilities import can_manage_project, is_it_team_lead, is_management_user

    if not (is_management_user(request.user) or is_it_team_lead(request.user)):
        raise PermissionDenied

    reason = request.POST.get('reopen_reason', '').strip()
    if not reason:
        messages.error(request, "A non-empty reopening reason is required to reopen a completed project.")
        return redirect('web:project-detail', pk=pk)

    audit_prefix = f"Project #{pk} reopened by {request.user.username}: "
    max_audit_desc_len = AuditEvent._meta.get_field('description').max_length or 500
    max_reason_length = max_audit_desc_len - len(audit_prefix)

    if len(reason) > max_reason_length:
        messages.error(request, f"Reopening reason cannot exceed {max_reason_length} characters (currently {len(reason)}).")
        return redirect('web:project-detail', pk=pk)

    with transaction.atomic():
        project = get_object_or_404(Project.objects.select_for_update().select_related('employee'), pk=pk)
        if not can_manage_project(request.user, project):
            raise PermissionDenied
        try:
            project.reopen(request.user, reason=reason)
            desc = f"{audit_prefix}{reason}"
            audit(request, 'PROJECT', desc)
            messages.success(request, f"Project reopened successfully and status returned to {project.get_status_display()}.")
        except (ValueError, PermissionError) as e:
            messages.error(request, str(e))

    return redirect('web:project-detail', pk=pk)


@require_POST
@workspace(employee=True)
def project_update(request, pk):
    from apps.accounts.capabilities import can_manage_project, visible_projects_qs

    status = request.POST.get('status')
    if not status or status not in dict(Project.Status.choices):
        messages.error(request, "Invalid project status selected.")
        return redirect('web:projects')

    with transaction.atomic():
        project = get_object_or_404(
            visible_projects_qs(request.user, Project.objects.select_for_update().select_related('employee')),
            pk=pk,
        )
        is_project_manager = can_manage_project(request.user, project)

        # Guard: Non-management cannot modify terminal projects
        if project.status in {Project.Status.COMPLETED, Project.Status.CANCELLED} and not is_project_manager:
            messages.error(request, f"Cannot modify a project in {project.get_status_display()} status.")
            return redirect('web:projects')

        # Guard: Completed projects must use dedicated reopen view
        if project.status == Project.Status.COMPLETED:
            messages.error(request, "Completed projects must be reopened through the dedicated Reopen Project workflow with a stated reason.")
            return redirect('web:project-detail', pk=pk)

        # Guard: Setting COMPLETED must use dedicated review view
        if status == Project.Status.COMPLETED:
            if not is_project_manager:
                try:
                    project.request_completion(request.user)
                    audit(request, 'PROJECT', f'Project #{pk} completion requested by {request.user.username}')
                    messages.info(request, "Project completion has been requested and is pending manager review.")
                except (ValueError, PermissionError) as e:
                    messages.error(request, str(e))
                return redirect('web:projects')
            else:
                messages.error(request, "Approving project completion must be performed through the Project Review workflow with review comments.")
                return redirect('web:project-detail', pk=pk)

        # Guard: Setting NEEDS_CHANGES must use dedicated review view
        if status == Project.Status.NEEDS_CHANGES:
            messages.error(request, "Requesting changes must be performed through the Project Review workflow with required feedback comments.")
            return redirect('web:project-detail', pk=pk)

        # Employee completion request
        if status == Project.Status.PENDING_REVIEW and not is_project_manager:
            if project.status == Project.Status.PENDING_REVIEW:
                messages.info(request, "Project completion has already been requested and is pending review.")
            else:
                try:
                    project.request_completion(request.user)
                    audit(request, 'PROJECT', f'Project #{pk} completion requested by {request.user.username}')
                    messages.info(request, "Project completion has been requested and is pending manager review.")
                except (ValueError, PermissionError) as e:
                    messages.error(request, str(e))
            return redirect('web:projects')

        # Guard: Cannot modify project while pending review
        if project.status == Project.Status.PENDING_REVIEW and status != Project.Status.PENDING_REVIEW:
            if not is_project_manager:
                messages.error(request, "Project is pending review and cannot be modified until reviewed by management.")
                return redirect('web:projects')
            else:
                messages.error(request, "Project is pending review. Please use the Project Review action to approve, request changes, or reject.")
                return redirect('web:project-detail', pk=pk)

        # Guard: Non-management cannot assign management-only statuses
        if status in {Project.Status.ON_HOLD, Project.Status.CANCELLED} and not is_project_manager:
            messages.error(request, f"Setting status to {status} requires management authorization.")
            return redirect('web:projects')

        old_status = project.status
        project.status = status
        project.save(update_fields=['status', 'updated_at'])
        audit(request, 'PROJECT', f'Project #{pk} status changed from {old_status} to {status} by {request.user.username}')
        messages.success(request, f"Project status updated to {project.get_status_display()}.")

    return redirect('web:projects')


@require_POST
@workspace(employee=True)
def project_due_date_request(request, pk):
    from apps.accounts.capabilities import visible_projects_qs
    from apps.web.project_services import request_project_due_date_extension

    get_object_or_404(visible_projects_qs(request.user, Project.objects.all()), pk=pk)
    requested_due_date = request.POST.get('requested_due_date', '').strip()
    reason = request.POST.get('reason', '').strip()

    try:
        ext_req = request_project_due_date_extension(
            project_id=pk,
            user=request.user,
            requested_due_date=requested_due_date,
            reason=reason,
        )
        messages.success(
            request,
            f"Due-date extension to {ext_req.requested_due_date.strftime('%d %b %Y')} requested for review.",
        )
    except (ValueError, PermissionError) as e:
        messages.error(request, str(e))

    if request.POST.get('next') == 'projects':
        return redirect('web:projects')
    return redirect('web:project-detail', pk=pk)


@require_POST
@workspace(employee=True)
def project_due_date_cancel(request, pk, req_id):
    from apps.accounts.capabilities import visible_projects_qs
    from apps.web.project_services import cancel_project_due_date_extension

    get_object_or_404(visible_projects_qs(request.user, Project.objects.all()), pk=pk)
    get_object_or_404(ProjectDueDateExtensionRequest, pk=req_id, project_id=pk)

    try:
        cancel_project_due_date_extension(project_id=pk, request_id=req_id, user=request.user)
        messages.info(request, "Due-date extension request cancelled.")
    except (ValueError, PermissionError) as e:
        messages.error(request, str(e))

    if request.POST.get('next') == 'projects':
        return redirect('web:projects')
    return redirect('web:project-detail', pk=pk)


@require_POST
@workspace(employee=True)
def project_due_date_review(request, pk, req_id):
    from apps.accounts.capabilities import can_manage_project, is_it_team_lead, is_management_user
    from apps.web.project_services import review_project_due_date_extension

    if not (is_management_user(request.user) or is_it_team_lead(request.user)):
        raise PermissionDenied

    project = get_object_or_404(Project.objects.select_related('employee'), pk=pk)
    ext_req_obj = get_object_or_404(ProjectDueDateExtensionRequest, pk=req_id, project_id=pk)
    if not can_manage_project(request.user, project) and ext_req_obj.requested_by_id != request.user.pk:
        raise PermissionDenied

    action = request.POST.get('action', '').strip().upper()
    approved_due_date = request.POST.get('approved_due_date', '').strip() or None
    review_note = request.POST.get('review_note', '').strip()

    try:
        project, ext_req = review_project_due_date_extension(
            project_id=pk,
            request_id=req_id,
            reviewer=request.user,
            action=action,
            approved_due_date=approved_due_date if action == 'APPROVE' else None,
            review_note=review_note,
        )
        if ext_req.status == ProjectDueDateExtensionRequest.Status.APPROVED:
            if ext_req.was_adjusted:
                messages.success(
                    request,
                    f"Extension approved with adjusted due date: {project.due_date.strftime('%d %b %Y')}.",
                )
            else:
                messages.success(
                    request,
                    f"Due-date extension approved. New due date: {project.due_date.strftime('%d %b %Y')}.",
                )
        else:
            messages.info(request, "Due-date extension request rejected.")
    except (ValueError, PermissionError) as e:
        messages.error(request, str(e))

    if request.POST.get('next') == 'projects':
        return redirect('web:projects')
    return redirect('web:project-detail', pk=pk)


@require_POST
@workspace(employee=True)
def project_adjust_due_date(request, pk):
    from apps.accounts.capabilities import can_manage_project, is_it_team_lead, is_management_user
    from apps.web.project_services import adjust_project_due_date

    if not (is_management_user(request.user) or is_it_team_lead(request.user)):
        raise PermissionDenied

    project = get_object_or_404(Project.objects.select_related('employee'), pk=pk)
    if not can_manage_project(request.user, project):
        raise PermissionDenied

    new_due_date = request.POST.get('due_date', '').strip()
    reason = request.POST.get('reason', '').strip()

    try:
        project, resolved_req = adjust_project_due_date(
            project_id=pk,
            manager=request.user,
            new_due_date=new_due_date,
            reason=reason,
        )
        suffix = " (pending extension request resolved)" if resolved_req else ""
        messages.success(
            request,
            f"Project due date updated to {project.due_date.strftime('%d %b %Y')}{suffix}.",
        )
    except (ValueError, PermissionError) as e:
        messages.error(request, str(e))

    if request.POST.get('next') == 'projects':
        return redirect('web:projects')
    return redirect('web:project-detail', pk=pk)


def project_work_report_photo(request, pk):
    from apps.accounts.capabilities import can_manage_project
    user = request.user if (hasattr(request, 'user') and request.user.is_authenticated) else None
    ticket = request.GET.get('ticket')
    if ticket:
        try:
            from apps.accounts.api.photo_tickets import resolve_photo_ticket_user
            user = resolve_photo_ticket_user(ticket, expected_photo_type='project_work_report', expected_photo_id=pk)
        except Exception:
            raise PermissionDenied
    elif not user:
        raise PermissionDenied

    pwr = get_object_or_404(ProjectWorkReport.objects.select_related('project', 'project__employee'), pk=pk)
    if not can_manage_project(user, pwr.project) and pwr.employee_id != user.id and pwr.project.employee_id != user.id:
        raise PermissionDenied
    if not pwr.photo:
        raise Http404
    response = HttpResponse(bytes(pwr.photo), content_type='image/jpeg')
    response['Cache-Control'] = 'no-store, private'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@workspace(employee=True)
def reports(request):
    query, filters = filtered(request, scoped(WorkReport.objects.select_related('employee').defer('photo'), request.user))
    if request.GET.get('export') == 'csv':
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="work-reports.csv"'
        writer = csv.writer(response)
        writer.writerow(['Date', 'Employee', 'Work link', 'Notes'] + [label for _, label in FEEDBACK])
        def safe(value):
            s = str(value)
            return "'" + s if s.lstrip().startswith(('=', '+', '-', '@')) else s
        for report in query.order_by('-date').iterator():
            writer.writerow([report.date, safe(employee_name(report.employee)), safe('\n'.join(report.all_work_links)), safe(report.notes)] + [report.feedback.get(k, 0) for k, _ in FEEDBACK])
        return response
    records = paginate(request, query.order_by('-date', '-updated_at'))
    missing = User.objects.filter(is_active=True).exclude(work_reports__date=timezone.localdate()) if request.user.role in MANAGEMENT else []
    rows = [{'cells': [r.date, r.employee, r.feedback_total, format_html_join('<br>', '<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>', ((url, url) for url in r.all_work_links)), render_to_string('web/project_report_cards.html', {'report': r}) if r.project_reports else r.notes], 'url': reverse('web:report-edit', args=[r.pk]), 'label': 'View / edit'} for r in records]
    return table_page(request, 'Work reports', 'reports', ['Date', 'Employee', 'Manual feedback count', 'Work links', 'Notes'], rows, records=records, filters=filters,
        create_url=reverse('web:report-new'), export=True, missing=missing,
        subtitle='One report per employee per day. Manual feedback is kept separate from recorded calls.')


@workspace(employee=True)
def report_edit(request, pk=None):
    report = get_object_or_404(scoped(WorkReport.objects.all(), request.user), pk=pk) if pk else None
    is_management = request.user.role in MANAGEMENT
    # Who the report is/will be for, so ReportForm can decide whether the caller-only
    # feedback counters make sense. Unknown only when management is creating a brand-new
    # report and hasn't picked an employee yet (or just submitted one via POST).
    known_employee = report.employee if report else (None if is_management else request.user)
    if is_management and request.method == 'POST' and request.POST.get('employee'):
        known_employee = User.objects.filter(pk=request.POST['employee']).first() or known_employee
    form = ReportForm(request.POST or None, instance=report, management=is_management, employee=known_employee)
    if report and request.method != 'POST' and 'employee' in form.fields:
        form.fields['employee'].initial = report.employee_id
    if request.method == 'POST' and form.is_valid():
        employee = form.cleaned_data.get('employee', request.user)
        with transaction.atomic():
            User.objects.select_for_update().get(pk=employee.pk)
            existing = WorkReport.objects.filter(employee=employee, date=form.cleaned_data['date']).exclude(pk=report.pk if report else None).exists()
            if existing:
                form.add_error(None, 'A report already exists for this employee and date. Edit the existing report.')
            else:
                obj = form.save(commit=False)
                obj.employee = employee
                obj.submitted_by = request.user
                obj.feedback = {k: form.cleaned_data['feedback_' + k] for k, _ in FEEDBACK if 'feedback_' + k in form.cleaned_data}
                obj.save()
                audit(request, 'REPORT', f'Saved work report #{obj.pk} for employee #{employee.pk}')
                return redirect('web:reports')
    return form_page(request, 'Daily work & feedback report', form, 'reports', report=report,
        subtitle='Enter manually reported counts. These do not create call records.' if (known_employee is None or known_employee.role == 'CALLER')
        else 'Enter your notes, work links, and photo for the day.')


@workspace(employee=True)
def report_photo(request, pk):
    report = get_object_or_404(scoped(WorkReport.objects.all(), request.user), pk=pk)
    if not report.photo:
        raise Http404
    response = HttpResponse(bytes(report.photo), content_type='image/jpeg')
    response['Cache-Control'] = 'no-store, private'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@workspace(employee=True)
def feedback(request):
    today = timezone.localdate()
    initial = request.GET.copy()
    if not initial.get('start_date'):
        initial['start_date'] = today.replace(day=1).isoformat()
    if not initial.get('end_date'):
        initial['end_date'] = today.isoformat()
    filters = PeriodForm(initial)
    if request.user.role not in MANAGEMENT:
        filters.fields.pop('employee')
    mode = 'manual' if request.GET.get('source') == 'manual' else 'calls'
    totals = {k: 0 for k, _ in FEEDBACK}
    rows = []
    if filters.is_valid():
        start, end = filters.cleaned_data['start_date'], filters.cleaned_data['end_date']
        people = User.objects.all() if request.user.role in MANAGEMENT else User.objects.filter(pk=request.user.pk)
        if filters.cleaned_data.get('employee'):
            people = people.filter(pk=filters.cleaned_data['employee'].pk)
        people = list(people.order_by('first_name', 'username'))
        by_user = {p.pk: {k: 0 for k, _ in FEEDBACK} for p in people}
        if mode == 'calls':
            counts = Call.objects.filter(caller_id__in=by_user, started_at__date__range=(start, end)).values('caller_id', 'outcome').annotate(count=Count('id'))
            for item in counts:
                key = item['outcome'] or 'UNSPECIFIED'
                by_user[item['caller_id']][key] = item['count']
        else:
            for report in WorkReport.objects.filter(employee_id__in=by_user, date__range=(start, end)):
                for key, value in report.feedback.items():
                    if key in totals and isinstance(value, int):
                        by_user[report.employee_id][key] += value
        for employee in people:
            counts = by_user[employee.pk]
            for key, value in counts.items():
                totals[key] = totals.get(key, 0) + value
            rows.append({'employee': employee, 'name': employee_name(employee), 'counts': [counts.get(k, 0) for k, _ in FEEDBACK], 'total': sum(counts.values()), 'unspecified': counts.get('UNSPECIFIED', 0)})
    total = sum(totals.values())
    stats = [{'label': label, 'count': totals[key], 'percent': round(totals[key] / total * 100, 1) if total else 0} for key, label in FEEDBACK]
    if totals.get('UNSPECIFIED'):
        stats.append({'label': 'No outcome recorded', 'count': totals['UNSPECIFIED'], 'percent': round(totals['UNSPECIFIED']/total*100, 1)})
    return page(request, 'feedback', 'feedback', filters=filters, source=mode, total=total, stats=stats, feedback_rows=rows,
        feedback_labels=[label for _, label in FEEDBACK], interested=totals['INTERESTED'], other=total-totals['INTERESTED'])


@roles(FINANCE)
def expenses(request):
    query, filters = filtered(request, Expense.objects.select_related('employee'), managers=FINANCE)
    total = query.filter(voided=False).aggregate(n=Sum('amount'))['n'] or 0
    records = paginate(request, query.order_by('-date', '-pk'))
    rows = [{'cells': [r.date, r.category, r.amount, r.description, r.employee, 'Voided' if r.voided else 'Recorded'],
        'post_url': reverse('web:expense-void', args=[r.pk]) if not r.voided else '', 'label': 'Void entry'} for r in records]
    return table_page(request, 'Expenses', 'expenses', ['Date', 'Category', 'Amount', 'Description', 'Recorded by', 'Status'], rows,
        records=records, filters=filters, create_url=reverse('web:expense-new'), subtitle=f'Non-voided expenses in this view: {total}. Entries record expenditure; no money is transferred.')


@roles(FINANCE)
def expense_new(request):
    form = ExpenseForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        expense = form.save(commit=False)
        expense.employee = request.user
        expense.save()
        audit(request, 'EXPENSE', f'Recorded expense #{expense.pk}')
        return redirect('web:expenses')
    return form_page(request, 'Record an expense', form, 'expenses')


@require_POST
@roles(FINANCE)
def expense_void(request, pk):
    expense = get_object_or_404(Expense, pk=pk)
    expense.voided = True
    expense.save(update_fields=['voided'])
    audit(request, 'EXPENSE', f'Voided expense #{pk}')
    return redirect('web:expenses')


@workspace(employee=True)
def payroll(request):
    query, filters = filtered(request, scoped(Payroll.objects.select_related('employee'), request.user, managers=FINANCE), 'payment_date', managers=FINANCE)
    return page(request, 'payroll', 'payroll', records=paginate(request, query.prefetch_related('queries').order_by('-payment_date')), filters=filters)


@roles(FINANCE)
def payroll_new(request, pk=None):
    from .attendance_services import build_payroll_attendance_report, parse_month_bounds

    existing = get_object_or_404(Payroll, pk=pk) if pk else None
    initial = {}
    subtitle = 'Record an already completed payment. This form does not transfer money.'

    if existing is None and request.method == 'GET':
        emp_param = request.GET.get('employee', '').strip()
        month_param = request.GET.get('month', '').strip()
        if emp_param.isdigit():
            emp_obj = User.objects.filter(pk=int(emp_param)).first()
            if emp_obj:
                initial['employee'] = emp_obj.pk
        if month_param:
            try:
                if len(month_param) == 7:
                    m_start, _, _, _, _ = parse_month_bounds(month_param)
                else:
                    m_start = datetime.strptime(month_param, '%Y-%m-%d').date().replace(day=1)
                initial['month'] = m_start.isoformat()
            except ValueError:
                pass
        initial['payment_date'] = timezone.localdate().isoformat()
        reason_param = request.GET.get('deduction_reason', '').strip()
        if reason_param:
            initial['deduction_reason'] = reason_param[:250]

    # Attach attendance summary snapshot to subtitle when employee & month are known
    snap_emp_id = existing.employee_id if existing else initial.get('employee')
    snap_month_str = (
        existing.month.strftime('%Y-%m')
        if existing
        else (str(initial.get('month', ''))[:7] if initial.get('month') else '')
    )
    if snap_emp_id and len(snap_month_str) == 7:
        m_start, m_end, _, m_label, m_cal_days = parse_month_bounds(snap_month_str)
        snap_report = build_payroll_attendance_report(
            user=request.user,
            start_date=m_start,
            end_date=m_end,
            employee_id=int(snap_emp_id),
        )
        if snap_report.rows:
            r = snap_report.rows[0]
            subtitle = (
                f"{m_label} Attendance Summary for {r.employee_name}: "
                f"Payable {r.payable_days_display} / {m_cal_days} days "
                f"(Full: {r.present_full_days}, Half: {r.half_days}, Paid Off: {r.paid_off_days}, "
                f"Absent: {r.absent_days}, Missing Out: {r.missing_checkout_days}, Net Hours: {r.total_net_hours}h). "
                "Record an already completed payment; this form does not transfer money."
            )

    form = PayrollForm(request.POST or None, instance=existing, initial=initial if existing is None else None)
    if request.method == 'POST' and form.is_valid():
        payment = form.save(commit=False)
        payment.month = payment.month.replace(day=1)
        payment.recorded_by = request.user
        payment.save()
        audit(request, 'PAYROLL', f'Recorded payroll #{payment.pk} for employee #{payment.employee_id}')
        return redirect('web:payroll')
    return form_page(request, 'Edit salary payment' if existing else 'Record salary payment', form, 'payroll', subtitle=subtitle)


@require_POST
@workspace(employee=True)
def payroll_query(request, pk):
    payment = get_object_or_404(Payroll, pk=pk, employee=request.user)
    text = request.POST.get('query_text', '').strip()
    if text:
        query = PayrollQuery.objects.create(payment=payment, query_text=text[:4000])
        audit(request, 'PAYROLL_QUERY', f'Raised query #{query.pk} for payment #{pk}')
    return redirect('web:payroll')


@require_POST
@roles(FINANCE)
def payroll_resolve(request, pk):
    query = get_object_or_404(PayrollQuery, pk=pk)
    resolution = request.POST.get('resolution', '').strip()
    if resolution and not query.resolved_at:
        query.resolution = resolution[:4000]
        query.resolved_by = request.user
        query.resolved_at = timezone.now()
        query.save()
        audit(request, 'PAYROLL_QUERY', f'Resolved payroll query #{pk}')
    return redirect('web:payroll')


@roles(ADMINS)
def activity_log(request):
    query = AuditEvent.objects.select_related('actor').order_by('-created_at')
    filters = PeriodForm(request.GET)
    if filters.is_valid():
        if filters.cleaned_data.get('start_date'):
            query = query.filter(created_at__date__gte=filters.cleaned_data['start_date'])
        if filters.cleaned_data.get('end_date'):
            query = query.filter(created_at__date__lte=filters.cleaned_data['end_date'])
        if filters.cleaned_data.get('employee'):
            query = query.filter(actor=filters.cleaned_data['employee'])
    else:
        query = query.none()
    category = request.GET.get('category', '')
    if category:
        query = query.filter(category=category)
    records = paginate(request, query)
    return table_page(request, 'Activity log', 'audit', ['When', 'Actor', 'Category', 'Action'],
        [{'cells': [r.created_at, r.actor if r.actor else 'Removed account', r.category, r.description]} for r in records], records=records, filters=filters,
        subtitle='Recorded employee and management actions. Existing mobile API calls remain in Call activity.')


@workspace()
def lead_collaboration(request, pk):
    lead = get_object_or_404(visible_leads(request.user), pk=pk)
    qualification = LeadQualification.objects.filter(lead=lead).first() or LeadQualification(lead=lead)
    form = QualificationForm(request.POST if request.POST.get('action') == 'qualification' else None, instance=qualification)
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'qualification' and form.is_valid():
            form.save()
            audit(request, 'LEAD', f'Updated qualification for lead #{pk}')
            return redirect('web:lead-collaboration', pk=pk)
        if action == 'note' and request.POST.get('note', '').strip():
            LeadCollaboration.objects.create(lead=lead, author=request.user, note=request.POST['note'].strip()[:5000], consult_admin=request.POST.get('consult') == 'on')
            audit(request, 'LEAD', f'Added note/consultation for lead #{pk}')
            return redirect('web:lead-collaboration', pk=pk)
    return page(request, 'collaboration', 'leads', lead=lead, form=form, notes=lead.collaboration_notes.select_related('author').order_by('-created_at'))


@workspace(management=True)
def consultations(request):
    base_query = LeadCollaboration.objects.filter(consult_admin=True).select_related('lead', 'author')
    query = base_query.order_by('resolved', '-created_at')
    search = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', 'all').strip()
    active_filters_count = 0

    if search:
        active_filters_count += 1
        query = query.filter(
            Q(lead__name__icontains=search)
            | Q(lead__phone__icontains=search)
            | Q(author__first_name__icontains=search)
            | Q(author__username__icontains=search)
            | Q(note__icontains=search)
        )
    if status_filter == 'open':
        active_filters_count += 1
        query = query.filter(resolved=False)
    elif status_filter == 'resolved':
        active_filters_count += 1
        query = query.filter(resolved=True)

    total_count = base_query.count()
    open_count = base_query.filter(resolved=False).count()
    resolved_count = base_query.filter(resolved=True).count()
    unique_leads = base_query.values('lead_id').distinct().count()

    metrics = [
        {'label': 'Total Consultations', 'value': total_count, 'pill': 'Total', 'desc': 'All manager consultation flags'},
        {'label': 'Open Requests', 'value': open_count, 'pill': 'Pending', 'desc': 'Requiring admin review'},
        {'label': 'Resolved', 'value': resolved_count, 'pill': 'Closed', 'desc': 'Addressed by management'},
        {'label': 'Leads Involved', 'value': unique_leads, 'pill': 'Candidates', 'desc': 'Distinct student leads'},
    ]

    records = paginate(request, query)
    return page(
        request,
        'consultations',
        'consultations',
        records=records,
        search=search,
        status_filter=status_filter,
        active_filters_count=active_filters_count,
        metrics=metrics,
    )


@require_POST
@workspace(management=True)
def consult_resolve(request, pk):
    note = get_object_or_404(LeadCollaboration, pk=pk, consult_admin=True)
    note.resolved = True
    note.save(update_fields=['resolved'])
    audit(request, 'LEAD', f'Resolved consultation #{pk}')
    return redirect('web:consultations')


@roles(FINANCE)
def customers(request):
    records = paginate(request, Customer.objects.order_by('name'))
    return table_page(request, 'Customers', 'customers', ['Name', 'Phone', 'Email', 'Notes'],
        [{'cells': [r.name, r.phone, r.email, r.notes]} for r in records], records=records, create_url=reverse('web:customer-new'))


@roles(FINANCE)
def customer_new(request):
    form = CustomerForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        obj = form.save()
        audit(request, 'CUSTOMER', f'Created customer #{obj.pk}')
        return redirect('web:customers')
    return form_page(request, 'Add customer', form, 'customers')


@roles(FINANCE)
def invoices(request):
    query = Invoice.objects.select_related('customer').prefetch_related('items', 'payments').order_by('-date', '-pk')
    records = paginate(request, query)
    rows = [{'cells': [f'INV-{r.pk:05d}', r.date, r.customer.name, r.total, sum((p.amount for p in r.payments.all()), Decimal('0'))],
             'url': reverse('web:invoice-detail', args=[r.pk]), 'label': 'View invoice'} for r in records]
    return table_page(request, 'Invoices & revenue', 'invoices', ['Invoice', 'Date', 'Customer', 'Total', 'Received'], rows, records=records, create_url=reverse('web:invoice-new'))


@roles(FINANCE)
def invoice_new(request):
    form = InvoiceForm(request.POST or None)
    items = InvoiceItemFormSet(request.POST or None)
    if request.method == 'POST' and form.is_valid() and items.is_valid():
        with transaction.atomic():
            invoice = form.save(commit=False)
            invoice.created_by = request.user
            invoice.save()
            items.instance = invoice
            items.save()
            audit(request, 'INVOICE', f'Created invoice #{invoice.pk}')
        return redirect('web:invoice-detail', pk=invoice.pk)
    return form_page(request, 'Create invoice', form, 'invoices', formset=items, subtitle='Enter line items and the applicable tax rate. No tax rate is assumed.')


@roles(FINANCE)
def invoice_detail(request, pk):
    invoice = get_object_or_404(Invoice.objects.select_related('customer').prefetch_related('items', 'payments'), pk=pk)
    form = PaymentForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            locked = Invoice.objects.select_for_update().get(pk=pk)
            paid = locked.payments.aggregate(n=Sum('amount'))['n'] or Decimal('0')
            if form.cleaned_data['amount'] > locked.total - paid:
                form.add_error('amount', 'Payment exceeds the outstanding invoice balance.')
            else:
                payment = form.save(commit=False)
                payment.invoice = locked
                payment.recorded_by = request.user
                payment.save()
                audit(request, 'PAYMENT', f'Recorded payment #{payment.pk} for invoice #{pk}')
                return redirect('web:invoice-detail', pk=pk)
    paid = sum((p.amount for p in invoice.payments.all()), Decimal('0'))
    return page(request, 'invoice', 'invoices', invoice=invoice, form=form, paid=paid, balance=invoice.total-paid)


@workspace(management=True)
def distribute(request):
    form = DistributionForm(request.POST or None, initial={key: request.GET.get(key) for key in ('batch', 'source', 'start_date', 'end_date')})
    preview = None
    valid = form.is_valid() if request.method == 'POST' else False
    # Counts use the same filters as allocation, even before quantities are entered.
    query = Lead.objects.all()
    for name, lookup in [('batch', 'import_batch'), ('source', 'source'),
                         ('start_date', 'created_at__date__gte'), ('end_date', 'created_at__date__lte')]:
        try:
            value = form.fields[name].clean(form[name].value())
        except forms.ValidationError:
            query = query.none()
            continue
        if value:
            query = query.filter(**{lookup: value})
    total_leads = query.count()
    unassigned = query.filter(assigned_caller__isnull=True).count()
    assigned = total_leads - unassigned
    reassign = form['reassign'].value() in (True, 'on', 'True')
    available = total_leads if reassign else unassigned
    if request.method == 'POST' and valid:
        with transaction.atomic():
            eligible = query if form.cleaned_data['reassign'] else query.filter(assigned_caller__isnull=True)
            total = sum(form.cleaned_data[f'caller_{c.pk}'] for c in form.callers)
            selected = list(eligible.select_for_update().order_by('created_at', 'pk')[:total])
            if len(selected) < total:
                form.add_error(None, f'Only {len(selected)} matching leads are available; you requested {total}. No assignments were changed.')
            else:
                preview = [{'name': employee_name(c), 'count': form.cleaned_data[f'caller_{c.pk}']} for c in form.callers if form.cleaned_data[f'caller_{c.pk}']]
                if request.POST.get('action') == 'assign':
                    offset = changed = skipped = 0
                    for caller in form.callers:
                        count = form.cleaned_data[f'caller_{caller.pk}']
                        if count:
                            result = bulk_assign_leads([lead.pk for lead in selected[offset:offset+count]], caller, request.user,
                                                       reassign=form.cleaned_data['reassign'], reason='Batch quantity allocation')
                            changed += result['assigned_count'] + result['reassigned_count']
                            skipped += result['skipped_count']
                            offset += count
                    audit(request, 'ASSIGNMENT', f'Distributed {changed} leads; skipped {skipped}')
                    remaining = query.filter(assigned_caller__isnull=True).count()
                    messages.success(request, f'{changed} leads assigned. {remaining} leads remain unassigned in this selection. {skipped} already assigned to the same caller were skipped.')
                    from urllib.parse import urlencode
                    filters = {key: str(form.cleaned_data[key].pk) if key == 'batch' else str(form.cleaned_data[key])
                               for key in ('batch', 'source', 'start_date', 'end_date') if form.cleaned_data.get(key)}
                    return redirect(reverse('web:lead-distribute') + '?' + urlencode(filters))
    from apps.leads.models import LeadImportBatch
    batches = LeadImportBatch.objects.annotate(
        current_total=Count('leads'),
        remaining=Count('leads', filter=Q(leads__assigned_caller__isnull=True)),
        allocated=Count('leads', filter=Q(leads__assigned_caller__isnull=False)),
    ).order_by('-created_at')[:30]
    return page(request, 'distribution', 'leads', form=form, preview=preview,
                total_leads=total_leads, assigned=assigned, unassigned=unassigned, available=available, batches=batches)



@workspace(management=True)
def people_overview(request):
    from apps.accounts.capabilities import is_caller_capable
    from apps.activity.models import DesktopDailySummary, DesktopDevice, EmployeeOfficeAssignment, WorkSession
    from apps.calls.models import CallRecording
    from .attendance_services import get_attendance_records

    today = timezone.localdate()
    now = timezone.now()
    tz = timezone.get_current_timezone()
    today_start = timezone.make_aware(datetime.combine(today, time.min), tz)

    all_employees = list(User.objects.filter(is_active=True).order_by('first_name', 'username'))
    emp_ids = [e.pk for e in all_employees]

    attendance_map = {r.employee_id: r for r in Attendance.objects.filter(date=today)}
    on_leave = set(LeaveRequest.objects.filter(status='APPROVED', start_date__lte=today, end_date__gte=today).values_list('employee_id', flat=True))
    holiday = Holiday.objects.filter(date=today).first()

    # Authoritative today attendance & shifts (WorkSession + Attendance unified)
    att_day_map = {
        rec.employee_id: rec
        for rec in get_attendance_records(user=request.user, start_date=today, end_date=today, now=now)
    }
    ws_today_map = {}
    for ws in WorkSession.objects.filter(user_id__in=emp_ids, date=today).order_by('-started_at'):
        ws_today_map.setdefault(ws.user_id, ws)

    office_map = {}
    for oa in EmployeeOfficeAssignment.objects.filter(user_id__in=emp_ids, is_active=True).select_related('office').order_by('-is_primary', 'office__name'):
        office_map.setdefault(oa.user_id, oa.office.name)

    pc_online_ids = set(
        DesktopDevice.objects.filter(
            user_id__in=emp_ids,
            is_active=True,
            is_revoked=False,
            last_seen_at__gte=now - timedelta(minutes=5),
        ).values_list('user_id', flat=True)
    )
    pc_today_map = {
        s.user_id: s.total_active_seconds
        for s in DesktopDailySummary.objects.filter(user_id__in=emp_ids, date=today)
    }
    today_calls_map = {
        r['caller_id']: r
        for r in Call.objects.filter(caller_id__in=emp_ids, started_at__gte=today_start)
        .values('caller_id')
        .annotate(
            total=Count('id'),
            outbound=Count('id', filter=Q(direction=Call.Direction.OUTBOUND)),
            inbound=Count('id', filter=Q(direction=Call.Direction.INBOUND)),
            recordings=Count('id', filter=Q(recording__isnull=False)),
            ai_recordings=Count(
                'id',
                filter=Q(recording__transcript_status=CallRecording.TranscriptStatus.COMPLETED),
            ),
        )
    }
    work_report_ids = set(
        WorkReport.objects.filter(employee_id__in=emp_ids, date=today).values_list('employee_id', flat=True)
    )

    all_rows = []
    summary = {'PRESENT': 0, 'WFH': 0, 'LEAVE': 0, 'WEEK_OFF': 0, 'HOLIDAY': 0, 'NOT_MARKED': 0}

    for employee in all_employees:
        record = attendance_map.get(employee.pk)
        att_day = att_day_map.get(employee.pk)
        ws = ws_today_map.get(employee.pk)

        if record:
            status_code = record.status
            status_label = record.get_status_display()
        elif ws:
            status_code = 'PRESENT'
            if ws.status == WorkSession.Status.ACTIVE:
                status_label = 'Active Shift'
            elif ws.status == WorkSession.Status.PAUSED:
                status_label = 'On Break'
            else:
                status_label = att_day.status_label if att_day else 'Present (Shift)'
        elif employee.pk in on_leave:
            status_code = 'LEAVE'
            status_label = 'On Leave'
        elif holiday:
            status_code = 'HOLIDAY'
            status_label = f'Holiday ({holiday.name})'
        else:
            status_code = 'NOT_MARKED'
            status_label = 'Not marked yet'

        summary[status_code] = summary.get(status_code, 0) + 1

        checked_in = (att_day.first_start_dt if att_day and att_day.first_start_dt else (record.checked_in if record else None))
        checked_out = (att_day.final_end_dt if att_day and att_day.final_end_dt else (record.checked_out if record else None))
        net_work_formatted = att_day.net_work_formatted if att_day and att_day.net_work_seconds else (
            f"{record.hours}h" if record and record.hours else ''
        )
        is_late = bool(record.is_late if record else False)
        pc_sec = pc_today_map.get(employee.pk, 0) or 0
        pc_active_display = (
            f"{pc_sec // 3600}h {(pc_sec % 3600) // 60}m"
            if pc_sec >= 3600 else (f"{pc_sec // 60}m" if pc_sec >= 60 else '')
        )
        c_row = today_calls_map.get(employee.pk, {})

        all_rows.append({
            'employee': employee,
            'role': employee.role,
            'role_display': employee.get_role_display(),
            'designation': employee.designation or ('Admission Counselor' if employee.role == User.Role.CALLER else employee.get_role_display()),
            'branch': office_map.get(employee.pk, ''),
            'status_code': status_code,
            'status_label': status_label,
            'is_active_shift': bool(ws and ws.status in (WorkSession.Status.ACTIVE, WorkSession.Status.PAUSED)),
            'record': record,
            'checked_in': checked_in,
            'checked_out': checked_out,
            'hours': record.hours if record else (round(att_day.net_work_seconds / 3600, 1) if att_day and att_day.net_work_seconds else 0),
            'net_work_formatted': net_work_formatted,
            'is_late': is_late,
            'remark': record.login_remark if record else '',
            'is_caller': is_caller_capable(employee),
            'pc_online': employee.pk in pc_online_ids,
            'pc_active_seconds': pc_sec,
            'pc_active_display': pc_active_display,
            'today_calls': c_row.get('total', 0),
            'today_outbound': c_row.get('outbound', 0),
            'today_inbound': c_row.get('inbound', 0),
            'today_recordings': c_row.get('recordings', 0),
            'today_ai_recordings': c_row.get('ai_recordings', 0),
            'work_report_done': employee.pk in work_report_ids,
        })

    q = request.GET.get('q', '').strip().lower()
    selected_status = request.GET.get('status', '').strip()
    selected_role = request.GET.get('role', '').strip()

    filtered_rows = all_rows
    if q:
        filtered_rows = [
            r for r in filtered_rows
            if q in (r['employee'].get_full_name() or '').lower()
            or q in (r['employee'].username or '').lower()
            or q in (r['employee'].email or '').lower()
            or q in (r['designation'] or '').lower()
            or q in (r['branch'] or '').lower()
        ]

    if selected_status:
        filtered_rows = [r for r in filtered_rows if r['status_code'] == selected_status]

    if selected_role:
        filtered_rows = [r for r in filtered_rows if r['role'] == selected_role]

    active_filters_count = sum(1 for v in [q, selected_status, selected_role] if v)

    total_team = len(all_employees)
    on_duty = summary.get('PRESENT', 0) + summary.get('WFH', 0)
    on_leave_count = summary.get('LEAVE', 0)
    not_marked_count = summary.get('NOT_MARKED', 0)
    pc_online_count = len(pc_online_ids)
    today_total_calls = sum(r['today_calls'] for r in all_rows)
    today_inbound_calls = sum(r['today_inbound'] for r in all_rows)
    today_recordings = sum(r['today_recordings'] for r in all_rows)
    work_reports_today_count = len(work_report_ids)

    pending_approvals = User.objects.filter(is_active=False).count()
    pending_leaves = LeaveRequest.objects.filter(status='PENDING').count()
    pending_corrections = AttendanceCorrectionRequest.objects.filter(status='PENDING').count()

    roles_list = sorted(list({e.role for e in all_employees if e.role}))

    return page(
        request,
        'people_overview',
        'people-overview',
        records=paginate(request, filtered_rows),
        total_team=total_team,
        on_duty=on_duty,
        on_leave_count=on_leave_count,
        not_marked_count=not_marked_count,
        pc_online_count=pc_online_count,
        today_total_calls=today_total_calls,
        today_inbound_calls=today_inbound_calls,
        today_recordings=today_recordings,
        work_reports_today_count=work_reports_today_count,
        summary=summary,
        today=today,
        holiday=holiday,
        pending_approvals=pending_approvals,
        pending_leaves=pending_leaves,
        pending_corrections=pending_corrections,
        search_query=request.GET.get('q', '').strip(),
        selected_status=selected_status,
        selected_role=selected_role,
        roles_list=roles_list,
        active_filters_count=active_filters_count,
    )


@roles(FINANCE)
def finance_overview(request):
    from apps.leads.models import Admission

    today = timezone.localdate()
    month_start = today.replace(day=1)

    receipts_today = Payment.objects.filter(date=today).aggregate(n=Sum('amount'))['n'] or Decimal('0')
    receipts_month = Payment.objects.filter(date__gte=month_start, date__lte=today).aggregate(n=Sum('amount'))['n'] or Decimal('0')

    admission_fees_today = Admission.objects.filter(admission_date=today).aggregate(n=Sum('fees'))['n'] or Decimal('0')
    admission_fees_month = Admission.objects.filter(admission_date__gte=month_start, admission_date__lte=today).aggregate(n=Sum('fees'))['n'] or Decimal('0')

    expenses_today = Expense.objects.filter(date=today, voided=False).aggregate(n=Sum('amount'))['n'] or Decimal('0')
    expenses_month = Expense.objects.filter(date__gte=month_start, date__lte=today, voided=False).aggregate(n=Sum('amount'))['n'] or Decimal('0')

    payroll_today = Payroll.objects.filter(payment_date=today).aggregate(n=Sum('amount'))['n'] or Decimal('0')
    payroll_month = Payroll.objects.filter(payment_date__gte=month_start, payment_date__lte=today).aggregate(n=Sum('amount'))['n'] or Decimal('0')

    open_payroll_queries = PayrollQuery.objects.filter(resolved_at__isnull=True).count()
    active_staff_count = User.objects.filter(is_active=True).count()
    pending_attendance_corrections = AttendanceCorrectionRequest.objects.filter(status='PENDING').count()

    return table_page(
        request,
        'Finance overview',
        'finance',
        ['Record type', 'Today', f'{today.strftime("%b %Y")} (MTD)', 'Open / Action'],
        [
            {'cells': ['Invoice receipts', f'₹{receipts_today:,.2f}', f'₹{receipts_month:,.2f}', ''], 'url': reverse('web:invoices'), 'label': 'Invoices & payments'},
            {'cells': ['Recorded admission fees', f'₹{admission_fees_today:,.2f}', f'₹{admission_fees_month:,.2f}', ''], 'url': reverse('web:admissions'), 'label': 'Admissions'},
            {'cells': ['Expenses', f'₹{expenses_today:,.2f}', f'₹{expenses_month:,.2f}', ''], 'url': reverse('web:expenses'), 'label': 'Expenses'},
            {'cells': ['Salary payments', f'₹{payroll_today:,.2f}', f'₹{payroll_month:,.2f}', ''], 'url': reverse('web:payroll'), 'label': 'Salary records'},
            {'cells': ['Attendance payment sheet', f'{active_staff_count} active staff', today.strftime('%B %Y'), f'{pending_attendance_corrections} pending correction{"s" if pending_attendance_corrections != 1 else ""}'], 'url': f"{reverse('web:attendance')}?view=payroll", 'label': 'Payment attendance'},
            {'cells': ['Payroll queries', '—', '—', f'{open_payroll_queries} open'], 'url': reverse('web:payroll'), 'label': 'Review queries'},
        ],
        subtitle='Recorded finance, admission fees, and monthly payment attendance summary. This workspace does not initiate bank transfers.',
    )


@login_required
@require_POST
def notifications_mark_read(request):
    """Marks either a single in-app Notification (via notif_id) or all unread
    notifications for the signed-in user as read."""
    from django.http import JsonResponse
    from django.utils.http import url_has_allowed_host_and_scheme
    from apps.notifications.models import Notification

    now = timezone.now()
    qs = Notification.objects.filter(recipient=request.user, is_read=False)
    notif_id = (request.POST.get('notif_id') or '').strip()
    if notif_id.isdigit():
        qs = qs.filter(pk=int(notif_id))
    updated = qs.update(is_read=True, read_at=now)

    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or 'application/json' in request.headers.get('accept', ''):
        remaining = Notification.objects.filter(recipient=request.user, is_read=False).count()
        return JsonResponse({'ok': True, 'marked': updated, 'remaining_unread': remaining})

    next_url = request.POST.get('next') or request.META.get('HTTP_REFERER') or ''
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(next_url)
    return redirect('web:employee-home')
