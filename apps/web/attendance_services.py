"""
Domain services for employee attendance calculation, status evaluation, and reporting.

Redesigned attendance rules:
1. Attendance is based on actual Start Shift / End Shift workflow and verified net working time,
   not merely on login.
2. Full Shift: >= 8 hours (28,800s) net work time, or < 8h with approved MIN_DURATION exception/correction.
3. Short Shift: Ended shift with < 8 hours net work time and no approved exception.
4. Active Shift: Shift currently in progress (Active or Paused) on the current date.
5. Missing Checkout: Shift from a past date that was not properly checked out or auto-closed.
6. Approved Leave: Approved LeaveRequest covering the target date.
7. Holiday: Company Holiday on the target date.
8. Weekly Off: Designated weekly off (e.g. Sunday) when no shift is worked.
9. Absent: Past scheduled working day with no shift, no leave, no holiday, and no approved exception.
"""
import calendar
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone

from apps.accounts.models import CallerSession, User
from apps.activity.models import (
    DesktopActivityBucket,
    DesktopDailySummary,
    DesktopTrackingSession,
    EmployeeOfficeAssignment,
    PolicyException,
    WorkSession,
)
from apps.activity.policy_services import (
    MIN_NET_WORK_SECONDS,
    calculate_persisted_net_work_seconds,
    get_active_policy_exception,
)
from apps.web.models import (
    Attendance,
    AttendanceCorrectionRequest,
    AttendancePhotoRequest,
    Holiday,
    LeaveRequest,
    Payroll,
)

HALF_DAY_MIN_NET_SECONDS = 4 * 3600  # 4 hours net work for 0.5 payable day on unapproved short shifts
ORG_ATTENDANCE_VIEW_ROLES = {"SUPER_ADMIN", "ADMIN", "ACCOUNTANT"}


def format_seconds_to_hms(seconds: int | float | None) -> str:
    """Formats total seconds into 'Xh Ym' or '0h 0m'."""
    if not seconds or seconds < 0:
        return "0h 0m"
    total_sec = int(seconds)
    hours = total_sec // 3600
    minutes = (total_sec % 3600) // 60
    return f"{hours}h {minutes}m"


def format_dt(dt: datetime | None, target_date: date | None = None) -> str:
    """Formats datetime to local time string 'HH:MM AM/PM'."""
    if not dt:
        return "-"
    local = timezone.localtime(dt)
    if target_date and local.date() != target_date:
        diff_days = (local.date() - target_date).days
        sign = f"+{diff_days}d" if diff_days > 0 else f"{diff_days}d"
        return f"{local.strftime('%I:%M %p')} ({sign})"
    return local.strftime("%I:%M %p")


def format_date_str(d: date | None) -> str:
    """Formats date to 'DD Mon YYYY'."""
    if not d:
        return "-"
    return d.strftime("%d %b %Y")



ATTENDANCE_STATUS_CHOICES = [
    ("FULL_SHIFT", "Full Shift (8h+)"),
    ("SHORT_SHIFT", "Short Shift (< 8h)"),
    ("ACTIVE_SHIFT", "Active Shift"),
    ("MISSING_CHECKOUT", "Missing Checkout"),
    ("ABSENT", "Absent"),
    ("LEAVE", "On Leave"),
    ("HOLIDAY", "Holiday"),
    ("WEEK_OFF", "Weekly Off (Sunday)"),
    ("SCHEDULED", "Scheduled"),
    ("NOT_STARTED", "Not Started Yet"),
]

ATTENDANCE_SOURCE_CHOICES = [
    ("PC", "PC Desktop Tracker"),
    ("MOBILE", "Vaani Mobile APK"),
    ("BOTH", "PC + Mobile"),
]


def resolve_attendance_source(
    has_worked: bool,
    has_pc: bool = False,
    has_mobile: bool = False,
    is_admin_only_correction: bool = False,
) -> tuple[str, str, str]:
    """
    Classifies the attendance capture source for a single employee-day.
    Returns (source_code, source_label, source_badge_class).
    """
    if not has_worked:
        return ("NONE", "—", "source-none")
    if has_pc and has_mobile:
        return ("BOTH", "PC + Mobile", "source-both")
    if has_pc:
        return ("PC", "PC Desktop Tracker", "source-pc")
    if has_mobile:
        return ("MOBILE", "Vaani Mobile APK", "source-mobile")
    if is_admin_only_correction:
        return ("ADMIN", "Admin / Web", "source-web")
    return ("MOBILE", "Vaani Mobile APK", "source-mobile")


def batch_fetch_attendance_sources(
    emp_ids: list[int],
    start_date: date,
    end_date: date,
) -> tuple[dict[tuple[int, date], str], set[tuple[int, date]]]:
    """
    Batch-fetches authoritative PC Desktop Tracker and Vaani Mobile APK attendance
    evidence for all employees in [start_date, end_date] without N+1 queries.

    Returns:
      - pc_map: {(user_id, date): machine_name_str}
      - mobile_set: {(user_id, date)}
    """
    pc_map: dict[tuple[int, date], str] = {}
    mobile_set: set[tuple[int, date]] = set()
    if not emp_ids:
        return pc_map, mobile_set

    start_dt = timezone.make_aware(datetime.combine(start_date, time.min))
    end_dt = timezone.make_aware(datetime.combine(end_date, time.max))

    # 1. PC Desktop Tracker signals: DesktopTrackingSession (work_session.date),
    #    DesktopActivityBucket (local date), and DesktopDailySummary (archived dates)
    dts_qs = (
        DesktopTrackingSession.objects.filter(
            user_id__in=emp_ids,
            work_session__date__gte=start_date,
            work_session__date__lte=end_date,
        )
        .select_related("device", "work_session")
        .order_by("started_at")
    )
    for dts in dts_qs:
        key = (dts.user_id, dts.work_session.date)
        mname = (dts.device.machine_name or "").strip() if dts.device_id else ""
        if key not in pc_map or (mname and not pc_map[key]):
            pc_map[key] = mname

    bucket_rows = (
        DesktopActivityBucket.objects.filter(
            user_id__in=emp_ids,
            bucket_start__gte=start_dt,
            bucket_start__lte=end_dt,
        )
        .values_list("user_id", "bucket_start", "device__machine_name")
        .distinct()
    )
    for uid, b_start, mname in bucket_rows:
        if not b_start:
            continue
        local_d = timezone.localtime(b_start).date() if timezone.is_aware(b_start) else b_start.date()
        if start_date <= local_d <= end_date:
            key = (uid, local_d)
            clean_name = (mname or "").strip()
            if key not in pc_map or (clean_name and not pc_map[key]):
                pc_map[key] = clean_name

    summary_rows = DesktopDailySummary.objects.filter(
        user_id__in=emp_ids,
        date__gte=start_date,
        date__lte=end_date,
    ).values_list("user_id", "date")
    for uid, s_date in summary_rows:
        pc_map.setdefault((uid, s_date), "")

    # 2. Vaani Mobile APK signals: CallerSession (mobile login / attendance link)
    #    and approved AttendancePhotoRequest (mobile selfie check-in)
    cs_qs = (
        CallerSession.objects.filter(caller_id__in=emp_ids)
        .filter(
            Q(attendance__date__gte=start_date, attendance__date__lte=end_date)
            | Q(logged_in_at__gte=start_dt, logged_in_at__lte=end_dt)
            | Q(verified_at__gte=start_dt, verified_at__lte=end_dt)
        )
        .select_related("attendance")
    )
    for cs in cs_qs:
        if cs.attendance_id and cs.attendance and start_date <= cs.attendance.date <= end_date:
            mobile_set.add((cs.caller_id, cs.attendance.date))
        for ts in (cs.verified_at, cs.logged_in_at):
            if ts:
                local_d = timezone.localtime(ts).date() if timezone.is_aware(ts) else ts.date()
                if start_date <= local_d <= end_date:
                    mobile_set.add((cs.caller_id, local_d))

    photo_rows = AttendancePhotoRequest.objects.filter(
        employee_id__in=emp_ids,
        action="IN",
        status="APPROVED",
        created_at__gte=start_dt,
        created_at__lte=end_dt,
    ).values_list("employee_id", "created_at")
    for uid, created_at in photo_rows:
        if created_at:
            local_d = timezone.localtime(created_at).date() if timezone.is_aware(created_at) else created_at.date()
            if start_date <= local_d <= end_date:
                mobile_set.add((uid, local_d))

    return pc_map, mobile_set

@dataclass
class AttendanceDayRecord:
    employee_id: int
    employee_name: str
    username: str
    role: str
    role_display: str
    date: date
    date_formatted: str
    primary_branch_name: str
    primary_branch_code: str
    shift_workflow_enabled: bool
    first_start_dt: datetime | None
    first_start_formatted: str
    final_end_dt: datetime | None
    final_end_formatted: str
    gross_seconds: int
    gross_formatted: str
    break_seconds: int
    break_formatted: str
    net_work_seconds: int
    net_work_formatted: str
    net_work_hours: float
    required_work_seconds: int
    required_work_hours: float
    status_code: str
    status_label: str
    status_badge_class: str
    exception_status: str | None
    exception_notes: str | None
    correction_id: int | None
    correction_status: str | None
    notes: str
    is_today: bool
    is_past: bool
    is_future: bool
    has_active_shift: bool
    attendance_source: str = "NONE"
    attendance_source_label: str = "—"
    attendance_source_badge_class: str = "source-none"
    pc_device_name: str = ""
    has_pc_attendance: bool = False
    has_mobile_attendance: bool = False


def calculate_daily_attendance_record(
    employee: User,
    target_date: date,
    sessions_for_date: list[WorkSession] | None = None,
    legacy_attendance: Attendance | None = None,
    approved_leave: LeaveRequest | None = None,
    holiday: Holiday | None = None,
    primary_branch: Any | None = None,
    policy_exceptions: list[PolicyException] | None = None,
    correction_request: AttendanceCorrectionRequest | list[AttendanceCorrectionRequest] | None = None,
    now: datetime | None = None,
    has_pc_attendance: bool = False,
    has_mobile_attendance: bool = False,
    pc_device_name: str = "",
) -> AttendanceDayRecord:
    """
    Evaluates authoritative attendance metrics and status for an employee on a specific date.
    """
    current_time = now or timezone.now()
    today = timezone.localdate(current_time)
    is_today = (target_date == today)
    is_past = (target_date < today)
    is_future = (target_date > today)

    # Local day cutoff for target_date (midnight at end of target_date)
    day_cutoff = timezone.make_aware(datetime.combine(target_date + timedelta(days=1), time.min))

    # 1. Branch information
    b_name = primary_branch.name if primary_branch else "Unassigned"
    b_code = primary_branch.code if primary_branch else "-"

    # 2. Check WorkSessions
    sessions = sessions_for_date or []
    first_start = None
    final_end = None
    gross_seconds = 0
    total_break_seconds = 0
    total_net_seconds = 0
    has_active = False
    has_completed = False
    has_missing_checkout = False

    if sessions:
        # Sort sessions chronologically
        sessions_sorted = sorted(sessions, key=lambda s: s.started_at)
        first_start = sessions_sorted[0].started_at

        # Check active state and final end
        for s in sessions_sorted:
            if s.status in [WorkSession.Status.ACTIVE, WorkSession.Status.PAUSED]:
                if is_past:
                    has_missing_checkout = True
                else:
                    has_active = True
            elif s.status == WorkSession.Status.COMPLETED:
                has_completed = True
                if s.closure_reason == WorkSession.ClosureReason.MIDNIGHT_CUTOFF:
                    has_missing_checkout = True
            elif s.status == WorkSession.Status.AUTO_CLOSED:
                has_missing_checkout = True

            # If session ended on a subsequent date without an approved correction, flag missing checkout
            if s.ended_at:
                s_end_local = timezone.localtime(s.ended_at) if timezone.is_aware(s.ended_at) else s.ended_at
                if s_end_local.date() > target_date:
                    has_missing_checkout = True

            # Calculate net work seconds strictly from database records
            calc_now = current_time if is_today else day_cutoff
            s_net = calculate_persisted_net_work_seconds(s, now=calc_now)
            total_net_seconds += s_net

            # Bounded s_end for gross duration
            if is_today:
                s_end = s.ended_at or current_time
            else:
                s_end = min(s.ended_at, day_cutoff) if s.ended_at else s.started_at

            if final_end is None or (s.ended_at and s.ended_at > final_end):
                final_end = s.ended_at

            # Gross & breaks
            if s_end > s.started_at:
                gross_seconds += int((s_end - s.started_at).total_seconds())
            for b in s.breaks.all():
                b_end = b.ended_at or (current_time if is_today else min(day_cutoff, s_end))
                if b_end > b.started_at:
                    total_break_seconds += int((b_end - b.started_at).total_seconds())

    # Fallback to legacy Attendance model if no WorkSessions exist
    elif legacy_attendance:
        first_start = legacy_attendance.checked_in
        final_end = legacy_attendance.checked_out
        if first_start:
            if final_end:
                f_end_local = timezone.localtime(final_end) if timezone.is_aware(final_end) else final_end
                if f_end_local.date() > target_date:
                    has_missing_checkout = True
                    end_calc = min(final_end, day_cutoff)
                else:
                    has_completed = True
                    end_calc = final_end
            else:
                if is_today:
                    has_active = True
                    end_calc = current_time
                else:
                    has_missing_checkout = True
                    end_calc = first_start

            if end_calc > first_start:
                gross_seconds = int((end_calc - first_start).total_seconds())
                total_net_seconds = gross_seconds

    # 3. Check Exceptions and Approved Corrections
    exception_status = None
    exception_notes = None
    has_duration_exception = False

    # Check active PolicyException (MIN_DURATION) strictly for employee and target_date
    if policy_exceptions:
        for exc in policy_exceptions:
            if exc.user_id != employee.pk or not exc.is_active or not exc.is_approved:
                continue
            exc_start = timezone.localtime(exc.valid_from).date() if timezone.is_aware(exc.valid_from) else exc.valid_from.date()
            exc_end = timezone.localtime(exc.valid_until).date() if timezone.is_aware(exc.valid_until) else exc.valid_until.date()
            if not (exc_start <= target_date <= exc_end):
                continue
            if exc.rule_type == PolicyException.RuleType.MIN_DURATION:
                has_duration_exception = True
                exception_status = "Approved Exception (Early Leave)"
                exception_notes = exc.reason
                break

    # Normalize correction_request into a list
    corrections_list: list[AttendanceCorrectionRequest] = []
    if isinstance(correction_request, list):
        corrections_list = [cr for cr in correction_request if cr.employee_id == employee.pk and cr.date == target_date]
    elif correction_request and correction_request.employee_id == employee.pk and correction_request.date == target_date:
        corrections_list = [correction_request]

    corr_id = None
    corr_status = None
    approved_corrections = [cr for cr in corrections_list if cr.status == AttendanceCorrectionRequest.Status.APPROVED]

    if corrections_list:
        primary_cr = approved_corrections[0] if approved_corrections else corrections_list[0]
        corr_id = primary_cr.pk
        corr_status = primary_cr.status

    exc_statuses = []
    exc_notes_list = []

    for cr in approved_corrections:
        req_t = cr.request_type
        if req_t == AttendanceCorrectionRequest.RequestType.LATE_ARRIVAL:
            exc_statuses.append("Approved Late Arrival")
            if cr.review_notes:
                exc_notes_list.append(cr.review_notes)
            elif cr.reason:
                exc_notes_list.append(cr.reason)
        elif req_t == AttendanceCorrectionRequest.RequestType.EARLY_SHIFT_END:
            has_duration_exception = True
            exc_statuses.append("Approved Early Shift-End")
            if cr.review_notes:
                exc_notes_list.append(cr.review_notes)
            elif cr.reason:
                exc_notes_list.append(cr.reason)
        elif req_t == AttendanceCorrectionRequest.RequestType.SHORT_SHIFT:
            has_duration_exception = True
            exc_statuses.append("Approved Short Shift")
            if cr.review_notes:
                exc_notes_list.append(cr.review_notes)
            elif cr.reason:
                exc_notes_list.append(cr.reason)
        elif req_t == AttendanceCorrectionRequest.RequestType.MISSING_CHECKOUT:
            has_missing_checkout = False
            exc_statuses.append("Approved Missing Checkout")
            if cr.review_notes:
                exc_notes_list.append(cr.review_notes)
            elif cr.reason:
                exc_notes_list.append(cr.reason)
            if cr.requested_end:
                final_end = cr.requested_end
                if first_start and final_end > first_start:
                    gross_seconds = int((final_end - first_start).total_seconds())
                    total_net_seconds = max(0, gross_seconds - total_break_seconds)
            if cr.requested_net_hours is not None:
                total_net_seconds = int(cr.requested_net_hours * 3600)
        else:
            has_duration_exception = True
            exc_statuses.append(f"Approved Correction: {cr.get_request_type_display()}")
            if cr.review_notes:
                exc_notes_list.append(cr.review_notes)
            elif cr.reason:
                exc_notes_list.append(cr.reason)
            if cr.requested_net_hours is not None:
                total_net_seconds = int(cr.requested_net_hours * 3600)

    if exc_statuses:
        exception_status = " & ".join(exc_statuses)
        exception_notes = " | ".join(exc_notes_list) if exc_notes_list else None

    # 4. Determine Status (Authoritative Precedence)
    required_work_seconds = MIN_NET_WORK_SECONDS  # 28,800 (8h)
    status_code = "ABSENT"
    status_label = "Absent"
    status_badge_class = "badge-danger"

    if approved_leave:
        status_code = "LEAVE"
        status_label = "On Leave"
        status_badge_class = "badge-amber"
        required_work_seconds = 0
        exception_status = None
        exception_notes = None
    elif holiday:
        status_code = "HOLIDAY"
        status_label = f"Holiday ({holiday.name})"
        status_badge_class = "badge-blue"
        required_work_seconds = 0
        exception_status = None
        exception_notes = None
    elif has_missing_checkout:
        status_code = "MISSING_CHECKOUT"
        status_label = "Missing Checkout / Exception"
        status_badge_class = "badge-danger"
    elif has_active:
        status_code = "ACTIVE_SHIFT"
        status_label = "Active Shift"
        status_badge_class = "badge-mint"
    elif has_completed or (sessions and final_end):
        if total_net_seconds >= MIN_NET_WORK_SECONDS or has_duration_exception:
            status_code = "FULL_SHIFT"
            if total_net_seconds >= MIN_NET_WORK_SECONDS:
                status_label = "Full Shift Completed (8h+)"
            elif any(cr.request_type == AttendanceCorrectionRequest.RequestType.EARLY_SHIFT_END for cr in approved_corrections):
                status_label = "Full Shift (Early End Approved)"
            else:
                status_label = "Full Shift (Exception Approved)"
            status_badge_class = "badge-success"
        elif target_date.weekday() == 6 or (legacy_attendance and legacy_attendance.status == "WEEK_OFF"):
            status_code = "WEEK_OFF"
            status_label = "Weekly Off (Sunday Worked)"
            status_badge_class = "badge-muted"
            required_work_seconds = 0
        else:
            status_code = "SHORT_SHIFT"
            status_label = "Short Shift (< 8h Net)"
            status_badge_class = "badge-warning"
    elif target_date.weekday() == 6 or (legacy_attendance and legacy_attendance.status == "WEEK_OFF"):
        status_code = "WEEK_OFF"
        status_label = "Weekly Off (Sunday)"
        status_badge_class = "badge-muted"
        required_work_seconds = 0
        exception_status = None
        exception_notes = None
    elif is_today:
        status_code = "NOT_STARTED"
        status_label = "Not Started Yet"
        status_badge_class = "badge-subtle"
    elif is_future:
        status_code = "SCHEDULED"
        status_label = "Scheduled"
        status_badge_class = "badge-subtle"
    else:
        # Past date with no shift, no leave, no holiday, no weekly off
        status_code = "ABSENT"
        status_label = "Absent"
        status_badge_class = "badge-danger"
        if not corr_id or corr_status != AttendanceCorrectionRequest.Status.APPROVED:
            exception_status = None
            exception_notes = None

    note_parts = []
    if legacy_attendance and legacy_attendance.login_remark:
        note_parts.append(legacy_attendance.login_remark)
    if sessions and sessions[0].admin_closure_note:
        if sessions[0].admin_closure_note not in note_parts:
            note_parts.append(sessions[0].admin_closure_note)
    notes = " | ".join(note_parts)

    worked_status_codes = {"FULL_SHIFT", "SHORT_SHIFT", "ACTIVE_SHIFT", "ACTIVE", "MISSING_CHECKOUT"}
    has_worked_day = (first_start is not None) or (status_code in worked_status_codes)
    is_admin_only_correction = bool(approved_corrections and not sessions and not legacy_attendance)
    source_code, source_label, source_badge_class = resolve_attendance_source(
        has_worked=has_worked_day,
        has_pc=has_pc_attendance,
        has_mobile=has_mobile_attendance,
        is_admin_only_correction=is_admin_only_correction,
    )

    return AttendanceDayRecord(
        employee_id=employee.pk,
        employee_name=employee.get_full_name() or employee.username,
        username=employee.username,
        role=employee.role,
        role_display=employee.get_role_display(),
        date=target_date,
        date_formatted=format_date_str(target_date),
        primary_branch_name=b_name,
        primary_branch_code=b_code,
        shift_workflow_enabled=getattr(employee, "shift_workflow_enabled", False),
        first_start_dt=first_start,
        first_start_formatted=format_dt(first_start, target_date),
        final_end_dt=final_end,
        final_end_formatted=format_dt(final_end, target_date),
        gross_seconds=gross_seconds,
        gross_formatted=format_seconds_to_hms(gross_seconds),
        break_seconds=total_break_seconds,
        break_formatted=format_seconds_to_hms(total_break_seconds),
        net_work_seconds=total_net_seconds,
        net_work_formatted=format_seconds_to_hms(total_net_seconds),
        net_work_hours=round(total_net_seconds / 3600.0, 2),
        required_work_seconds=required_work_seconds,
        required_work_hours=round(required_work_seconds / 3600.0, 2),
        status_code=status_code,
        status_label=status_label,
        status_badge_class=status_badge_class,
        exception_status=exception_status,
        exception_notes=exception_notes,
        correction_id=corr_id,
        correction_status=corr_status,
        notes=notes,
        is_today=is_today,
        is_past=is_past,
        is_future=is_future,
        has_active_shift=has_active,
        attendance_source=source_code,
        attendance_source_label=source_label,
        attendance_source_badge_class=source_badge_class,
        pc_device_name=pc_device_name if has_worked_day and has_pc_attendance else "",
        has_pc_attendance=bool(has_worked_day and has_pc_attendance),
        has_mobile_attendance=bool(has_worked_day and source_code in {"MOBILE", "BOTH"}),
    )


def get_attendance_records(
    user: User,
    start_date: date,
    end_date: date,
    employee_id: int | None = None,
    branch_id: str | None = None,
    status_filter: str | None = None,
    q: str | None = None,
    now: datetime | None = None,
    source_filter: str | None = None,
) -> list[AttendanceDayRecord]:
    """
    Retrieves and calculates AttendanceDayRecords across a date range for authorized users.
    Optimized with prefetching and batch dictionary maps to avoid N+1 queries.
    """
    is_admin = user.role in ORG_ATTENDANCE_VIEW_ROLES or getattr(user, "is_superuser", False)
    is_manager = user.role == "MANAGER"

    # 1. Base employees query with strict authorization scoping
    employees_qs = User.objects.filter(is_active=True).select_related()
    if not (is_admin or is_manager):
        # Regular employees can ONLY ever view their own records
        employees_qs = employees_qs.filter(pk=user.pk)
    elif is_manager:
        # Branch managers are scoped strictly to their assigned active branches
        mgr_branch_ids = list(EmployeeOfficeAssignment.objects.filter(
            user=user, is_active=True
        ).values_list("office_id", flat=True))
        if not mgr_branch_ids:
            employees_qs = employees_qs.filter(pk=user.pk)
        else:
            if branch_id:
                if branch_id not in [str(b) for b in mgr_branch_ids]:
                    return []  # Unauthorized branch requested by manager
                assigned_user_ids = EmployeeOfficeAssignment.objects.filter(
                    office_id=branch_id, is_active=True, is_primary=True
                ).values_list("user_id", flat=True)
            else:
                assigned_user_ids = EmployeeOfficeAssignment.objects.filter(
                    office_id__in=mgr_branch_ids, is_active=True, is_primary=True
                ).values_list("user_id", flat=True)
            employees_qs = employees_qs.filter(pk__in=assigned_user_ids)
            if employee_id:
                employees_qs = employees_qs.filter(pk=employee_id)
    else:
        # Admins
        if employee_id:
            employees_qs = employees_qs.filter(pk=employee_id)
        if branch_id:
            assigned_user_ids = EmployeeOfficeAssignment.objects.filter(
                office_id=branch_id, is_active=True, is_primary=True
            ).values_list("user_id", flat=True)
            employees_qs = employees_qs.filter(pk__in=assigned_user_ids)

    employees = list(employees_qs.order_by("first_name", "username"))
    if not employees:
        return []

    emp_ids = [e.pk for e in employees]

    # 2. Batch fetch primary branch assignments
    assignments = EmployeeOfficeAssignment.objects.filter(
        user_id__in=emp_ids, is_active=True, is_primary=True
    ).select_related("office")
    branch_map = {a.user_id: a.office for a in assignments}

    # 3. Batch fetch WorkSessions with segments and breaks
    sessions_qs = WorkSession.objects.filter(
        user_id__in=emp_ids, date__gte=start_date, date__lte=end_date
    ).prefetch_related("segments", "breaks", "breaks__reason_config")
    sessions_by_emp_date: dict[tuple[int, date], list[WorkSession]] = {}
    for s in sessions_qs:
        key = (s.user_id, s.date)
        sessions_by_emp_date.setdefault(key, []).append(s)

    # 4. Batch fetch legacy Attendance records
    att_qs = Attendance.objects.filter(
        employee_id__in=emp_ids, date__gte=start_date, date__lte=end_date
    )
    att_by_emp_date = {(a.employee_id, a.date): a for a in att_qs}

    # 5. Batch fetch approved Leaves
    leave_qs = LeaveRequest.objects.filter(
        employee_id__in=emp_ids,
        status="APPROVED",
        start_date__lte=end_date,
        end_date__gte=start_date,
    )
    leave_by_emp_date: dict[tuple[int, date], LeaveRequest] = {}
    for lv in leave_qs:
        cur_d = max(lv.start_date, start_date)
        end_d = min(lv.end_date, end_date)
        while cur_d <= end_d:
            leave_by_emp_date[(lv.employee_id, cur_d)] = lv
            cur_d += timedelta(days=1)

    # 6. Batch fetch Holidays
    holidays = Holiday.objects.filter(date__gte=start_date, date__lte=end_date)
    holiday_map = {h.date: h for h in holidays}

    # 7. Batch fetch Policy Exceptions (MIN_DURATION)
    start_dt = timezone.make_aware(datetime.combine(start_date, time.min))
    end_dt = timezone.make_aware(datetime.combine(end_date, time.max))
    exceptions_qs = PolicyException.objects.filter(
        user_id__in=emp_ids,
        is_active=True,
        is_approved=True,
        rule_type=PolicyException.RuleType.MIN_DURATION,
        valid_from__lte=end_dt,
        valid_until__gte=start_dt,
    )
    exceptions_by_emp_date: dict[tuple[int, date], list[PolicyException]] = {}
    for ex in exceptions_qs:
        ex_start = timezone.localtime(ex.valid_from).date() if timezone.is_aware(ex.valid_from) else ex.valid_from.date()
        ex_end = timezone.localtime(ex.valid_until).date() if timezone.is_aware(ex.valid_until) else ex.valid_until.date()
        cur_d = max(start_date, ex_start)
        d_end = min(end_date, ex_end)
        while cur_d <= d_end:
            exceptions_by_emp_date.setdefault((ex.user_id, cur_d), []).append(ex)
            cur_d += timedelta(days=1)

    # 8. Batch fetch AttendanceCorrectionRequests (prioritizing APPROVED)
    corrections_qs = AttendanceCorrectionRequest.objects.filter(
        employee_id__in=emp_ids, date__gte=start_date, date__lte=end_date
    ).annotate(
        priority=Case(
            When(status=AttendanceCorrectionRequest.Status.APPROVED, then=Value(0)),
            default=Value(1),
            output_field=IntegerField(),
        )
    ).order_by("priority", "-created_at")
    corrections_by_emp_date: dict[tuple[int, date], list[AttendanceCorrectionRequest]] = {}
    for cr in corrections_qs:
        key = (cr.employee_id, cr.date)
        corrections_by_emp_date.setdefault(key, []).append(cr)

    # 9. Batch fetch Attendance Source signals (PC Desktop Tracker vs Vaani Mobile APK)
    pc_source_map, mobile_source_set = batch_fetch_attendance_sources(emp_ids, start_date, end_date)

    current_time = now or timezone.now()

    # Generate dates descending
    cur = end_date
    date_list = []
    while cur >= start_date:
        date_list.append(cur)
        cur -= timedelta(days=1)

    src_filter_clean = (source_filter or "").strip().upper()

    records: list[AttendanceDayRecord] = []
    for d in date_list:
        h = holiday_map.get(d)
        for emp in employees:
            key = (emp.pk, d)
            sess_list = sessions_by_emp_date.get(key, [])
            leg_att = att_by_emp_date.get(key)
            lv = leave_by_emp_date.get(key)
            br = branch_map.get(emp.pk)
            ex_list = exceptions_by_emp_date.get(key, [])
            cr = corrections_by_emp_date.get(key, [])
            has_pc = key in pc_source_map
            has_mobile = key in mobile_source_set
            pc_dev_name = pc_source_map.get(key, "")

            rec = calculate_daily_attendance_record(
                employee=emp,
                target_date=d,
                sessions_for_date=sess_list,
                legacy_attendance=leg_att,
                approved_leave=lv,
                holiday=h,
                primary_branch=br,
                policy_exceptions=ex_list,
                correction_request=cr,
                now=current_time,
                has_pc_attendance=has_pc,
                has_mobile_attendance=has_mobile,
                pc_device_name=pc_dev_name,
            )

            # Apply attendance source filter (PC / MOBILE / BOTH)
            if src_filter_clean:
                if src_filter_clean == "PC":
                    if rec.attendance_source not in {"PC", "BOTH"}:
                        continue
                elif src_filter_clean == "MOBILE":
                    if rec.attendance_source not in {"MOBILE", "BOTH"}:
                        continue
                elif src_filter_clean == "BOTH":
                    if rec.attendance_source != "BOTH":
                        continue
                elif rec.attendance_source != src_filter_clean:
                    continue

            # Apply status filter if present (case-insensitive with aliases)
            if status_filter:
                s_upper = status_filter.strip().upper()
                if s_upper in {"ACTIVE", "ACTIVE_SHIFT"}:
                    if rec.status_code not in {"ACTIVE", "ACTIVE_SHIFT"}:
                        continue
                elif s_upper in {"LEAVE", "ON_LEAVE"}:
                    if rec.status_code not in {"LEAVE", "ON_LEAVE"}:
                        continue
                elif rec.status_code != s_upper:
                    continue

            # Apply free-text search filter if present
            if q:
                q_clean = q.strip().lower()
                matched = (
                    q_clean in rec.employee_name.lower()
                    or q_clean in rec.username.lower()
                    or q_clean in rec.primary_branch_name.lower()
                    or q_clean in rec.primary_branch_code.lower()
                    or q_clean in rec.status_label.lower()
                    or q_clean in rec.attendance_source_label.lower()
                    or (rec.pc_device_name and q_clean in rec.pc_device_name.lower())
                )
                if not matched:
                    continue

            records.append(rec)

    return records


def get_daily_summary_kpis(
    user: User,
    target_date: date,
    branch_id: str | None = None,
    employee_id: int | None = None,
    source_filter: str | None = None,
) -> dict[str, Any]:
    """
    Computes summary KPI metrics for the Daily Attendance dashboard.
    """
    all_records = get_attendance_records(
        user=user,
        start_date=target_date,
        end_date=target_date,
        branch_id=branch_id,
        employee_id=employee_id,
    )
    pc_attendance_count = sum(1 for r in all_records if r.attendance_source in {"PC", "BOTH"})
    mobile_attendance_count = sum(1 for r in all_records if r.attendance_source in {"MOBILE", "BOTH"})
    both_attendance_count = sum(1 for r in all_records if r.attendance_source == "BOTH")

    src_clean = (source_filter or "").strip().upper()
    if src_clean == "PC":
        records = [r for r in all_records if r.attendance_source in {"PC", "BOTH"}]
    elif src_clean == "MOBILE":
        records = [r for r in all_records if r.attendance_source in {"MOBILE", "BOTH"}]
    elif src_clean == "BOTH":
        records = [r for r in all_records if r.attendance_source == "BOTH"]
    else:
        records = all_records

    total_staff = len(records)
    full_shift_count = sum(1 for r in records if r.status_code == "FULL_SHIFT")
    active_count = sum(1 for r in records if r.status_code in {"ACTIVE", "ACTIVE_SHIFT"})
    short_shift_count = sum(1 for r in records if r.status_code == "SHORT_SHIFT")
    missing_checkout_count = sum(1 for r in records if r.status_code == "MISSING_CHECKOUT")
    leave_count = sum(1 for r in records if r.status_code in {"LEAVE", "ON_LEAVE"})
    week_off_holiday_count = sum(1 for r in records if r.status_code in ["WEEK_OFF", "HOLIDAY"])
    absent_count = sum(1 for r in records if r.status_code == "ABSENT")
    not_started_count = sum(1 for r in records if r.status_code == "NOT_STARTED")

    total_net_seconds = sum(r.net_work_seconds for r in records)
    total_break_seconds = sum(r.break_seconds for r in records)

    return {
        "target_date": target_date,
        "target_date_formatted": format_date_str(target_date),
        "total_staff": total_staff,
        "full_shift_count": full_shift_count,
        "active_count": active_count,
        "short_shift_count": short_shift_count,
        "missing_checkout_count": missing_checkout_count,
        "leave_count": leave_count,
        "week_off_holiday_count": week_off_holiday_count,
        "absent_count": absent_count,
        "not_started_count": not_started_count,
        "pc_attendance_count": pc_attendance_count,
        "mobile_attendance_count": mobile_attendance_count,
        "both_attendance_count": both_attendance_count,
        "total_net_hours": round(total_net_seconds / 3600.0, 1),
        "total_break_hours": round(total_break_seconds / 3600.0, 1),
    }


def get_monthly_totals_from_records(records: list[AttendanceDayRecord]) -> dict[str, Any]:
    """
    Calculates monthly employee totals directly from individual daily records
    without double counting or intermediate rounding errors.
    """
    total_records = len(records)
    total_net_seconds = sum(r.net_work_seconds for r in records)
    total_break_seconds = sum(r.break_seconds for r in records)
    full_shifts = sum(1 for r in records if r.status_code == "FULL_SHIFT")
    short_shifts = sum(1 for r in records if r.status_code == "SHORT_SHIFT")
    missing_checkouts = sum(1 for r in records if r.status_code == "MISSING_CHECKOUT")
    active_shifts = sum(1 for r in records if r.status_code in {"ACTIVE", "ACTIVE_SHIFT"})
    leaves = sum(1 for r in records if r.status_code in {"LEAVE", "ON_LEAVE"})
    holidays = sum(1 for r in records if r.status_code == "HOLIDAY")
    week_offs = sum(1 for r in records if r.status_code == "WEEK_OFF")
    absents = sum(1 for r in records if r.status_code == "ABSENT")
    pc_days = sum(1 for r in records if r.attendance_source in {"PC", "BOTH"})
    mobile_days = sum(1 for r in records if r.attendance_source in {"MOBILE", "BOTH"})

    worked_days = full_shifts + short_shifts

    avg_net_hours = 0.0
    if worked_days > 0:
        avg_net_hours = round((total_net_seconds / 3600.0) / worked_days, 2)

    return {
        "total_records": total_records,
        "total_net_seconds": total_net_seconds,
        "total_net_hours": round(total_net_seconds / 3600.0, 2),
        "total_break_seconds": total_break_seconds,
        "total_break_hours": round(total_break_seconds / 3600.0, 2),
        "worked_days": worked_days,
        "avg_net_hours": avg_net_hours,
        "full_shifts": full_shifts,
        "short_shifts": short_shifts,
        "active_shifts": active_shifts,
        "missing_checkouts": missing_checkouts,
        "leaves": leaves,
        "holidays": holidays,
        "week_offs": week_offs,
        "absents": absents,
        "pc_days": pc_days,
        "mobile_days": mobile_days,
    }


@dataclass
class AttendanceLeaderboardEntry:
    rank: int
    employee_id: int
    employee_name: str
    username: str
    role: str
    role_display: str
    designation: str
    primary_branch_name: str
    primary_branch_code: str
    profile_url: str
    history_url: str
    medal: str  # 'gold', 'silver', 'bronze', or ''
    attendance_score: float  # 0.0 - 100.0
    present_days: int
    eligible_working_days: int
    attendance_pct: float  # e.g. 95.5
    on_time_pct: float  # e.g. 90.0
    late_count: int
    total_net_hours: float
    full_shifts: int
    short_shifts: int
    leaves_count: int
    holidays_count: int
    week_offs_count: int


@dataclass
class AttendanceLeaderboardSummary:
    period: str  # 'this_month', 'prev_month', 'this_week', 'custom'
    period_label: str
    start_date: date
    start_date_formatted: str
    end_date: date
    end_date_formatted: str
    total_employees: int
    top_entries: list[AttendanceLeaderboardEntry]
    all_entries: list[AttendanceLeaderboardEntry]


def get_leaderboard_date_range(
    period: str = "this_month",
    date_from: date | None = None,
    date_to: date | None = None,
    now: datetime | None = None,
) -> tuple[date, date, str]:
    """
    Computes start_date, end_date, and human-readable label for a leaderboard period.
    """
    current_time = now or timezone.now()
    today = timezone.localdate(current_time)

    period_clean = (period or "this_month").strip().lower()
    if period_clean == "prev_month":
        first_of_this_month = today.replace(day=1)
        end_d = first_of_this_month - timedelta(days=1)
        start_d = end_d.replace(day=1)
        label = f"Previous Month ({start_d.strftime('%B %Y')})"
    elif period_clean == "this_week":
        start_d = today - timedelta(days=today.weekday())
        end_d = today
        label = f"This Week ({start_d.strftime('%d %b')} – {end_d.strftime('%d %b %Y')})"
    elif period_clean == "custom" and date_from and date_to:
        start_d = min(date_from, date_to)
        end_d = max(date_from, date_to)
        label = f"Custom ({start_d.strftime('%d %b %Y')} – {end_d.strftime('%d %b %Y')})"
    else:  # this_month
        start_d = today.replace(day=1)
        end_d = today
        label = f"This Month ({start_d.strftime('%B %Y')})"

    return start_d, end_d, label


def get_attendance_leaderboard(
    user: User,
    period: str = "this_month",
    date_from: date | None = None,
    date_to: date | None = None,
    branch_id: str | None = None,
    top_n: int = 5,
    now: datetime | None = None,
) -> AttendanceLeaderboardSummary:
    """
    Calculates an authoritative, fair, and explainable attendance performance leaderboard
    for authorized users over the specified time period.

    Scoring formula (0 - 100):
    1. Attendance Consistency (Max 70 points):
       Evaluates presence against eligible working days (calendar days minus weekly offs,
       holidays, approved leaves, and days prior to employee hire date).
       - FULL_SHIFT (8h+ net or approved MIN_DURATION exception): 1.0 credit
       - ACTIVE_SHIFT (shift in progress today): 1.0 credit
       - SHORT_SHIFT (< 8h without approved exception): Pro-rated credit (net_seconds / 28800, max 0.75)
       - MISSING_CHECKOUT: Partial credit (0.50 credit)
       - ABSENT: 0.0 credit
       Consistency Points = min(1.0, total_credit / eligible_days) * 70.0 (or 70.0 if eligible_days == 0)

    2. Punctuality & Shift Compliance (Max 30 points):
       Evaluates check-in arrival time against the 10:00 AM standard shift start.
       - Arrival <= 10:00 AM: On-Time
       - Arrival > 10:00 AM with approved LATE_ARRIVAL correction: Excused On-Time
       - Arrival > 10:00 AM without approved correction: Late Arrival
       Punctuality Points = (on_time_days / worked_days) * 30.0 (or 30.0 if worked_days == 0)

    Total Score = round(Consistency Points + Punctuality Points, 1) [Range: 0.0 - 100.0]
    """
    from django.urls import reverse

    current_time = now or timezone.now()
    start_date, end_date, period_label = get_leaderboard_date_range(
        period=period, date_from=date_from, date_to=date_to, now=current_time
    )

    records = get_attendance_records(
        user=user,
        start_date=start_date,
        end_date=end_date,
        branch_id=branch_id,
        now=current_time,
    )

    if not records:
        return AttendanceLeaderboardSummary(
            period=period,
            period_label=period_label,
            start_date=start_date,
            start_date_formatted=format_date_str(start_date),
            end_date=end_date,
            end_date_formatted=format_date_str(end_date),
            total_employees=0,
            top_entries=[],
            all_entries=[],
        )

    # Group records by employee
    emp_ids = list({r.employee_id for r in records})
    emp_users_qs = User.objects.filter(pk__in=emp_ids).values("id", "date_joined", "designation", "role")
    emp_meta = {u["id"]: u for u in emp_users_qs}

    records_by_emp: dict[int, list[AttendanceDayRecord]] = {}
    for r in records:
        records_by_emp.setdefault(r.employee_id, []).append(r)

    entries: list[AttendanceLeaderboardEntry] = []

    for emp_id, emp_recs in records_by_emp.items():
        first_r = emp_recs[0]
        meta = emp_meta.get(emp_id, {})
        raw_joined = meta.get("date_joined")
        join_date = timezone.localtime(raw_joined).date() if raw_joined else date.min
        if join_date > end_date:
            # Employee was hired after this leaderboard period ended; exclude from leaderboard
            continue
        designation = meta.get("designation") or first_r.role_display

        eligible_days = 0
        present_days = 0
        full_shifts = 0
        short_shifts = 0
        total_credit = 0.0
        total_net_seconds = 0
        on_time_days = 0
        late_days = 0
        worked_days = 0
        leaves_count = 0
        holidays_count = 0
        week_offs_count = 0

        # Process each day record
        for rec in emp_recs:
            if rec.date < join_date:
                # Employee was not yet employed
                continue
            if rec.is_future:
                # Future date, not yet eligible
                continue
            if rec.is_today and rec.status_code == "NOT_STARTED":
                # Shift not started yet today; do not penalize as absence before workday concludes
                continue

            if rec.status_code == "WEEK_OFF" or rec.date.weekday() == 6:
                week_offs_count += 1
                if rec.net_work_seconds > 0:
                    total_net_seconds += rec.net_work_seconds
                continue
            elif rec.status_code == "HOLIDAY":
                holidays_count += 1
                if rec.net_work_seconds > 0:
                    total_net_seconds += rec.net_work_seconds
                continue
            elif rec.status_code in {"LEAVE", "ON_LEAVE"}:
                leaves_count += 1
                # Approved leave is not penalized; excluded from eligible working days
                continue

            # Eligible working day
            eligible_days += 1

            if rec.status_code == "FULL_SHIFT":
                present_days += 1
                full_shifts += 1
                worked_days += 1
                total_credit += 1.0
                total_net_seconds += rec.net_work_seconds
            elif rec.status_code in {"ACTIVE", "ACTIVE_SHIFT"}:
                present_days += 1
                worked_days += 1
                total_credit += 1.0
                total_net_seconds += rec.net_work_seconds
            elif rec.status_code == "SHORT_SHIFT":
                present_days += 1
                short_shifts += 1
                worked_days += 1
                pro_rated = min(0.75, max(0.25, round(rec.net_work_seconds / 28800.0, 2)))
                total_credit += pro_rated
                total_net_seconds += rec.net_work_seconds
            elif rec.status_code == "MISSING_CHECKOUT":
                present_days += 1
                worked_days += 1
                total_credit += 0.50
                total_net_seconds += rec.net_work_seconds
            else:
                # ABSENT or past NOT_STARTED
                pass

            # Punctuality evaluation for days with a check-in
            if rec.first_start_dt:
                local_start = timezone.localtime(rec.first_start_dt)
                is_after_10 = (local_start.hour > 10) or (local_start.hour == 10 and local_start.minute > 0)
                is_excused = bool(rec.exception_status and "Late Arrival" in rec.exception_status)
                if is_after_10 and not is_excused:
                    late_days += 1
                else:
                    on_time_days += 1

        # Calculate consistency and punctuality components
        if eligible_days > 0:
            attendance_pct = round((present_days / eligible_days) * 100.0, 1)
            consistency_rate = min(1.0, total_credit / eligible_days)
            consistency_pts = round(consistency_rate * 70.0, 1)

            if worked_days > 0:
                on_time_pct = round((on_time_days / worked_days) * 100.0, 1)
                punctuality_rate = on_time_days / worked_days
            else:
                on_time_pct = 0.0
                punctuality_rate = 0.0
            punctuality_pts = round(punctuality_rate * 30.0, 1)
            score = min(100.0, max(0.0, round(consistency_pts + punctuality_pts, 1)))
        else:
            # Zero eligible days (e.g. on approved leave whole period, or no working days)
            attendance_pct = 0.0
            on_time_pct = 0.0
            consistency_pts = 0.0
            punctuality_pts = 0.0
            score = 0.0

        profile_url = reverse("web:caller-detail", args=[emp_id])
        history_url = reverse("web:employee-attendance-history", args=[emp_id])

        entries.append(
            AttendanceLeaderboardEntry(
                rank=0,  # Assigned after sorting
                employee_id=emp_id,
                employee_name=first_r.employee_name,
                username=first_r.username,
                role=first_r.role,
                role_display=first_r.role_display,
                designation=designation,
                primary_branch_name=first_r.primary_branch_name,
                primary_branch_code=first_r.primary_branch_code,
                profile_url=profile_url,
                history_url=history_url,
                medal="",
                attendance_score=score,
                present_days=present_days,
                eligible_working_days=eligible_days,
                attendance_pct=attendance_pct,
                on_time_pct=on_time_pct,
                late_count=late_days,
                total_net_hours=round(total_net_seconds / 3600.0, 1),
                full_shifts=full_shifts,
                short_shifts=short_shifts,
                leaves_count=leaves_count,
                holidays_count=holidays_count,
                week_offs_count=week_offs_count,
            )
        )

    # Sort deterministically:
    # 1. Employees with eligible working days (> 0) come before employees with zero eligible days
    # 2. Descending attendance score
    # 3. Descending attendance %
    # 4. Descending on-time %
    # 5. Descending total net hours
    # 6. Alphabetical employee name
    entries.sort(
        key=lambda e: (
            0 if e.eligible_working_days > 0 else 1,
            -e.attendance_score,
            -e.attendance_pct,
            -e.on_time_pct,
            -e.total_net_hours,
            e.employee_name.lower(),
        )
    )

    # Assign ranks and medal badges (only employees with eligible working days can receive medals)
    medal_tier = 1
    for idx, entry in enumerate(entries, start=1):
        entry.rank = idx
        if entry.eligible_working_days > 0 and medal_tier <= 3:
            if medal_tier == 1:
                entry.medal = "gold"
            elif medal_tier == 2:
                entry.medal = "silver"
            elif medal_tier == 3:
                entry.medal = "bronze"
            medal_tier += 1
        else:
            entry.medal = ""

    return AttendanceLeaderboardSummary(
        period=period,
        period_label=period_label,
        start_date=start_date,
        start_date_formatted=format_date_str(start_date),
        end_date=end_date,
        end_date_formatted=format_date_str(end_date),
        total_employees=len(entries),
        top_entries=entries[:top_n],
        all_entries=entries,
    )


def _serialize_mobile_day_record(rec: AttendanceDayRecord, record_id: int) -> dict[str, Any]:
    """Serializes an AttendanceDayRecord for the mobile Employee Workspace Attendance UI.

    IN TIME and OUT TIME represent Shift Start (first_start_dt) and Shift End (final_end_dt),
    and total_hours represents the shift span from Shift Start to Shift End (gross_seconds),
    with net_work_seconds and break_seconds included for full transparency.
    """
    in_iso = rec.first_start_dt.isoformat() if rec.first_start_dt else None
    out_iso = rec.final_end_dt.isoformat() if rec.final_end_dt else None
    total_hours_formatted = rec.gross_formatted if rec.first_start_dt else "—"
    return {
        "id": record_id,
        "date": rec.date.isoformat(),
        "date_formatted": rec.date_formatted,
        "weekday_short": rec.date.strftime("%a"),
        "month": rec.date.strftime("%Y-%m"),
        "status": rec.status_code,
        "status_code": rec.status_code,
        "status_label": rec.status_label,
        "checked_in": in_iso,
        "checked_out": out_iso,
        "in_time": in_iso,
        "out_time": out_iso,
        "in_time_formatted": rec.first_start_formatted if rec.first_start_dt else "—",
        "out_time_formatted": (
            "Active"
            if (rec.has_active_shift and not rec.final_end_dt)
            else (rec.final_end_formatted if rec.final_end_dt else "—")
        ),
        "total_hours_seconds": rec.gross_seconds,
        "total_hours": round(rec.gross_seconds / 3600.0, 2),
        "total_hours_formatted": total_hours_formatted,
        "net_work_seconds": rec.net_work_seconds,
        "net_work_hours": rec.net_work_hours,
        "net_work_formatted": rec.net_work_formatted,
        "break_seconds": rec.break_seconds,
        "break_formatted": rec.break_formatted,
        "has_active_shift": rec.has_active_shift,
        "is_today": rec.is_today,
        "exception_status": rec.exception_status,
        "notes": rec.notes,
    }


def _aggregate_summary_bucket(records: list[AttendanceDayRecord]) -> dict[str, Any]:
    """Aggregates Present, Absent, Holiday, Sunday, Leave, and Shift Hours across daily records."""
    full_shift = 0
    short_shift = 0
    active_shift = 0
    missing_checkout = 0
    absent = 0
    holiday = 0
    sunday = 0
    leave = 0
    not_started = 0
    total_shift_seconds = 0
    total_net_seconds = 0
    total_break_seconds = 0

    for rec in records:
        if rec.is_future:
            continue
        code = rec.status_code
        if code == "FULL_SHIFT":
            full_shift += 1
        elif code == "SHORT_SHIFT":
            short_shift += 1
        elif code in {"ACTIVE", "ACTIVE_SHIFT"}:
            active_shift += 1
        elif code == "MISSING_CHECKOUT":
            missing_checkout += 1
        elif code == "ABSENT":
            absent += 1
        elif code == "HOLIDAY":
            holiday += 1
        elif code == "WEEK_OFF":
            sunday += 1
        elif code in {"LEAVE", "ON_LEAVE"}:
            leave += 1
        elif code == "NOT_STARTED":
            not_started += 1

        total_shift_seconds += rec.gross_seconds
        total_net_seconds += rec.net_work_seconds
        total_break_seconds += rec.break_seconds

    present = full_shift + short_shift + active_shift + missing_checkout
    eligible_working_days = present + absent
    attendance_pct = (
        round((present / eligible_working_days) * 100.0, 1)
        if eligible_working_days > 0
        else 0.0
    )

    return {
        "present": present,
        "full_shift": full_shift,
        "short_shift": short_shift,
        "active_shift": active_shift,
        "missing_checkout": missing_checkout,
        "absent": absent,
        "holiday": holiday,
        "sunday": sunday,
        "leave": leave,
        "not_started": not_started,
        "total_days": len([r for r in records if not r.is_future]),
        "eligible_working_days": eligible_working_days,
        "attendance_pct": attendance_pct,
        "total_shift_seconds": total_shift_seconds,
        "total_shift_hours": round(total_shift_seconds / 3600.0, 2),
        "total_shift_formatted": format_seconds_to_hms(total_shift_seconds),
        "total_net_seconds": total_net_seconds,
        "total_net_hours": round(total_net_seconds / 3600.0, 2),
        "total_net_formatted": format_seconds_to_hms(total_net_seconds),
        "total_break_seconds": total_break_seconds,
        "total_break_formatted": format_seconds_to_hms(total_break_seconds),
    }


def build_employee_attendance_overview(
    user: User,
    selected_month: str | None = None,
    max_daily_days: int = 366,
    now: datetime | None = None,
) -> dict[str, Any]:
    """
    Computes an employee's complete multi-month attendance overview and shift-based daily records:
    - Evaluates every day from the employee's effective start date through today using
      authoritative WorkSession (Shift Start / Shift End) + Holiday + Sunday + Leave rules.
    - Returns all-months totals, month-by-month breakdown (all months), today's shift summary,
      and daily shift records.
    """
    from django.db.models import Min

    current_time = now or timezone.now()
    today = timezone.localdate(current_time)

    joined_dt = getattr(user, "date_joined", None)
    join_date = (
        timezone.localtime(joined_dt).date()
        if (joined_dt and timezone.is_aware(joined_dt))
        else (joined_dt.date() if joined_dt else today)
    )
    if join_date > today:
        join_date = today

    earliest_ws = WorkSession.objects.filter(user=user).aggregate(m=Min("date"))["m"]
    earliest_att = Attendance.objects.filter(employee=user).aggregate(m=Min("date"))["m"]
    earliest_lv = LeaveRequest.objects.filter(employee=user, status="APPROVED").aggregate(
        m=Min("start_date")
    )["m"]

    candidates = [d for d in (join_date, earliest_ws, earliest_att, earliest_lv) if d is not None]
    effective_start = min(candidates) if candidates else today

    # Safety bound: 36 months max (~1095 days) so queries always stay instantaneous
    min_bound = (today.replace(day=1) - timedelta(days=1095)).replace(day=1)
    if effective_start < min_bound:
        effective_start = min_bound
    if effective_start > today:
        effective_start = today

    all_records = get_attendance_records(
        user=user,
        start_date=effective_start,
        end_date=today,
        employee_id=user.pk,
        now=current_time,
    )

    # Group records by YYYY-MM (all_records is already sorted descending by date)
    records_by_month: dict[str, list[AttendanceDayRecord]] = {}
    month_order: list[str] = []
    for rec in all_records:
        m_key = rec.date.strftime("%Y-%m")
        if m_key not in records_by_month:
            records_by_month[m_key] = []
            month_order.append(m_key)
        records_by_month[m_key].append(rec)

    current_month_key = today.strftime("%Y-%m")
    if current_month_key not in records_by_month:
        records_by_month[current_month_key] = []
        month_order.insert(0, current_month_key)

    monthly_summaries = []
    for m_key in month_order:
        m_recs = records_by_month[m_key]
        y_str, m_str = m_key.split("-")
        m_date = date(int(y_str), int(m_str), 1)
        bucket = _aggregate_summary_bucket(m_recs)
        monthly_summaries.append({
            "month": m_key,
            "label": m_date.strftime("%B %Y"),
            "short_label": m_date.strftime("%b %Y"),
            **bucket,
        })

    all_months_summary = _aggregate_summary_bucket(all_records)
    all_months_summary["months_count"] = len(monthly_summaries)

    today_rec = next((r for r in all_records if r.date == today), None)
    today_shift = _serialize_mobile_day_record(today_rec, int(today.strftime("%Y%m%d"))) if today_rec else None

    if selected_month and selected_month in records_by_month:
        target_daily = records_by_month[selected_month]
    else:
        cutoff_daily = today - timedelta(days=max_daily_days)
        target_daily = [r for r in all_records if r.date >= cutoff_daily]

    serialized_daily = [
        _serialize_mobile_day_record(rec, int(rec.date.strftime("%Y%m%d")))
        for rec in target_daily
    ]

    return {
        "effective_start_date": effective_start.isoformat(),
        "current_month": current_month_key,
        "today_shift": today_shift,
        "all_months": all_months_summary,
        "months": monthly_summaries,
        "daily_records": serialized_daily,
    }


# -----------------------------------------------------------------------------
# Monthly Payroll & Payment Attendance Reporting
# -----------------------------------------------------------------------------

PAYROLL_MATRIX_CODES = (
    ("P", "Full Day (>= 8h or approved)"),
    ("H", "Half Day (4h to < 8h = 0.5 day)"),
    ("S", "Short (< 4h = 0 day)"),
    ("L", "Approved Leave (Paid)"),
    ("HO", "Company Holiday (Paid)"),
    ("W", "Weekly Off / Sunday (Paid)"),
    ("A", "Absent (LOP / Unpaid)"),
    ("M", "Missing Checkout (Needs Review)"),
    ("*", "Active Shift (In Progress)"),
    ("-", "Not Applicable / Upcoming"),
)


def parse_month_bounds(month_str: str | None, today: date | None = None) -> tuple[date, date, str, str, int]:
    """
    Parses a 'YYYY-MM' month string into (start_date, end_date, month_key, month_label, calendar_days).
    Falls back cleanly to the current local month if empty or invalid.
    """
    ref_today = today or timezone.localdate()
    year, month = ref_today.year, ref_today.month
    if month_str:
        clean = month_str.strip()
        try:
            parsed = datetime.strptime(clean, "%Y-%m").date()
            if 1900 <= parsed.year <= 2100:
                year, month = parsed.year, parsed.month
        except ValueError:
            pass
    cal_days = calendar.monthrange(year, month)[1]
    start_d = date(year, month, 1)
    end_d = date(year, month, cal_days)
    return start_d, end_d, f"{year:04d}-{month:02d}", start_d.strftime("%B %Y"), cal_days


def get_previous_month_key(month_key: str) -> str:
    """Returns 'YYYY-MM' for the month immediately preceding month_key."""
    start_d, _, _, _, _ = parse_month_bounds(month_key)
    prev_end = start_d - timedelta(days=1)
    return prev_end.strftime("%Y-%m")


def get_next_month_key(month_key: str) -> str:
    """Returns 'YYYY-MM' for the month immediately following month_key."""
    _, end_d, _, _, _ = parse_month_bounds(month_key)
    next_start = end_d + timedelta(days=1)
    return next_start.strftime("%Y-%m")


@dataclass
class EmployeePayrollAttendanceRow:
    employee_id: int
    employee_name: str
    username: str
    role: str
    role_display: str
    designation: str
    primary_branch_name: str
    primary_branch_code: str
    date_joined: date | None
    period_start: date
    period_end: date
    month_calendar_days: int
    evaluated_days: int
    working_days: int
    full_days: int
    active_days: int
    half_days: int
    short_under_half_days: int
    short_days: int
    missing_checkout_days: int
    approved_leaves: int
    holidays: int
    week_offs: int
    paid_off_days: int
    absent_days: int
    late_days: int
    total_net_seconds: int
    total_net_hours: float
    total_break_seconds: int
    total_break_hours: float
    avg_net_hours: float
    payable_days: float
    unpaid_days: float
    payable_pct: float
    pending_corrections: int
    needs_review: bool
    review_status: str
    review_note: str
    payroll_id: int | None
    payroll_amount: Decimal | None
    payroll_deduction: Decimal | None
    payroll_payment_date: date | None
    payroll_status: str
    first_missing_date: date | None
    history_url: str
    day_codes: dict[date, str] = field(default_factory=dict)
    day_hours: dict[date, float] = field(default_factory=dict)
    pc_days: int = 0
    mobile_days: int = 0
    both_days: int = 0
    primary_source_code: str = "NONE"
    primary_source_label: str = "—"
    primary_source_badge_class: str = "source-none"
    source_summary_display: str = "—"
    pc_device_name: str = ""
    has_pc_attendance: bool = False

    @property
    def worked_days(self) -> int:
        return self.full_days + self.active_days + self.short_days + self.missing_checkout_days

    @property
    def present_full_days(self) -> int:
        return self.full_days + self.active_days

    @property
    def total_net_formatted(self) -> str:
        return format_seconds_to_hms(self.total_net_seconds)

    @property
    def payable_days_display(self) -> str:
        if float(self.payable_days).is_integer():
            return str(int(self.payable_days))
        return f"{self.payable_days:.1f}"

    @property
    def unpaid_days_display(self) -> str:
        if float(self.unpaid_days).is_integer():
            return str(int(self.unpaid_days))
        return f"{self.unpaid_days:.1f}"


@dataclass
class PayrollAttendanceReport:
    period_label: str
    month_key: str
    start_date: date
    end_date: date
    month_calendar_days: int
    is_full_month: bool
    dates: list[date]
    rows: list[EmployeePayrollAttendanceRow]
    daily_records: list[AttendanceDayRecord]
    totals: dict[str, Any]


def build_payroll_attendance_report(
    user: User,
    start_date: date,
    end_date: date,
    branch_id: str | None = None,
    employee_id: int | None = None,
    q: str | None = None,
    only_needs_review: bool = False,
    now: datetime | None = None,
    source_filter: str | None = None,
) -> PayrollAttendanceReport:
    """
    Builds a single, transparent, accountant-ready attendance summary per employee
    for salary & payment calculation over [start_date, end_date].

    Payable Day Rules (exact mathematical invariant: payable_days + unpaid_days == evaluated_days):
      - Full Shift (>= 8h net OR approved early-end/MIN_DURATION exception): 1.0 payable day
      - Active Shift (today in progress): 1.0 payable day
      - Half / Short Shift (4h <= net < 8h, unapproved): 0.5 payable day (0.5 unpaid)
      - Short Shift (< 4h net, unapproved): 0.0 payable day (1.0 unpaid)
      - Approved Leave / Company Holiday / Weekly Off (Sunday): 1.0 payable day
      - Absent (unaccounted past working day): 0.0 payable day (1.0 unpaid / LOP)
      - Missing Checkout (past unclosed session): 0.0 payable day until resolved (flagged Needs Review)
      - Future dates, today NOT_STARTED, and pre-joining days without activity are excluded from evaluated_days.
    """
    from django.urls import reverse

    if end_date < start_date:
        start_date, end_date = end_date, start_date

    current_time = now or timezone.now()
    today = timezone.localdate(current_time)

    # Determine whether this period represents a full calendar month
    cal_days_in_start = calendar.monthrange(start_date.year, start_date.month)[1]
    is_full_month = (
        start_date.day == 1
        and end_date.year == start_date.year
        and end_date.month == start_date.month
        and end_date.day == cal_days_in_start
    )
    if is_full_month:
        month_calendar_days = cal_days_in_start
        period_label = start_date.strftime("%B %Y")
        month_key = start_date.strftime("%Y-%m")
    else:
        month_calendar_days = (end_date - start_date).days + 1
        period_label = f"{start_date.strftime('%d %b %Y')} – {end_date.strftime('%d %b %Y')}"
        month_key = start_date.strftime("%Y-%m")

    # Sorted date axis for Monthly Matrix export
    dates: list[date] = []
    cur_d = start_date
    while cur_d <= end_date:
        dates.append(cur_d)
        cur_d += timedelta(days=1)

    daily_records = get_attendance_records(
        user=user,
        start_date=start_date,
        end_date=end_date,
        employee_id=employee_id,
        branch_id=branch_id,
        q=q,
        now=current_time,
    )

    if not daily_records:
        return PayrollAttendanceReport(
            period_label=period_label,
            month_key=month_key,
            start_date=start_date,
            end_date=end_date,
            month_calendar_days=month_calendar_days,
            is_full_month=is_full_month,
            dates=dates,
            rows=[],
            daily_records=[],
            totals={
                "employees_count": 0,
                "ready_count": 0,
                "needs_review_count": 0,
                "paid_count": 0,
                "total_evaluated_days": 0,
                "total_full_days": 0,
                "total_active_days": 0,
                "total_half_days": 0,
                "total_short_under_half_days": 0,
                "total_short_days": 0,
                "total_approved_leaves": 0,
                "total_holidays": 0,
                "total_week_offs": 0,
                "total_paid_off_days": 0,
                "total_absent_days": 0,
                "total_missing_checkouts": 0,
                "total_payable_days": 0.0,
                "total_unpaid_days": 0.0,
                "total_net_hours": 0.0,
                "total_paid_amount": Decimal("0.00"),
                "pc_employees_count": 0,
                "mobile_employees_count": 0,
                "total_pc_days": 0,
                "total_mobile_days": 0,
            },
        )

    # Group records by employee (preserving deterministic alphabetical order)
    records_by_emp: dict[int, list[AttendanceDayRecord]] = {}
    emp_order: list[int] = []
    for rec in daily_records:
        if rec.employee_id not in records_by_emp:
            records_by_emp[rec.employee_id] = []
            emp_order.append(rec.employee_id)
        records_by_emp[rec.employee_id].append(rec)

    # Batch load employee metadata (date_joined, designation)
    emp_meta = {
        u["id"]: u
        for u in User.objects.filter(pk__in=emp_order).values("id", "date_joined", "designation")
    }

    # Batch load pending correction requests in period
    pending_corr_counts: dict[int, int] = {}
    for emp_pk in AttendanceCorrectionRequest.objects.filter(
        employee_id__in=emp_order,
        date__gte=start_date,
        date__lte=end_date,
        status=AttendanceCorrectionRequest.Status.PENDING,
    ).values_list("employee_id", flat=True):
        pending_corr_counts[emp_pk] = pending_corr_counts.get(emp_pk, 0) + 1

    # Batch load Payroll entries for the month(s) covered by this period
    first_month_day = start_date.replace(day=1)
    last_month_day = end_date.replace(day=1)
    payroll_map: dict[int, dict[str, Any]] = {}
    for p in Payroll.objects.filter(
        employee_id__in=emp_order,
        month__gte=first_month_day,
        month__lte=last_month_day,
    ).order_by("payment_date", "pk"):
        slot = payroll_map.setdefault(
            p.employee_id,
            {
                "id": p.pk,
                "amount": Decimal("0.00"),
                "deduction": Decimal("0.00"),
                "payment_date": p.payment_date,
            },
        )
        slot["id"] = p.pk
        slot["amount"] += p.amount
        slot["deduction"] += p.deduction_amount
        slot["payment_date"] = p.payment_date

    rows: list[EmployeePayrollAttendanceRow] = []
    activity_statuses = {
        "FULL_SHIFT",
        "ACTIVE",
        "ACTIVE_SHIFT",
        "SHORT_SHIFT",
        "MISSING_CHECKOUT",
        "LEAVE",
        "ON_LEAVE",
    }

    for emp_id in emp_order:
        emp_recs = sorted(records_by_emp[emp_id], key=lambda r: r.date)
        first_r = emp_recs[0]
        meta = emp_meta.get(emp_id, {})
        raw_joined = meta.get("date_joined")
        join_date = timezone.localtime(raw_joined).date() if raw_joined else None
        designation = (meta.get("designation") or "").strip() or first_r.role_display

        # If historical activity exists before date_joined (e.g. backfilled records), respect earliest activity
        activity_dates = [r.date for r in emp_recs if r.status_code in activity_statuses]
        effective_join_date = join_date
        if activity_dates:
            earliest_act = min(activity_dates)
            if effective_join_date is None or earliest_act < effective_join_date:
                effective_join_date = earliest_act

        # Exclude employees hired strictly after the report period with zero activity in range
        if effective_join_date and effective_join_date > end_date and not activity_dates:
            continue

        evaluated_days = 0
        working_days = 0
        full_days = 0
        active_days = 0
        half_days = 0
        short_under_half_days = 0
        missing_checkout_days = 0
        approved_leaves = 0
        holidays = 0
        week_offs = 0
        absent_days = 0
        late_days = 0
        pc_days = 0
        mobile_days = 0
        both_days = 0
        pc_device_name = ""
        total_net_seconds = 0
        total_break_seconds = 0
        first_missing_date: date | None = None
        day_codes: dict[date, str] = {}
        day_hours: dict[date, float] = {}

        for rec in emp_recs:
            day_hours[rec.date] = rec.net_work_hours
            if rec.pc_device_name and not pc_device_name:
                pc_device_name = rec.pc_device_name

            # Pre-joining day without activity
            if effective_join_date and rec.date < effective_join_date:
                day_codes[rec.date] = "-"
                continue

            # Future day
            if rec.is_future or rec.date > today:
                day_codes[rec.date] = "-"
                continue

            # Today not started yet: don't count as evaluated or absent yet
            if rec.is_today and rec.status_code == "NOT_STARTED":
                day_codes[rec.date] = "-"
                continue

            evaluated_days += 1
            total_net_seconds += rec.net_work_seconds
            total_break_seconds += rec.break_seconds

            if rec.attendance_source == "PC":
                pc_days += 1
            elif rec.attendance_source == "MOBILE":
                mobile_days += 1
            elif rec.attendance_source == "BOTH":
                both_days += 1

            # Track unexcused late arrival (> 10:00 AM)
            if rec.first_start_dt and rec.status_code in {
                "FULL_SHIFT",
                "ACTIVE",
                "ACTIVE_SHIFT",
                "SHORT_SHIFT",
                "MISSING_CHECKOUT",
            }:
                local_start = timezone.localtime(rec.first_start_dt)
                is_after_ten = (local_start.hour > 10) or (local_start.hour == 10 and local_start.minute > 0)
                if is_after_ten and not (
                    rec.exception_status and "Late Arrival" in rec.exception_status
                ):
                    late_days += 1

            code = rec.status_code
            if code == "FULL_SHIFT":
                full_days += 1
                working_days += 1
                day_codes[rec.date] = "P"
            elif code in {"ACTIVE", "ACTIVE_SHIFT"}:
                active_days += 1
                working_days += 1
                day_codes[rec.date] = "*"
            elif code == "SHORT_SHIFT":
                working_days += 1
                if rec.net_work_seconds >= HALF_DAY_MIN_NET_SECONDS:
                    half_days += 1
                    day_codes[rec.date] = "H"
                else:
                    short_under_half_days += 1
                    day_codes[rec.date] = "S"
            elif code == "MISSING_CHECKOUT":
                missing_checkout_days += 1
                working_days += 1
                if first_missing_date is None:
                    first_missing_date = rec.date
                day_codes[rec.date] = "M"
            elif code in {"LEAVE", "ON_LEAVE"}:
                approved_leaves += 1
                day_codes[rec.date] = "L"
            elif code == "HOLIDAY":
                holidays += 1
                day_codes[rec.date] = "HO"
            elif code == "WEEK_OFF":
                week_offs += 1
                day_codes[rec.date] = "W"
            else:  # ABSENT or any other unaccounted past workday
                absent_days += 1
                working_days += 1
                day_codes[rec.date] = "A"

        short_days = half_days + short_under_half_days
        paid_off_days = approved_leaves + holidays + week_offs
        payable_days = round(
            float(full_days + active_days + approved_leaves + holidays + week_offs) + (half_days * 0.5),
            2,
        )
        unpaid_days = round(max(0.0, float(evaluated_days) - payable_days), 2)
        payable_pct = round((payable_days / evaluated_days) * 100.0, 1) if evaluated_days > 0 else 0.0

        worked_count = full_days + active_days + short_days + missing_checkout_days
        total_net_hours = round(total_net_seconds / 3600.0, 2)
        total_break_hours = round(total_break_seconds / 3600.0, 2)
        avg_net_hours = round(total_net_hours / worked_count, 2) if worked_count > 0 else 0.0

        pending_corr = pending_corr_counts.get(emp_id, 0)
        needs_review = (missing_checkout_days > 0) or (pending_corr > 0)
        review_parts: list[str] = []
        if missing_checkout_days:
            review_parts.append(f"{missing_checkout_days} missing checkout{'s' if missing_checkout_days != 1 else ''}")
        if pending_corr:
            review_parts.append(f"{pending_corr} pending correction{'s' if pending_corr != 1 else ''}")
        review_status = "Needs Review" if needs_review else "Ready"
        review_note = ", ".join(review_parts) if review_parts else "All verified"

        total_pc_emp_days = pc_days + both_days
        total_mobile_emp_days = mobile_days + both_days
        if total_pc_emp_days > 0 and total_mobile_emp_days > 0:
            primary_source_code = "BOTH"
            primary_source_label = "PC + Mobile"
            primary_source_badge_class = "source-both"
            source_summary_display = f"{total_pc_emp_days}d PC · {total_mobile_emp_days}d Mobile"
        elif total_pc_emp_days > 0:
            primary_source_code = "PC"
            primary_source_label = "PC Desktop Tracker"
            primary_source_badge_class = "source-pc"
            source_summary_display = f"{total_pc_emp_days}d PC"
        elif total_mobile_emp_days > 0:
            primary_source_code = "MOBILE"
            primary_source_label = "Vaani Mobile APK"
            primary_source_badge_class = "source-mobile"
            source_summary_display = f"{total_mobile_emp_days}d Mobile"
        else:
            primary_source_code = "NONE"
            primary_source_label = "—"
            primary_source_badge_class = "source-none"
            source_summary_display = "—"

        p_info = payroll_map.get(emp_id)
        try:
            history_url = reverse("web:employee-attendance-history", args=[emp_id])
        except Exception:
            history_url = f"/attendance/employee/{emp_id}/"

        row = EmployeePayrollAttendanceRow(
            employee_id=emp_id,
            employee_name=first_r.employee_name,
            username=first_r.username,
            role=first_r.role,
            role_display=first_r.role_display,
            designation=designation,
            primary_branch_name=first_r.primary_branch_name,
            primary_branch_code=first_r.primary_branch_code,
            date_joined=join_date,
            period_start=start_date,
            period_end=end_date,
            month_calendar_days=month_calendar_days,
            evaluated_days=evaluated_days,
            working_days=working_days,
            full_days=full_days,
            active_days=active_days,
            half_days=half_days,
            short_under_half_days=short_under_half_days,
            short_days=short_days,
            missing_checkout_days=missing_checkout_days,
            approved_leaves=approved_leaves,
            holidays=holidays,
            week_offs=week_offs,
            paid_off_days=paid_off_days,
            absent_days=absent_days,
            late_days=late_days,
            total_net_seconds=total_net_seconds,
            total_net_hours=total_net_hours,
            total_break_seconds=total_break_seconds,
            total_break_hours=total_break_hours,
            avg_net_hours=avg_net_hours,
            payable_days=payable_days,
            unpaid_days=unpaid_days,
            payable_pct=payable_pct,
            pending_corrections=pending_corr,
            needs_review=needs_review,
            review_status=review_status,
            review_note=review_note,
            payroll_id=p_info["id"] if p_info else None,
            payroll_amount=p_info["amount"] if p_info else None,
            payroll_deduction=p_info["deduction"] if p_info else None,
            payroll_payment_date=p_info["payment_date"] if p_info else None,
            payroll_status="Paid" if p_info else "Pending",
            first_missing_date=first_missing_date,
            history_url=history_url,
            day_codes=day_codes,
            day_hours=day_hours,
            pc_days=pc_days,
            mobile_days=mobile_days,
            both_days=both_days,
            primary_source_code=primary_source_code,
            primary_source_label=primary_source_label,
            primary_source_badge_class=primary_source_badge_class,
            source_summary_display=source_summary_display,
            pc_device_name=pc_device_name,
            has_pc_attendance=(total_pc_emp_days > 0),
        )
        rows.append(row)

    # Compute source breakdown counts before applying optional source_filter
    all_pc_employees_count = sum(1 for r in rows if (r.pc_days + r.both_days) > 0)
    all_mobile_employees_count = sum(1 for r in rows if (r.mobile_days + r.both_days) > 0)

    src_clean = (source_filter or "").strip().upper()
    if src_clean == "PC":
        rows = [r for r in rows if (r.pc_days + r.both_days) > 0]
    elif src_clean == "MOBILE":
        rows = [r for r in rows if (r.mobile_days + r.both_days) > 0]
    elif src_clean == "BOTH":
        rows = [r for r in rows if r.primary_source_code == "BOTH"]

    if only_needs_review:
        rows = [r for r in rows if r.needs_review]

    # Sort alphabetically by employee name for clean payroll processing
    rows.sort(key=lambda r: (r.employee_name.lower(), r.username.lower()))

    included_emp_ids = {r.employee_id for r in rows}
    filtered_daily_records = [r for r in daily_records if r.employee_id in included_emp_ids]

    totals = {
        "employees_count": len(rows),
        "ready_count": sum(1 for r in rows if not r.needs_review),
        "needs_review_count": sum(1 for r in rows if r.needs_review),
        "paid_count": sum(1 for r in rows if r.payroll_id is not None),
        "total_evaluated_days": sum(r.evaluated_days for r in rows),
        "total_full_days": sum(r.full_days for r in rows),
        "total_active_days": sum(r.active_days for r in rows),
        "total_half_days": sum(r.half_days for r in rows),
        "total_short_under_half_days": sum(r.short_under_half_days for r in rows),
        "total_short_days": sum(r.short_days for r in rows),
        "total_approved_leaves": sum(r.approved_leaves for r in rows),
        "total_holidays": sum(r.holidays for r in rows),
        "total_week_offs": sum(r.week_offs for r in rows),
        "total_paid_off_days": sum(r.paid_off_days for r in rows),
        "total_absent_days": sum(r.absent_days for r in rows),
        "total_missing_checkouts": sum(r.missing_checkout_days for r in rows),
        "total_payable_days": round(sum(r.payable_days for r in rows), 2),
        "total_unpaid_days": round(sum(r.unpaid_days for r in rows), 2),
        "total_net_hours": round(sum(r.total_net_hours for r in rows), 2),
        "total_paid_amount": sum((r.payroll_amount for r in rows if r.payroll_amount is not None), Decimal("0.00")),
        "pc_employees_count": all_pc_employees_count,
        "mobile_employees_count": all_mobile_employees_count,
        "total_pc_days": sum(r.pc_days + r.both_days for r in rows),
        "total_mobile_days": sum(r.mobile_days + r.both_days for r in rows),
    }

    return PayrollAttendanceReport(
        period_label=period_label,
        month_key=month_key,
        start_date=start_date,
        end_date=end_date,
        month_calendar_days=month_calendar_days,
        is_full_month=is_full_month,
        dates=dates,
        rows=rows,
        daily_records=filtered_daily_records,
        totals=totals,
    )
