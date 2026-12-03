from datetime import timedelta
from django.db.models import Count, Q, Sum
from django.utils import timezone
from apps.calls.models import Call, CallRecording
from apps.leads.models import Lead, Counselling, Admission
from apps.followups.models import FollowUp
from apps.performance.models import PointsEntry
from apps.performance.reporting import between, metrics, report_window, trend

COLORS = ['#8b91ff', '#53c9ff', '#53e0b7', '#f287ad', '#e9bf70', '#b694f5', '#50d6d5', '#9ba7bf', '#f59e0b', '#a3e635', '#fb7185', '#22c55e', '#c084fc', '#94a3b8', '#38bdf8']


def status_data(leads):
    # Clear ordering before GROUP BY: name/pk/batch ordering otherwise splits each status.
    counts = dict(leads.order_by().values('status').annotate(n=Count('pk', distinct=True)).values_list('status', 'n'))
    maximum = max(counts.values(), default=0) or 1
    return [dict(key=key, name=label, value=counts.get(key, 0), color=COLORS[i % len(COLORS)],
                 percent=round(counts.get(key, 0) / maximum * 100, 2))
            for i, (key, label) in enumerate(Lead.Status.choices)]


def profile_data(caller, window=None):
    from apps.activity.models import (
        DesktopDailySummary,
        DesktopDevice,
        EmployeeOfficeAssignment,
        WorkSession,
    )
    from apps.web.attendance_services import (
        build_payroll_attendance_report,
        format_seconds_to_hms,
        get_attendance_records,
        parse_month_bounds,
    )
    from apps.web.models import Project, ProjectWorkReport, WorkReport

    if window is None:
        _, window, _ = report_window({})

    window_start_date = timezone.localtime(window.start).date()
    window_end_date = timezone.localtime(window.end - timedelta(microseconds=1)).date()
    now = timezone.now()
    today = timezone.localdate(now)

    calls = between(Call.objects.filter(caller=caller).select_related('lead', 'recording'), 'started_at', window)
    stats = metrics(caller, window)
    sessions = caller.app_sessions.filter(logged_in_at__lt=window.end).filter(
        Q(logged_out_at__gte=window.start) | Q(logged_out_at__isnull=True, last_seen__gte=window.start)
    )
    active = login_seconds = 0
    estimated = False
    for session in sessions:
        end = session.logged_out_at or session.last_seen
        elapsed = max(0, (end - session.logged_in_at).total_seconds())
        overlap = max(0, (min(end, window.end) - max(session.logged_in_at, window.start)).total_seconds())
        login_seconds += overlap
        fraction = overlap / elapsed if elapsed else 0
        active += session.active_seconds * fraction
        estimated = estimated or (0 < fraction < 1 and session.active_seconds > 0)

    leads = caller.assigned_leads.select_related('import_batch', 'service_type').order_by('import_batch_id', '-ai_score', 'name', 'pk')
    # Pie and centre both describe exactly the same filtered set of calls.
    counts = dict(calls.order_by().values('outcome').annotate(n=Count('pk')).values_list('outcome', 'n'))
    choices = list(Call.Outcome.choices) + [('', 'Recorded / no outcome')]
    pipeline = [dict(key=key, name=label, value=counts.get(key, 0), color=COLORS[i % len(COLORS)]) for i, (key, label) in enumerate(choices)]
    left_to_call = caller.assigned_leads.filter(status='PENDING').count()
    hot_leads_count = caller.assigned_leads.filter(
        Q(ai_temperature=Lead.Temperature.HOT) | Q(ai_score__gte=80)
    ).count()

    admissions_verified = Admission.objects.filter(caller=caller).count()
    from apps.performance.services import get_peer_appreciation_summary
    peer_appreciation = get_peer_appreciation_summary(caller.pk)

    all_calls = Call.objects.filter(caller=caller)
    all_points = PointsEntry.objects.filter(caller=caller)

    # Recent recordings with AI insights for direct listening from /team/<id>/
    recent_recordings = list(
        CallRecording.objects.filter(call__caller=caller)
        .select_related('call', 'call__lead')
        .order_by('-call__started_at', '-created_at')[:8]
    )
    total_recordings_all = CallRecording.objects.filter(call__caller=caller).count()
    ai_analyzed_all = CallRecording.objects.filter(
        call__caller=caller,
        transcript_status=CallRecording.TranscriptStatus.COMPLETED,
    ).count()

    # Primary branch, today's verified shift & monthly payroll attendance
    primary_assignment = EmployeeOfficeAssignment.objects.filter(
        user=caller, is_active=True, is_primary=True
    ).select_related('office').first()
    today_att_records = get_attendance_records(
        user=caller,
        start_date=today,
        end_date=today,
        employee_id=caller.pk,
        now=now,
    )
    today_attendance = today_att_records[0] if today_att_records else None
    active_shift = WorkSession.objects.filter(
        user=caller, date=today, status__in=[WorkSession.Status.ACTIVE, WorkSession.Status.PAUSED]
    ).order_by('-started_at').first()

    month_start, month_end, month_key, month_label, month_cal_days = parse_month_bounds(None, today=today)
    payroll_rpt = build_payroll_attendance_report(
        user=caller,
        start_date=month_start,
        end_date=month_end,
        employee_id=caller.pk,
        now=now,
    )
    monthly_payroll_row = payroll_rpt.rows[0] if payroll_rpt.rows else None

    # Desktop PC Tracking summary in window + live online device
    desktop_agg = DesktopDailySummary.objects.filter(
        user=caller,
        date__gte=window_start_date,
        date__lte=window_end_date,
    ).aggregate(
        active_sec=Sum('total_active_seconds'),
        idle_sec=Sum('total_idle_seconds'),
        days_tracked=Count('pk'),
    )
    pc_active_seconds = int(desktop_agg['active_sec'] or 0)
    pc_idle_seconds = int(desktop_agg['idle_sec'] or 0)
    pc_days_tracked = int(desktop_agg['days_tracked'] or 0)
    desktop_online_device = DesktopDevice.objects.filter(
        user=caller,
        is_active=True,
        is_revoked=False,
        last_seen_at__gte=now - timedelta(minutes=5),
    ).order_by('-last_seen_at').first()

    # Work Reports & Projects summary in window (vital for IT, Video Editor, Counselors & Staff)
    work_reports_window = WorkReport.objects.filter(
        employee=caller, date__gte=window_start_date, date__lte=window_end_date
    ).count()
    project_work_reports_window = ProjectWorkReport.objects.filter(
        employee=caller, work_date__gte=window_start_date, work_date__lte=window_end_date
    ).count()
    projects_open = Project.objects.filter(employee=caller).exclude(status__in=['COMPLETED', 'CANCELLED']).count()
    projects_completed = Project.objects.filter(employee=caller, status='COMPLETED').count()

    employee_upgrades = {
        'primary_branch': primary_assignment.office if primary_assignment else None,
        'today_attendance': today_attendance,
        'active_shift': active_shift,
        'monthly_payroll': monthly_payroll_row,
        'month_key': month_key,
        'month_label': month_label,
        'month_calendar_days': month_cal_days,
        'desktop_online_device': desktop_online_device,
        'pc_active_seconds': pc_active_seconds,
        'pc_active_display': format_seconds_to_hms(pc_active_seconds),
        'pc_idle_display': format_seconds_to_hms(pc_idle_seconds),
        'pc_days_tracked': pc_days_tracked,
        'hot_leads_count': hot_leads_count,
        'total_recordings_all': total_recordings_all,
        'ai_analyzed_all': ai_analyzed_all,
        'work_reports_window': work_reports_window,
        'project_work_reports_window': project_work_reports_window,
        'projects_open': projects_open,
        'projects_completed': projects_completed,
        'window_start_str': window_start_date.isoformat(),
        'window_end_str': window_end_date.isoformat(),
    }

    summary = {
        "Today's calls": all_calls.filter(started_at__date=today).count(),
        "Today's incoming calls": all_calls.filter(started_at__date=today, direction=Call.Direction.INBOUND).count(),
        "Today's points": all_points.filter(occurred_at__date=today).aggregate(n=Sum('points'))['n'] or 0,
        "Monthly points": all_points.filter(occurred_at__date__gte=today.replace(day=1), occurred_at__date__lte=today).aggregate(n=Sum('points'))['n'] or 0,
        "Total calls": all_calls.count(),
        "Call recordings": total_recordings_all,
        "Interested leads": caller.assigned_leads.filter(status='INTERESTED').count(),
        "Hot AI leads": hot_leads_count,
        "Follow-ups completed": caller.followups.filter(status='COMPLETED').count(),
        "Overdue follow-ups": caller.followups.filter(status='PENDING', scheduled_at__lt=now).count(),
        "Walk-in / Google Meet sessions": Counselling.objects.filter(caller=caller, counselling_type__in=['WALK_IN', 'GOOGLE_MEET']).count(),
        "Successful admissions": admissions_verified,
    }
    recent_activity = [
        ('Recent calls', all_calls.select_related('lead', 'recording').order_by('-started_at')[:10]),
        ('Recent follow-ups', FollowUp.objects.filter(caller=caller).select_related('lead').order_by('-scheduled_at')[:10]),
        ('Recent counselling', Counselling.objects.filter(caller=caller).select_related('lead').order_by('-conducted_at')[:10]),
        ('Recent admissions', Admission.objects.filter(caller=caller).select_related('lead').order_by('-created_at')[:10]),
    ]
    return dict(
        employee_summary=summary,
        employee_upgrades=employee_upgrades,
        recent_recordings=recent_recordings,
        recent_employee_activity=recent_activity,
        stats=stats,
        peer_appreciation=peer_appreciation,
        total_duration=calls.aggregate(n=Sum('duration_seconds'))['n'] or 0,
        average_duration=stats['avg_duration'],
        app_active_seconds=active,
        login_seconds=login_seconds,
        session_count=sessions.count(),
        active_estimated=estimated,
        latest_session=caller.app_sessions.order_by('-logged_in_at').first(),
        last_call=calls.order_by('-started_at').first(),
        pending_followups=caller.followups.filter(status='PENDING', scheduled_at__gte=window.start, scheduled_at__lt=window.end).count(),
        left_to_call=left_to_call,
        admissions_verified=admissions_verified,
        profile_leads=leads,
        lead_pipeline=status_data(leads),
        pipeline=pipeline,
        pie_total=sum(item['value'] for item in pipeline),
        profile_chart={'pipeline': pipeline, 'trend': trend(caller, window)},
        ledger=between(PointsEntry.objects.filter(caller=caller).select_related('lead', 'recorded_by'), 'occurred_at', window),
    )
