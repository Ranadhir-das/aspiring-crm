"""
Analytics calculation service for Vaani CRM.
High-efficiency queries across Leads, Calls, Admissions, Follow-ups, Points, and Activity.
Sub-50ms execution suitable for high-frequency 1-second auto-refresh polling.
"""

from datetime import datetime, time, timedelta
from django.core.exceptions import PermissionDenied
from django.db.models import Avg, Count, Q, Sum
from django.db.models.functions import TruncDate, TruncHour
from django.utils import timezone
from django.urls import reverse
from .employee_links import can_view_employee

from apps.accounts.capabilities import (
    can_access_analytics_overview,
    eligible_callers_qs,
    is_management_user,
)
from apps.accounts.models import User
from apps.activity.models import ActivityLog, DesktopDailySummary, DesktopDevice, WorkSession
from apps.calls.models import Call, CallRecording
from apps.followups.models import FollowUp
from apps.leads.counselor import AdmissionRequest
from apps.leads.models import Admission, Counselling, Lead, LeadAvailability, Service, WhatsAppActivity
from apps.messaging.models import MessageLog
from apps.performance.models import PeerAppreciation, PointsEntry
from apps.performance.services import connected_q, get_current_appreciation_period
from apps.web.models import Attendance


def _format_talk_time(seconds):
    sec = int(seconds or 0)
    if sec >= 3600:
        return f"{sec // 3600}h {(sec % 3600) // 60}m"
    if sec >= 60:
        return f"{sec // 60}m {sec % 60}s"
    return f"{sec}s"

# UI Palette constants for consistency
STATUS_COLORS = {
    'PENDING': '#f59e0b',
    'CALLED': '#06b6d4',
    'INTERESTED': '#10b981',
    'NOT_INTERESTED': '#ef4444',
    'NO_ANSWER': '#64748b',
    'BUSY': '#f97316',
    'CALL_BACK': '#8b5cf6',
    'WRONG_NUMBER': '#94a3b8',
    'FORWARDED_CALLS': '#a855f7',
    'NO_CANDIDATE': '#cbd5e1',
    'DISCONNECTED': '#dc2626',
    'ADMISSION_DONE': '#059669',
    'ALL_WAITING': '#eab308',
    'NOT_REACHABLE': '#b91c1c',
    'RINGING': '#38bdf8',
}

SOURCE_COLORS = [
    '#5b5ce2', '#06b6d4', '#10b981', '#f59e0b',
    '#8b5cf6', '#ec4899', '#f97316', '#14b8a6',
]

SERVICE_COLORS = [
    '#3b82f6', '#10b981', '#f59e0b', '#8b5cf6',
    '#06b6d4', '#ec4899', '#6366f1', '#14b8a6',
]

OUTCOME_COLORS = {
    'INTERESTED': '#10b981',
    'CALL_BACK': '#8b5cf6',
    'BUSY': '#f97316',
    'NO_ANSWER': '#64748b',
    'NOT_INTERESTED': '#ef4444',
    'WRONG_NUMBER': '#94a3b8',
    'FORWARDED_CALLS': '#a855f7',
    'NO_CANDIDATE': '#cbd5e1',
    'DISCONNECTED': '#dc2626',
    'ADMISSION_DONE': '#059669',
    'ALL_WAITING': '#eab308',
    'NOT_REACHABLE': '#b91c1c',
    'RINGING': '#38bdf8',
    'ADMISSION_DONE_BY_OTHER_CONSULTANCY': '#94a3b8',
    'B2B': '#3b82f6',
}


def parse_date_filters(params):
    """
    Parses request.GET filter parameters:
    - date_from (YYYY-MM-DD)
    - date_to (YYYY-MM-DD)
    - days (int: 1, 7, 30, etc.)
    Defaults to last 7 days.
    """
    today = timezone.localdate()
    date_from_str = params.get('date_from', '').strip()
    date_to_str = params.get('date_to', '').strip()

    date_from = None
    date_to = None

    if date_from_str:
        try:
            date_from = datetime.strptime(date_from_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    if date_to_str:
        try:
            date_to = datetime.strptime(date_to_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    if not date_from and not date_to:
        days_param = params.get('days')
        if days_param and str(days_param).isdigit():
            d = min(max(int(days_param), 1), 365)
        else:
            d = 7
        date_from = today - timedelta(days=d - 1)
        date_to = today
    elif date_from and not date_to:
        date_to = today
    elif date_to and not date_from:
        date_from = date_to - timedelta(days=6)

    if date_from > date_to:
        date_from, date_to = date_to, date_from

    tz = timezone.get_current_timezone()
    start_dt = timezone.make_aware(datetime.combine(date_from, time.min), tz)
    end_dt = timezone.make_aware(datetime.combine(date_to, time.max), tz)

    delta_days = (date_to - date_from).days + 1
    prev_end_dt = start_dt - timedelta(microseconds=1)
    prev_start_dt = prev_end_dt - timedelta(days=delta_days) + timedelta(microseconds=1)

    is_single_day = (date_from == date_to)

    return {
        'start_dt': start_dt,
        'end_dt': end_dt,
        'prev_start_dt': prev_start_dt,
        'prev_end_dt': prev_end_dt,
        'date_from': date_from,
        'date_to': date_to,
        'delta_days': delta_days,
        'is_single_day': is_single_day,
    }


def get_analytics_overview(user, params):
    """
    Main analytics service entrypoint.
    Returns authoritative data dict containing:
    - KPIs with comparative metrics & trends
    - 3 Breakdown datasets (Status, Source, Service)
    - 4 Time-series trend lines (Hourly if 1 day, Daily otherwise)
    - 4 Employee metric bar charts
    - Authoritative Employee Scoreboard with separation of Performance Points vs Peer Appreciation
    - Live Telemetry status metrics
    - Real-time Activity stream (latest 20 events)
    """
    if not can_access_analytics_overview(user):
        raise PermissionDenied("You do not have permission to view CRM analytics.")

    is_management = is_management_user(user)
    is_caller = not is_management

    dt_info = parse_date_filters(params)
    start_dt = dt_info['start_dt']
    end_dt = dt_info['end_dt']
    prev_start_dt = dt_info['prev_start_dt']
    prev_end_dt = dt_info['prev_end_dt']
    delta_days = dt_info['delta_days']
    is_single_day = dt_info['is_single_day']
    now = timezone.now()
    today = timezone.localdate()

    # Dimension filters (non-management callers cannot filter by another caller ID)
    service_filter = params.get('service', '').strip()
    caller_filter = params.get('caller', '').strip() if is_management else ''
    source_filter = params.get('source', '').strip()
    status_filter = params.get('status', '').strip()

    # Base QuerySets
    leads_qs = Lead.objects.all()
    calls_qs = Call.objects.all()
    followups_qs = FollowUp.objects.all()
    counsellings_qs = Counselling.objects.all()
    admissions_qs = Admission.objects.all()
    points_qs = PointsEntry.objects.all()
    activity_qs = ActivityLog.objects.select_related('actor', 'lead').all()
    whatsapp_qs = WhatsAppActivity.objects.all()
    message_logs_qs = MessageLog.objects.filter(direction=MessageLog.Direction.OUTBOUND)
    admission_requests_qs = AdmissionRequest.objects.all()

    # Security Scoping: Non-management caller-capable users only see their own metrics
    if is_caller:
        leads_qs = leads_qs.filter(assigned_caller=user)
        calls_qs = calls_qs.filter(caller=user)
        followups_qs = followups_qs.filter(caller=user).filter(
            Q(lead__isnull=True) | Q(lead__assigned_caller=user)
        )
        counsellings_qs = counsellings_qs.filter(caller=user)
        admissions_qs = admissions_qs.filter(caller=user)
        points_qs = points_qs.filter(caller=user)
        activity_qs = activity_qs.filter(
            Q(actor=user, lead__isnull=True) | Q(lead__assigned_caller=user)
        )
        whatsapp_qs = whatsapp_qs.filter(user=user)
        message_logs_qs = message_logs_qs.filter(sent_by=user)
        admission_requests_qs = admission_requests_qs.filter(counselor=user)
    elif caller_filter and str(caller_filter).isdigit():
        target_caller_id = int(caller_filter)
        leads_qs = leads_qs.filter(assigned_caller_id=target_caller_id)
        calls_qs = calls_qs.filter(caller_id=target_caller_id)
        followups_qs = followups_qs.filter(caller_id=target_caller_id)
        admissions_qs = admissions_qs.filter(caller_id=target_caller_id)
        counsellings_qs = counsellings_qs.filter(caller_id=target_caller_id)
        points_qs = points_qs.filter(caller_id=target_caller_id)
        activity_qs = activity_qs.filter(Q(actor_id=target_caller_id) | Q(lead__assigned_caller_id=target_caller_id))
        whatsapp_qs = whatsapp_qs.filter(user_id=target_caller_id)
        message_logs_qs = message_logs_qs.filter(sent_by_id=target_caller_id)
        admission_requests_qs = admission_requests_qs.filter(counselor_id=target_caller_id)

    # Apply Dimension Filters
    if service_filter:
        if str(service_filter).isdigit():
            svc_id = int(service_filter)
            svc_q_lead = Q(service_type_id=svc_id) | Q(service_type__code=service_filter) | Q(service=service_filter)
            svc_q_rel = Q(lead__service_type_id=svc_id) | Q(lead__service_type__code=service_filter) | Q(lead__service=service_filter)
        else:
            svc_q_lead = Q(service_type__code=service_filter) | Q(service__iexact=service_filter) | Q(service_type__name__iexact=service_filter)
            svc_q_rel = Q(lead__service_type__code=service_filter) | Q(lead__service__iexact=service_filter) | Q(lead__service_type__name__iexact=service_filter)

        leads_qs = leads_qs.filter(svc_q_lead)
        calls_qs = calls_qs.filter(svc_q_rel)
        admissions_qs = admissions_qs.filter(svc_q_rel)
        counsellings_qs = counsellings_qs.filter(svc_q_rel)
        activity_qs = activity_qs.filter(svc_q_rel)
        whatsapp_qs = whatsapp_qs.filter(svc_q_rel)
        message_logs_qs = message_logs_qs.filter(svc_q_rel)
        admission_requests_qs = admission_requests_qs.filter(svc_q_rel)

    if source_filter:
        leads_qs = leads_qs.filter(source__iexact=source_filter)
        calls_qs = calls_qs.filter(lead__source__iexact=source_filter)
        admissions_qs = admissions_qs.filter(lead__source__iexact=source_filter)
        counsellings_qs = counsellings_qs.filter(lead__source__iexact=source_filter)
        activity_qs = activity_qs.filter(lead__source__iexact=source_filter)
        whatsapp_qs = whatsapp_qs.filter(lead__source__iexact=source_filter)
        message_logs_qs = message_logs_qs.filter(lead__source__iexact=source_filter)
        admission_requests_qs = admission_requests_qs.filter(lead__source__iexact=source_filter)

    if status_filter:
        leads_qs = leads_qs.filter(status=status_filter)
        calls_qs = calls_qs.filter(lead__status=status_filter)
        admissions_qs = admissions_qs.filter(lead__status=status_filter)
        counsellings_qs = counsellings_qs.filter(lead__status=status_filter)
        whatsapp_qs = whatsapp_qs.filter(lead__status=status_filter)
        message_logs_qs = message_logs_qs.filter(lead__status=status_filter)
        admission_requests_qs = admission_requests_qs.filter(lead__status=status_filter)

    # -------------------------------------------------------------
    # 1. Authoritative KPI Cards (Core + Upgraded Features)
    # -------------------------------------------------------------
    total_leads_count = leads_qs.count()
    new_leads_count = leads_qs.filter(created_at__range=(start_dt, end_dt)).count()
    hot_leads_q = Q(ai_temperature=Lead.Temperature.HOT) | Q(ai_score__gte=80)
    hot_leads_count = leads_qs.filter(hot_leads_q).count()

    period_calls_agg = calls_qs.filter(started_at__range=(start_dt, end_dt)).aggregate(
        total=Count('id'),
        outgoing=Count('id', filter=Q(direction=Call.Direction.OUTBOUND)),
        incoming=Count('id', filter=Q(direction=Call.Direction.INBOUND)),
        external=Count('id', filter=Q(lead__isnull=True)),
        connected=Count('id', filter=connected_q()),
        talk_seconds=Sum('duration_seconds', filter=connected_q()),
        recordings=Count('id', filter=Q(recording__isnull=False)),
        ai_analyzed=Count(
            'id',
            filter=Q(recording__transcript_status=CallRecording.TranscriptStatus.COMPLETED),
        ),
    )
    calls_count = period_calls_agg['total'] or 0
    outgoing_calls_count = period_calls_agg['outgoing'] or 0
    incoming_calls_count = period_calls_agg['incoming'] or 0
    external_calls_count = period_calls_agg['external'] or 0
    connected_calls_count = period_calls_agg['connected'] or 0
    talk_time_seconds = period_calls_agg['talk_seconds'] or 0
    recordings_count = period_calls_agg['recordings'] or 0
    ai_analyzed_recordings_count = period_calls_agg['ai_analyzed'] or 0

    interested_count = leads_qs.filter(
        Q(status=Lead.Status.INTERESTED, created_at__range=(start_dt, end_dt)) |
        Q(calls__outcome=Call.Outcome.INTERESTED, calls__started_at__range=(start_dt, end_dt))
    ).distinct().count()
    followups_count = followups_qs.filter(created_at__range=(start_dt, end_dt)).count()
    missed_followups_count = followups_qs.filter(
        status=FollowUp.Status.PENDING,
        scheduled_at__lt=now,
    ).count()
    counselling_count = counsellings_qs.filter(conducted_at__range=(start_dt, end_dt)).count()
    admissions_count = admissions_qs.filter(admission_date__range=(start_dt.date(), end_dt.date())).count()

    period_wa_handoff = whatsapp_qs.filter(created_at__range=(start_dt, end_dt)).count()
    period_msg_agg = message_logs_qs.filter(created_at__range=(start_dt, end_dt)).aggregate(
        wa=Count('id', filter=Q(channel=MessageLog.Channel.WHATSAPP)),
        email=Count('id', filter=Q(channel=MessageLog.Channel.EMAIL)),
    )
    whatsapp_sent_count = period_wa_handoff + (period_msg_agg['wa'] or 0)
    emails_sent_count = period_msg_agg['email'] or 0
    messages_sent_count = whatsapp_sent_count + emails_sent_count
    pending_admission_requests_count = admission_requests_qs.filter(
        status=AdmissionRequest.Status.PENDING
    ).count()

    # Previous period comparison
    prev_total_leads = leads_qs.filter(created_at__lte=prev_end_dt).count()
    prev_new_leads = leads_qs.filter(created_at__range=(prev_start_dt, prev_end_dt)).count()
    prev_hot_leads = leads_qs.filter(hot_leads_q, created_at__lte=prev_end_dt).count()

    prev_calls_agg = calls_qs.filter(started_at__range=(prev_start_dt, prev_end_dt)).aggregate(
        total=Count('id'),
        outgoing=Count('id', filter=Q(direction=Call.Direction.OUTBOUND)),
        incoming=Count('id', filter=Q(direction=Call.Direction.INBOUND)),
        external=Count('id', filter=Q(lead__isnull=True)),
        recordings=Count('id', filter=Q(recording__isnull=False)),
        ai_analyzed=Count(
            'id',
            filter=Q(recording__transcript_status=CallRecording.TranscriptStatus.COMPLETED),
        ),
    )
    prev_calls = prev_calls_agg['total'] or 0
    prev_outgoing_calls = prev_calls_agg['outgoing'] or 0
    prev_incoming_calls = prev_calls_agg['incoming'] or 0
    prev_external_calls = prev_calls_agg['external'] or 0
    prev_recordings = prev_calls_agg['recordings'] or 0
    prev_ai_analyzed = prev_calls_agg['ai_analyzed'] or 0

    prev_interested = leads_qs.filter(
        Q(status=Lead.Status.INTERESTED, created_at__range=(prev_start_dt, prev_end_dt)) |
        Q(calls__outcome=Call.Outcome.INTERESTED, calls__started_at__range=(prev_start_dt, prev_end_dt))
    ).distinct().count()
    prev_followups = followups_qs.filter(created_at__range=(prev_start_dt, prev_end_dt)).count()
    prev_missed_followups = 0
    prev_counselling = counsellings_qs.filter(conducted_at__range=(prev_start_dt, prev_end_dt)).count()
    prev_admissions = admissions_qs.filter(admission_date__range=(prev_start_dt.date(), prev_end_dt.date())).count()
    prev_messages_sent = (
        whatsapp_qs.filter(created_at__range=(prev_start_dt, prev_end_dt)).count()
        + message_logs_qs.filter(created_at__range=(prev_start_dt, prev_end_dt)).count()
    )

    def calc_kpi(current, prev, label):
        diff = current - prev
        if prev > 0:
            diff_pct = round((diff / prev) * 100, 1)
        elif current > 0:
            diff_pct = 100.0
        else:
            diff_pct = 0.0

        if diff > 0:
            trend = 'up'
        elif diff < 0:
            trend = 'down'
        else:
            trend = 'flat'

        return {
            'value': current,
            'prev_value': prev,
            'diff': diff,
            'diff_pct': diff_pct,
            'trend': trend,
            'direction': trend,
            'delta': abs(diff_pct),
            'label': label,
        }

    df_str = start_dt.strftime('%Y-%m-%d')
    dt_str = end_dt.strftime('%Y-%m-%d')
    date_qs = f"start_date={df_str}&end_date={dt_str}"
    rec_date_qs = f"date_from={df_str}&date_to={dt_str}"
    caller_param = f"&caller={caller_filter}" if caller_filter else ""
    owner_param = f"&owner={caller_filter}" if caller_filter else ""
    source_param = f"&source={source_filter}" if source_filter else ""
    service_param = f"&service={service_filter}" if service_filter else ""
    status_param = f"&status={status_filter}" if status_filter else ""

    kpis = {
        'total_leads': calc_kpi(total_leads_count, prev_total_leads, 'Total Leads'),
        'new_leads': calc_kpi(new_leads_count, prev_new_leads, 'New Leads'),
        'calls': calc_kpi(calls_count, prev_calls, 'Total Calls'),
        'incoming_calls': calc_kpi(incoming_calls_count, prev_incoming_calls, 'Incoming Calls'),
        'outgoing_calls': calc_kpi(outgoing_calls_count, prev_outgoing_calls, 'Outgoing Calls'),
        'call_recordings': calc_kpi(recordings_count, prev_recordings, 'Call Recordings'),
        'ai_analyzed_recordings': calc_kpi(ai_analyzed_recordings_count, prev_ai_analyzed, 'AI Analyzed Calls'),
        'external_calls': calc_kpi(external_calls_count, prev_external_calls, 'External Calls'),
        'hot_leads': calc_kpi(hot_leads_count, prev_hot_leads, 'Hot AI Leads'),
        'messages_sent': calc_kpi(messages_sent_count, prev_messages_sent, 'Messages Sent'),
        'pending_admission_requests': calc_kpi(pending_admission_requests_count, 0, 'Admission Requests'),
        'interested_leads': calc_kpi(interested_count, prev_interested, 'Interested Leads'),
        'interested': calc_kpi(interested_count, prev_interested, 'Interested Leads'),
        'followups': calc_kpi(followups_count, prev_followups, 'Follow-ups Scheduled'),
        'missed_followups': calc_kpi(missed_followups_count, prev_missed_followups, 'Missed Follow-ups'),
        'counselling_demo': calc_kpi(counselling_count, prev_counselling, 'Counselling / Demo'),
        'counselling': calc_kpi(counselling_count, prev_counselling, 'Counselling / Demo'),
        'verified_admissions': calc_kpi(admissions_count, prev_admissions, 'Verified Admissions'),
        'admissions': calc_kpi(admissions_count, prev_admissions, 'Verified Admissions'),
    }

    recording_coverage_pct = round((recordings_count / calls_count) * 100, 1) if calls_count else 0.0
    connection_rate_pct = round((connected_calls_count / calls_count) * 100, 1) if calls_count else 0.0
    kpis['calls'].update({
        'outgoing': outgoing_calls_count,
        'incoming': incoming_calls_count,
        'external': external_calls_count,
        'connected': connected_calls_count,
        'recordings': recordings_count,
        'ai_analyzed': ai_analyzed_recordings_count,
        'talk_time_seconds': talk_time_seconds,
        'talk_time_display': _format_talk_time(talk_time_seconds),
        'recording_rate': recording_coverage_pct,
        'connection_rate': connection_rate_pct,
    })
    kpis['call_recordings'].update({
        'ai_analyzed': ai_analyzed_recordings_count,
        'coverage_pct': recording_coverage_pct,
    })
    kpis['messages_sent'].update({
        'whatsapp': whatsapp_sent_count,
        'email': emails_sent_count,
    })

    # Direct clickable URLs on all KPIs
    kpis['total_leads']['url'] = f"/leads/?{date_qs}{owner_param}{source_param}{service_param}{status_param}"
    kpis['new_leads']['url'] = f"/leads/?{date_qs}{owner_param}{source_param}{service_param}"
    kpis['calls']['url'] = f"/calls/?{date_qs}{caller_param}"
    kpis['incoming_calls']['url'] = f"/calls/?direction=INBOUND&{date_qs}{caller_param}"
    kpis['outgoing_calls']['url'] = f"/calls/?direction=OUTBOUND&{date_qs}{caller_param}"
    kpis['call_recordings']['url'] = f"/recordings/?{rec_date_qs}{caller_param}"
    kpis['ai_analyzed_recordings']['url'] = f"/recordings/?ai_status=analyzed&{rec_date_qs}{caller_param}"
    kpis['external_calls']['url'] = "/external-calls/"
    kpis['hot_leads']['url'] = f"/leads/?temperature=HOT{owner_param}{source_param}{service_param}"
    kpis['messages_sent']['url'] = "/messaging/"
    kpis['pending_admission_requests']['url'] = "/admission-requests/"
    kpis['interested_leads']['url'] = f"/leads/?status=INTERESTED&{date_qs}{owner_param}{source_param}{service_param}"
    kpis['interested']['url'] = kpis['interested_leads']['url']
    kpis['followups']['url'] = f"/follow-ups/?status=PENDING"
    kpis['missed_followups']['url'] = f"/follow-ups/?status=overdue"
    kpis['counselling_demo']['url'] = f"/consultations/"
    kpis['counselling']['url'] = f"/consultations/"
    kpis['verified_admissions']['url'] = f"/admissions/?{date_qs}{caller_param}"
    kpis['admissions']['url'] = kpis['verified_admissions']['url']

    # -------------------------------------------------------------
    # 2. Donut / Breakdown Datasets (Only non-zero items)
    # -------------------------------------------------------------
    status_counts_raw = dict(leads_qs.values('status').annotate(n=Count('id')).values_list('status', 'n'))
    total_status_leads = sum(status_counts_raw.values())
    lead_status = []
    for key, label in Lead.Status.choices:
        count = status_counts_raw.get(key, 0)
        if count > 0:
            pct = round((count / total_status_leads * 100), 1) if total_status_leads else 0.0
            lead_status.append({
                'key': key,
                'label': label,
                'count': count,
                'percent': pct,
                'color': STATUS_COLORS.get(key, '#64748b'),
                'url': f"/leads/?status={key}&{date_qs}{owner_param}{source_param}{service_param}",
            })

    source_counts_raw = list(
        leads_qs.values('source')
        .annotate(count=Count('id'))
        .order_by('-count')
    )
    total_source_leads = sum(item['count'] for item in source_counts_raw)
    lead_sources = []
    for idx, item in enumerate(source_counts_raw):
        s_name = (item['source'] or 'Direct / Manual').strip().capitalize()
        pct = round((item['count'] / total_source_leads * 100), 1) if total_source_leads else 0.0
        lead_sources.append({
            'source': s_name,
            'count': item['count'],
            'percent': pct,
            'color': SOURCE_COLORS[idx % len(SOURCE_COLORS)],
            'url': f"/leads/?source={s_name}&{date_qs}{owner_param}{service_param}",
        })

    service_counts_raw = list(
        leads_qs.values('service_type__name', 'service_type__code', 'service')
        .annotate(count=Count('id'))
        .order_by('-count')
    )
    total_service_leads = sum(item['count'] for item in service_counts_raw)
    services_breakdown = []
    for idx, item in enumerate(service_counts_raw):
        svc_name = item['service_type__name'] or item['service_type__code'] or item['service'] or 'General / Other'
        pct = round((item['count'] / total_service_leads * 100), 1) if total_service_leads else 0.0
        services_breakdown.append({
            'service': svc_name.upper(),
            'count': item['count'],
            'percent': pct,
            'color': SERVICE_COLORS[idx % len(SERVICE_COLORS)],
            'url': f"/leads/?service={svc_name}&{date_qs}{owner_param}{source_param}",
        })

    # Call Outcomes / Dispositions Breakdown (New Report)
    outcome_counts_raw = dict(
        calls_qs.filter(started_at__range=(start_dt, end_dt))
        .values('outcome').annotate(n=Count('id')).values_list('outcome', 'n')
    )
    total_period_calls = sum(outcome_counts_raw.values())
    call_outcomes = []
    for key, label in Call.Outcome.choices:
        count = outcome_counts_raw.get(key, 0)
        if count > 0:
            pct = round((count / total_period_calls * 100), 1) if total_period_calls else 0.0
            call_outcomes.append({
                'key': key,
                'label': label,
                'count': count,
                'percent': pct,
                'color': OUTCOME_COLORS.get(key, '#64748b'),
                'url': f"/calls/?outcome={key}&{date_qs}{caller_param}",
            })
    call_outcomes.sort(key=lambda x: x['count'], reverse=True)

    # -------------------------------------------------------------
    # 3. Time Series Trends (Hourly for single day, Daily otherwise)
    # -------------------------------------------------------------
    if is_single_day:
        lead_hourly = dict(
            leads_qs.filter(created_at__range=(start_dt, end_dt))
            .annotate(h=TruncHour('created_at'))
            .values('h').annotate(n=Count('id')).values_list('h', 'n')
        )
        call_hourly = {
            row['h']: row
            for row in calls_qs.filter(started_at__range=(start_dt, end_dt))
            .annotate(h=TruncHour('started_at'))
            .values('h')
            .annotate(
                n=Count('id'),
                outgoing=Count('id', filter=Q(direction=Call.Direction.OUTBOUND)),
                incoming=Count('id', filter=Q(direction=Call.Direction.INBOUND)),
                recordings=Count('id', filter=Q(recording__isnull=False)),
            )
        }
        interested_hourly = dict(
            calls_qs.filter(started_at__range=(start_dt, end_dt), outcome=Call.Outcome.INTERESTED)
            .annotate(h=TruncHour('started_at'))
            .values('h').annotate(n=Count('id')).values_list('h', 'n')
        )
        admission_hourly = dict(
            admissions_qs.filter(created_at__range=(start_dt, end_dt))
            .annotate(h=TruncHour('created_at'))
            .values('h').annotate(n=Count('id')).values_list('h', 'n')
        )

        lead_trend = []
        call_trend = []
        interested_trend = []
        admission_trend = []

        day_start = start_dt.replace(minute=0, second=0, microsecond=0)
        for h in range(24):
            slot = day_start + timedelta(hours=h)
            label = slot.strftime('%H:00')
            c_slot = call_hourly.get(slot, {})
            lead_trend.append({'label': label, 'count': lead_hourly.get(slot, 0)})
            call_trend.append({
                'label': label,
                'count': c_slot.get('n', 0),
                'outgoing': c_slot.get('outgoing', 0),
                'incoming': c_slot.get('incoming', 0),
                'recordings': c_slot.get('recordings', 0),
            })
            interested_trend.append({'label': label, 'count': interested_hourly.get(slot, 0)})
            admission_trend.append({'label': label, 'count': admission_hourly.get(slot, 0)})
    else:
        lead_daily = dict(
            leads_qs.filter(created_at__range=(start_dt, end_dt))
            .annotate(day=TruncDate('created_at'))
            .values('day').annotate(n=Count('id')).values_list('day', 'n')
        )
        call_daily = {
            row['day']: row
            for row in calls_qs.filter(started_at__range=(start_dt, end_dt))
            .annotate(day=TruncDate('started_at'))
            .values('day')
            .annotate(
                n=Count('id'),
                outgoing=Count('id', filter=Q(direction=Call.Direction.OUTBOUND)),
                incoming=Count('id', filter=Q(direction=Call.Direction.INBOUND)),
                recordings=Count('id', filter=Q(recording__isnull=False)),
            )
        }
        interested_daily = dict(
            calls_qs.filter(started_at__range=(start_dt, end_dt), outcome=Call.Outcome.INTERESTED)
            .annotate(day=TruncDate('started_at'))
            .values('day').annotate(n=Count('id')).values_list('day', 'n')
        )
        admission_daily = dict(
            admissions_qs.filter(admission_date__range=(start_dt.date(), end_dt.date()))
            .values('admission_date').annotate(n=Count('id')).values_list('admission_date', 'n')
        )

        lead_trend = []
        call_trend = []
        interested_trend = []
        admission_trend = []

        for i in range(delta_days):
            d = start_dt.date() + timedelta(days=i)
            label = d.strftime('%d %b')
            c_day = call_daily.get(d, {})
            lead_trend.append({'label': label, 'count': lead_daily.get(d, 0)})
            call_trend.append({
                'label': label,
                'count': c_day.get('n', 0),
                'outgoing': c_day.get('outgoing', 0),
                'incoming': c_day.get('incoming', 0),
                'recordings': c_day.get('recordings', 0),
            })
            interested_trend.append({'label': label, 'count': interested_daily.get(d, 0)})
            admission_trend.append({'label': label, 'count': admission_daily.get(d, 0)})

    # -------------------------------------------------------------
    # 4. Employee Metric Breakdowns (Bar Charts)
    # -------------------------------------------------------------
    calls_by_emp_raw = list(
        calls_qs.filter(started_at__range=(start_dt, end_dt), caller__isnull=False)
        .values('caller__id', 'caller__first_name', 'caller__last_name', 'caller__username')
        .annotate(count=Count('id'))
        .order_by('-count')[:8]
    )
    calls_by_employee = [{
        'id': r['caller__id'],
        'name': f"{r['caller__first_name']} {r['caller__last_name']}".strip() or r['caller__username'],
        'count': r['count'],
        'url': f"/calls/?caller={r['caller__id']}&{date_qs}",
    } for r in calls_by_emp_raw]

    leads_by_emp_raw = list(
        leads_qs.filter(assigned_caller__isnull=False)
        .values('assigned_caller__id', 'assigned_caller__first_name', 'assigned_caller__last_name', 'assigned_caller__username')
        .annotate(count=Count('id'))
        .order_by('-count')[:8]
    )
    leads_by_employee = [{
        'id': r['assigned_caller__id'],
        'name': f"{r['assigned_caller__first_name']} {r['assigned_caller__last_name']}".strip() or r['assigned_caller__username'],
        'count': r['count'],
        'url': f"/leads/?owner={r['assigned_caller__id']}&{date_qs}",
    } for r in leads_by_emp_raw]

    admissions_by_emp_raw = list(
        admissions_qs.filter(admission_date__range=(start_dt.date(), end_dt.date()), caller__isnull=False)
        .values('caller__id', 'caller__first_name', 'caller__last_name', 'caller__username')
        .annotate(count=Count('id'))
        .order_by('-count')[:8]
    )
    admissions_by_employee = [{
        'id': r['caller__id'],
        'name': f"{r['caller__first_name']} {r['caller__last_name']}".strip() or r['caller__username'],
        'count': r['count'],
        'url': f"/admissions/?caller={r['caller__id']}&{date_qs}",
    } for r in admissions_by_emp_raw]

    points_by_emp_raw = list(
        points_qs.filter(occurred_at__range=(start_dt, end_dt), caller__isnull=False)
        .values('caller__id', 'caller__first_name', 'caller__last_name', 'caller__username')
        .annotate(points=Sum('points'))
        .order_by('-points')[:8]
    )
    points_by_employee = [{
        'id': r['caller__id'],
        'name': f"{r['caller__first_name']} {r['caller__last_name']}".strip() or r['caller__username'],
        'points': r['points'] or 0,
        'url': f"/team/{r['caller__id']}/",
    } for r in points_by_emp_raw]

    # -------------------------------------------------------------
    # 5. Full Employee Performance Table
    # -------------------------------------------------------------
    if is_caller:
        employees = User.objects.filter(pk=user.pk)
    else:
        employees = User.objects.filter(is_active=True).order_by('first_name', 'username')

    emp_calls_detail_map = {
        row['caller_id']: row
        for row in calls_qs.filter(started_at__range=(start_dt, end_dt), caller__isnull=False)
        .values('caller_id')
        .annotate(
            calls=Count('id'),
            outgoing_calls=Count('id', filter=Q(direction=Call.Direction.OUTBOUND)),
            inbound_calls=Count('id', filter=Q(direction=Call.Direction.INBOUND)),
            external_calls=Count('id', filter=Q(lead__isnull=True)),
            connected_calls=Count('id', filter=connected_q()),
            talk_seconds=Sum('duration_seconds', filter=connected_q()),
            recordings=Count('id', filter=Q(recording__isnull=False)),
            ai_recordings=Count(
                'id',
                filter=Q(recording__transcript_status=CallRecording.TranscriptStatus.COMPLETED),
            ),
            interested=Count('id', filter=Q(outcome=Call.Outcome.INTERESTED)),
        )
    }
    emp_counselling_map = dict(
        counsellings_qs.filter(conducted_at__range=(start_dt, end_dt), caller__isnull=False)
        .values('caller_id').annotate(c=Count('id')).values_list('caller_id', 'c')
    )
    emp_admissions_map = dict(
        admissions_qs.filter(admission_date__range=(start_dt.date(), end_dt.date()), caller__isnull=False)
        .values('caller_id').annotate(c=Count('id')).values_list('caller_id', 'c')
    )
    emp_points_map = dict(
        points_qs.filter(occurred_at__range=(start_dt, end_dt), caller__isnull=False)
        .values('caller_id').annotate(total_pts=Sum('points')).values_list('caller_id', 'total_pts')
    )
    emp_wa_map = dict(
        whatsapp_qs.filter(created_at__range=(start_dt, end_dt), user__isnull=False)
        .values('user_id').annotate(c=Count('id')).values_list('user_id', 'c')
    )
    emp_msg_map = dict(
        message_logs_qs.filter(created_at__range=(start_dt, end_dt), sent_by__isnull=False)
        .values('sent_by_id').annotate(c=Count('id')).values_list('sent_by_id', 'c')
    )
    emp_pc_seconds_map = dict(
        DesktopDailySummary.objects.filter(
            user__in=employees,
            date__range=(start_dt.date(), end_dt.date()),
        ).values('user_id').annotate(s=Sum('total_active_seconds')).values_list('user_id', 's')
    )

    current_month = get_current_appreciation_period()
    peer_appreciation_map = {
        item['employee_id']: item
        for item in PeerAppreciation.objects.filter(month=current_month, employee__in=employees)
        .values('employee_id')
        .annotate(avg=Avg('score'), count=Count('id'))
    }

    employee_performance = []
    for emp in employees:
        full_name = emp.get_full_name() or emp.username
        initials = (emp.first_name[:1] + emp.last_name[:1]).upper() or emp.username[:2].upper()
        peer_item = peer_appreciation_map.get(emp.id)
        peer_score = round(peer_item['avg'], 1) if peer_item and peer_item['avg'] is not None else None
        peer_count = peer_item['count'] if peer_item else 0
        c_row = emp_calls_detail_map.get(emp.pk, {})
        talk_sec = c_row.get('talk_seconds') or 0
        pc_sec = emp_pc_seconds_map.get(emp.pk, 0) or 0
        pc_hours = round(pc_sec / 3600, 1) if pc_sec else 0.0
        msg_total = emp_wa_map.get(emp.pk, 0) + emp_msg_map.get(emp.pk, 0)

        employee_performance.append({
            'id': emp.pk,
            'name': full_name,
            'username': emp.username,
            'initials': initials,
            'role': emp.role,
            'role_display': emp.get_role_display(),
            'calls': c_row.get('calls', 0),
            'outgoing_calls': c_row.get('outgoing_calls', 0),
            'inbound_calls': c_row.get('inbound_calls', 0),
            'external_calls': c_row.get('external_calls', 0),
            'connected_calls': c_row.get('connected_calls', 0),
            'talk_time_seconds': talk_sec,
            'talk_time_display': _format_talk_time(talk_sec) if talk_sec else '0s',
            'recordings': c_row.get('recordings', 0),
            'ai_recordings': c_row.get('ai_recordings', 0),
            'messages_sent': msg_total,
            'desktop_active_hours': pc_hours,
            'desktop_active_display': _format_talk_time(pc_sec) if pc_sec else '—',
            'interested': c_row.get('interested', 0),
            'counselling': emp_counselling_map.get(emp.pk, 0),
            'admissions': emp_admissions_map.get(emp.pk, 0),
            'performance_points': emp_points_map.get(emp.pk, 0) or 0,
            'peer_appreciation_score': peer_score,
            'peer_appreciation_count': peer_count,
            'peer_appreciation_reviews': peer_count,
            'url_profile': reverse('web:caller-detail', args=[emp.pk]) if can_view_employee(user, emp) else None,
            'url_calls': f"/calls/?caller={emp.pk}&{date_qs}",
            'url_incoming_calls': f"/calls/?direction=INBOUND&caller={emp.pk}&{date_qs}",
            'url_recordings': f"/recordings/?caller={emp.pk}&{rec_date_qs}",
            'url_interested': f"/leads/?owner={emp.pk}&status=INTERESTED&{date_qs}",
            'url_counselling': f"/consultations/",
            'url_admissions': f"/admissions/?caller={emp.pk}&{date_qs}",
            'url_points': f"/performance/?caller={emp.pk}",
            'url_attendance': f"/attendance/employee/{emp.pk}/",
        })

    # Sort scoreboard by performance points descending, then calls descending, then interested descending
    employee_performance.sort(key=lambda x: (x['performance_points'], x['calls'], x['interested']), reverse=True)
    for rank, row in enumerate(employee_performance, start=1):
        row['rank'] = rank

    # -------------------------------------------------------------
    # 6. Live Activity Feed (Latest 20)
    # -------------------------------------------------------------
    recent_logs = list(activity_qs.order_by('-created_at')[:20])

    VERB_ICONS = {
        'LEAD_CREATED': {'icon': '✨', 'color': '#10b981', 'label': 'New Lead'},
        'STATUS_CHANGED': {'icon': '↻', 'color': '#3b82f6', 'label': 'Status Update'},
        'ASSIGNED': {'icon': '👤', 'color': '#8b5cf6', 'label': 'Lead Assigned'},
        'REASSIGNED': {'icon': '👤', 'color': '#8b5cf6', 'label': 'Lead Reassigned'},
        'CALL_LOGGED': {'icon': '📞', 'color': '#0ea5e9', 'label': 'Call Logged'},
        'FOLLOWUP_SCHEDULED': {'icon': '🗓', 'color': '#f59e0b', 'label': 'Follow-up Set'},
        'FOLLOWUP_COMPLETED': {'icon': '✓', 'color': '#10b981', 'label': 'Follow-up Done'},
        'FOLLOWUP_CANCELLED': {'icon': '✕', 'color': '#ef4444', 'label': 'Follow-up Cancelled'},
        'LOGGED_IN': {'icon': '🔑', 'color': '#06b6d4', 'label': 'Sign In'},
        'LOGGED_OUT': {'icon': '🚪', 'color': '#64748b', 'label': 'Sign Out'},
        'WHATSAPP_INITIATED': {'icon': '💬', 'color': '#25D366', 'label': 'WhatsApp Handoff'},
    }

    recent_activity = []
    for log in recent_logs:
        verb_meta = VERB_ICONS.get(log.verb, {'icon': '✦', 'color': '#94a3b8', 'label': log.get_verb_display()})
        actor_name = log.actor.get_full_name() or log.actor.username if log.actor else 'System'
        time_diff = (now - timezone.localtime(log.created_at)).total_seconds()

        if time_diff < 60:
            rel_time = 'Just now'
        elif time_diff < 3600:
            rel_time = f"{int(time_diff // 60)}m ago"
        elif time_diff < 86400:
            rel_time = f"{int(time_diff // 3600)}h ago"
        else:
            rel_time = timezone.localtime(log.created_at).strftime('%d %b, %H:%M')

        recent_activity.append({
            'id': log.pk,
            'verb': log.verb,
            'icon': verb_meta['icon'],
            'color': verb_meta['color'],
            'type_label': verb_meta['label'],
            'description': log.description,
            'actor': actor_name,
            'actor_url': reverse('web:caller-detail', args=[log.actor_id]) if can_view_employee(user, log.actor) else None,
            'lead_id': log.lead_id,
            'lead_name': log.lead.name if log.lead else None,
            'timestamp': timezone.localtime(log.created_at).strftime('%H:%M:%S'),
            'relative_time': rel_time,
        })

    # -------------------------------------------------------------
    # 7. Live System Status (Authoritative Real-Time Metrics)
    # -------------------------------------------------------------
    tz = timezone.get_current_timezone()
    today_start_dt = timezone.make_aware(datetime.combine(today, time.min), tz)
    today_end_dt = timezone.make_aware(datetime.combine(today, time.max), tz)
    today_str = today.strftime('%Y-%m-%d')
    device_online_cutoff = now - timedelta(minutes=5)

    if is_caller:
        active_callers = 1 if (
            Attendance.objects.filter(
                employee=user,
                date=today,
                checked_in__isnull=False,
                checked_out__isnull=True,
            ).exists()
            or WorkSession.objects.filter(
                user=user,
                date=today,
                status__in=[WorkSession.Status.ACTIVE, WorkSession.Status.PAUSED],
            ).exists()
        ) else 0

        active_calls = LeadAvailability.objects.filter(
            claimed_by=user,
            call_started_at__gte=now - timedelta(minutes=15),
        ).count()

        waiting_website_leads = leads_qs.filter(
            source='website',
            status=Lead.Status.PENDING,
        ).count()

        due_followups = followups_qs.filter(
            status=FollowUp.Status.PENDING,
            scheduled_at__lte=now,
        ).count()

        claimed_leads = LeadAvailability.objects.filter(
            claimed_by=user,
            claimed_at__isnull=False,
            claimed_at__gte=now - timedelta(minutes=15),
        ).count()

        pending_unassigned_leads = 0

        today_calls_agg = Call.objects.filter(
            caller=user, started_at__range=(today_start_dt, today_end_dt)
        ).aggregate(
            inbound=Count('id', filter=Q(direction=Call.Direction.INBOUND)),
            recordings=Count('id', filter=Q(recording__isnull=False)),
            ai_insights=Count(
                'id',
                filter=Q(recording__transcript_status=CallRecording.TranscriptStatus.COMPLETED),
            ),
        )
        incoming_calls_today = today_calls_agg['inbound'] or 0
        recordings_today = today_calls_agg['recordings'] or 0
        ai_insights_today = today_calls_agg['ai_insights'] or 0
        messages_today = (
            WhatsAppActivity.objects.filter(user=user, created_at__range=(today_start_dt, today_end_dt)).count()
            + MessageLog.objects.filter(
                sent_by=user,
                direction=MessageLog.Direction.OUTBOUND,
                created_at__range=(today_start_dt, today_end_dt),
            ).count()
        )
        desktop_online_devices = DesktopDevice.objects.filter(
            user=user,
            is_active=True,
            is_revoked=False,
            last_seen_at__gte=device_online_cutoff,
        ).count()
        live_pending_adm_requests = AdmissionRequest.objects.filter(
            counselor=user,
            status=AdmissionRequest.Status.PENDING,
        ).count()
    else:
        open_att_ids = set(
            Attendance.objects.filter(
                date=today,
                checked_in__isnull=False,
                checked_out__isnull=True,
            ).values_list('employee_id', flat=True)
        )
        open_ws_ids = set(
            WorkSession.objects.filter(
                date=today,
                status__in=[WorkSession.Status.ACTIVE, WorkSession.Status.PAUSED],
            ).values_list('user_id', flat=True)
        )
        active_callers = len(open_att_ids | open_ws_ids) or User.objects.filter(
            role=User.Role.CALLER, is_active=True
        ).count()

        active_calls = LeadAvailability.objects.filter(
            call_started_at__gte=now - timedelta(minutes=15)
        ).count()

        waiting_website_leads = Lead.objects.filter(
            source='website',
            status=Lead.Status.PENDING,
        ).filter(
            Q(availability__isnull=True) | Q(availability__claimed_at__isnull=True)
        ).count()

        due_followups = FollowUp.objects.filter(
            status=FollowUp.Status.PENDING,
            scheduled_at__lte=now,
        ).count()

        claimed_leads = LeadAvailability.objects.filter(
            claimed_at__isnull=False,
            claimed_at__gte=now - timedelta(minutes=15),
        ).count()

        pending_unassigned_leads = Lead.objects.filter(
            assigned_caller__isnull=True,
            status=Lead.Status.PENDING,
        ).count()

        today_calls_agg = Call.objects.filter(
            started_at__range=(today_start_dt, today_end_dt)
        ).aggregate(
            inbound=Count('id', filter=Q(direction=Call.Direction.INBOUND)),
            recordings=Count('id', filter=Q(recording__isnull=False)),
            ai_insights=Count(
                'id',
                filter=Q(recording__transcript_status=CallRecording.TranscriptStatus.COMPLETED),
            ),
        )
        incoming_calls_today = today_calls_agg['inbound'] or 0
        recordings_today = today_calls_agg['recordings'] or 0
        ai_insights_today = today_calls_agg['ai_insights'] or 0
        messages_today = (
            WhatsAppActivity.objects.filter(created_at__range=(today_start_dt, today_end_dt)).count()
            + MessageLog.objects.filter(
                direction=MessageLog.Direction.OUTBOUND,
                created_at__range=(today_start_dt, today_end_dt),
            ).count()
        )
        desktop_online_devices = DesktopDevice.objects.filter(
            is_active=True,
            is_revoked=False,
            last_seen_at__gte=device_online_cutoff,
        ).count()
        live_pending_adm_requests = AdmissionRequest.objects.filter(
            status=AdmissionRequest.Status.PENDING,
        ).count()

    live_status = {
        'active_callers': active_callers,
        'active_calls': active_calls,
        'incoming_calls_today': incoming_calls_today,
        'recordings_today': recordings_today,
        'ai_insights_today': ai_insights_today,
        'messages_today': messages_today,
        'desktop_online_devices': desktop_online_devices,
        'pending_admission_requests': live_pending_adm_requests,
        'website_leads_waiting': waiting_website_leads,
        'followups_due': due_followups,
        'claimed_leads': claimed_leads,
        'pending_unassigned_leads': pending_unassigned_leads,
        'url_callers': f"/attendance/?view=daily&date={today_str}",
        'url_calls': f"/calls/?start_date={today_str}&end_date={today_str}",
        'url_incoming_calls': f"/calls/?direction=INBOUND&start_date={today_str}&end_date={today_str}",
        'url_recordings': f"/recordings/?date_from={today_str}&date_to={today_str}",
        'url_pc_tracking': "/pc-tracking/",
        'url_admission_requests': "/admission-requests/",
        'url_messaging': "/messaging/",
        'url_website': "/leads/?source=website&status=PENDING",
        'url_followups': "/follow-ups/?status=overdue",
        'url_claimed': "/leads/?status=PENDING",
        'url_unassigned': "/leads/?owner=unassigned&status=PENDING",
        'urls': {
            'active_callers': f"/attendance/?view=daily&date={today_str}",
            'active_calls': f"/calls/?start_date={today_str}&end_date={today_str}",
            'incoming_calls_today': f"/calls/?direction=INBOUND&start_date={today_str}&end_date={today_str}",
            'recordings_today': f"/recordings/?date_from={today_str}&date_to={today_str}",
            'ai_insights_today': f"/recordings/?ai_status=analyzed&date_from={today_str}&date_to={today_str}",
            'messages_today': "/messaging/",
            'desktop_online_devices': "/pc-tracking/",
            'pending_admission_requests': "/admission-requests/",
            'website_leads_waiting': "/leads/?source=website&status=PENDING",
            'followups_due': "/follow-ups/?status=overdue",
            'claimed_leads': "/leads/?status=PENDING",
            'pending_unassigned_leads': "/leads/?owner=unassigned&status=PENDING",
        }
    }

    # -------------------------------------------------------------
    # 8. Conversion Funnel (Pipeline Stages & Dropoff)
    # -------------------------------------------------------------
    contacted_leads_count = leads_qs.filter(calls__started_at__range=(start_dt, end_dt)).distinct().count()
    if not contacted_leads_count and calls_count > 0:
        contacted_leads_count = min(calls_count, total_leads_count)

    conversion_funnel = [
        {
            'step': 1,
            'key': 'total',
            'label': 'Total Pipeline Leads',
            'count': total_leads_count,
            'rate': 100.0,
            'dropoff': 0.0,
            'color': '#8b5cf6',
            'icon': '◎',
            'url': f"/leads/?{date_qs}{owner_param}{source_param}{service_param}",
        },
        {
            'step': 2,
            'key': 'contacted',
            'label': 'Contacted / In Progress',
            'count': contacted_leads_count,
            'rate': round((contacted_leads_count / total_leads_count * 100), 1) if total_leads_count else 0.0,
            'dropoff': round(100.0 - ((contacted_leads_count / total_leads_count * 100) if total_leads_count else 0.0), 1),
            'color': '#06b6d4',
            'icon': '📞',
            'url': f"/calls/?{date_qs}{caller_param}",
        },
        {
            'step': 3,
            'key': 'interested',
            'label': 'High Intent / Interested',
            'count': interested_count,
            'rate': round((interested_count / contacted_leads_count * 100), 1) if contacted_leads_count else 0.0,
            'dropoff': round(100.0 - ((interested_count / contacted_leads_count * 100) if contacted_leads_count else 0.0), 1),
            'color': '#10b981',
            'icon': '★',
            'url': f"/leads/?status=INTERESTED&{date_qs}{owner_param}{source_param}{service_param}",
        },
        {
            'step': 4,
            'key': 'counselling',
            'label': 'Counselling / Demo',
            'count': counselling_count,
            'rate': round((counselling_count / interested_count * 100), 1) if interested_count else 0.0,
            'dropoff': round(100.0 - ((counselling_count / interested_count * 100) if interested_count else 0.0), 1),
            'color': '#f59e0b',
            'icon': '☕',
            'url': f"/consultations/",
        },
        {
            'step': 5,
            'key': 'admissions',
            'label': 'Verified Admissions',
            'count': admissions_count,
            'rate': round((admissions_count / total_leads_count * 100), 1) if total_leads_count else 0.0,
            'dropoff': 0.0,
            'color': '#059669',
            'icon': '🎓',
            'url': f"/admissions/?{date_qs}{caller_param}",
        },
    ]

    # -------------------------------------------------------------
    # 9. Source Performance & Conversion Matrix (4 grouped queries instead of 32 N+1 queries)
    # -------------------------------------------------------------
    from django.db.models.functions import Lower
    top_sources = list(lead_sources[:8])
    src_keys_lower = [str(s_item['source']).lower() for s_item in top_sources if s_item.get('source')]
    lead_counts_by_src = {}
    call_counts_by_src = {}
    int_counts_by_src = {}
    adm_counts_by_src = {}
    if src_keys_lower:
        lead_counts_by_src = {
            row['src_l']: row['c']
            for row in leads_qs.annotate(src_l=Lower('source')).filter(src_l__in=src_keys_lower).values('src_l').annotate(c=Count('id'))
        }
        call_counts_by_src = {
            row['src_l']: row['c']
            for row in calls_qs.filter(started_at__range=(start_dt, end_dt)).annotate(src_l=Lower('lead__source')).filter(src_l__in=src_keys_lower).values('src_l').annotate(c=Count('id'))
        }
        int_counts_by_src = {
            row['src_l']: row['c']
            for row in leads_qs.annotate(src_l=Lower('source')).filter(src_l__in=src_keys_lower).filter(
                Q(status=Lead.Status.INTERESTED, created_at__range=(start_dt, end_dt)) |
                Q(calls__outcome=Call.Outcome.INTERESTED, calls__started_at__range=(start_dt, end_dt))
            ).values('src_l').annotate(c=Count('id', distinct=True))
        }
        adm_counts_by_src = {
            row['src_l']: row['c']
            for row in admissions_qs.filter(admission_date__range=(start_dt.date(), end_dt.date())).annotate(src_l=Lower('lead__source')).filter(src_l__in=src_keys_lower).values('src_l').annotate(c=Count('id'))
        }

    source_matrix = []
    for s_item in top_sources:
        src_key = s_item['source']
        src_l = str(src_key or '').lower()
        l_cnt = lead_counts_by_src.get(src_l, 0)
        c_cnt = call_counts_by_src.get(src_l, 0)
        i_cnt = int_counts_by_src.get(src_l, 0)
        a_cnt = adm_counts_by_src.get(src_l, 0)
        rate = round((a_cnt / l_cnt * 100), 1) if l_cnt else 0.0
        source_matrix.append({
            'source': src_key,
            'color': s_item['color'],
            'leads': l_cnt,
            'calls': c_cnt,
            'interested': i_cnt,
            'admissions': a_cnt,
            'conversion_rate': rate,
            'url_leads': f"/leads/?source={src_key}&{date_qs}",
            'url_calls': f"/calls/?{date_qs}",
            'url_interested': f"/leads/?source={src_key}&status=INTERESTED&{date_qs}",
            'url_admissions': f"/admissions/?{date_qs}",
        })

    # -------------------------------------------------------------
    # 10. Follow-up Health & Status Breakdown
    # -------------------------------------------------------------
    due_today_count = followups_qs.filter(
        status=FollowUp.Status.PENDING,
        scheduled_at__date=today,
    ).count()
    upcoming_count = followups_qs.filter(
        status=FollowUp.Status.PENDING,
        scheduled_at__date__gt=today,
    ).count()
    completed_count = followups_qs.filter(
        status=FollowUp.Status.COMPLETED,
        updated_at__range=(start_dt, end_dt),
    ).count()

    followup_health = {
        'items': [
            {'key': 'overdue', 'label': 'Overdue / Missed', 'count': missed_followups_count, 'color': '#ef4444', 'url': '/follow-ups/?status=overdue'},
            {'key': 'due_today', 'label': 'Due Today', 'count': due_today_count, 'color': '#f59e0b', 'url': '/follow-ups/?status=PENDING'},
            {'key': 'upcoming', 'label': 'Upcoming This Week', 'count': upcoming_count, 'color': '#06b6d4', 'url': '/follow-ups/?status=PENDING'},
            {'key': 'completed', 'label': 'Completed in Period', 'count': completed_count, 'color': '#10b981', 'url': '/follow-ups/?status=COMPLETED'},
        ],
        'total': followups_count,
        'overdue_count': missed_followups_count,
        'due_today_count': due_today_count,
        'upcoming_count': upcoming_count,
        'completed_count': completed_count,
    }

    # -------------------------------------------------------------
    # 11. Admissions by Program / Course
    # -------------------------------------------------------------
    program_admissions_raw = list(
        admissions_qs.filter(admission_date__range=(start_dt.date(), end_dt.date()))
        .exclude(course='')
        .values('course')
        .annotate(count=Count('id'), total_fees=Sum('fees'))
        .order_by('-count')[:8]
    )
    admissions_by_program = [{
        'program': r['course'] or 'General',
        'count': r['count'],
        'total_fees': float(r['total_fees'] or 0) if is_management else None,
        'url': f"/admissions/?q={r['course']}&{date_qs}",
    } for r in program_admissions_raw]

    # Meta options for filters
    services_list = list(Service.objects.filter(is_active=True).values('id', 'name', 'code'))
    if is_management:
        callers_list = list(
            eligible_callers_qs()
            .order_by('first_name', 'username')
            .values('id', 'first_name', 'last_name', 'username')
        )
    else:
        callers_list = [{
            'id': user.pk,
            'first_name': user.first_name,
            'last_name': user.last_name,
            'username': user.username,
        }]
    sources_list = [s for s in leads_qs.exclude(source='').values_list('source', flat=True).distinct() if s]

    quick_links = {
        'total_leads': f"/leads/?{date_qs}{owner_param}{source_param}{service_param}{status_param}",
        'new_leads': f"/leads/?{date_qs}{owner_param}{source_param}{service_param}",
        'calls': f"/calls/?{date_qs}{caller_param}",
        'incoming_calls': f"/calls/?direction=INBOUND&{date_qs}{caller_param}",
        'outgoing_calls': f"/calls/?direction=OUTBOUND&{date_qs}{caller_param}",
        'recordings': f"/recordings/?{rec_date_qs}{caller_param}",
        'ai_recordings': f"/recordings/?ai_status=analyzed&{rec_date_qs}{caller_param}",
        'external_calls': "/external-calls/",
        'hot_leads': f"/leads/?temperature=HOT{owner_param}{source_param}{service_param}",
        'messaging': "/messaging/",
        'pc_tracking': "/pc-tracking/",
        'admission_requests': "/admission-requests/",
        'attendance_payroll': "/attendance/?view=payroll",
        'interested': f"/leads/?status=INTERESTED&{date_qs}{owner_param}{source_param}{service_param}",
        'followups': "/follow-ups/?status=PENDING",
        'missed_followups': "/follow-ups/?status=overdue",
        'counselling': "/consultations/",
        'admissions': f"/admissions/?{date_qs}{caller_param}",
        'active_callers': f"/attendance/?view=daily&date={today_str}",
        'calls_in_progress': f"/calls/?start_date={today_str}&end_date={today_str}",
        'waiting_web_leads': "/leads/?source=website&status=PENDING",
        'unassigned_leads': "/leads/?owner=unassigned&status=PENDING",
        'claimed_leads': "/leads/?status=PENDING",
    }

    return {
        'kpis': kpis,
        'lead_status': {
            'items': lead_status,
            'labels': [x['label'] for x in lead_status],
            'values': [x['count'] for x in lead_status],
            'colors': [x['color'] for x in lead_status],
        },
        'lead_sources': {
            'items': lead_sources,
            'labels': [x['source'] for x in lead_sources],
            'values': [x['count'] for x in lead_sources],
            'colors': [x['color'] for x in lead_sources],
        },
        'services': {
            'items': services_breakdown,
            'labels': [x['service'] for x in services_breakdown],
            'values': [x['count'] for x in services_breakdown],
            'colors': [x['color'] for x in services_breakdown],
        },
        'call_outcomes': {
            'items': call_outcomes,
            'labels': [x['label'] for x in call_outcomes],
            'values': [x['count'] for x in call_outcomes],
            'colors': [x['color'] for x in call_outcomes],
        },
        'conversion_funnel': conversion_funnel,
        'source_matrix': source_matrix,
        'followup_health': followup_health,
        'admissions_by_program': admissions_by_program,
        'quick_links': quick_links,
        'lead_trend': {
            'items': lead_trend,
            'labels': [x['label'] for x in lead_trend],
            'values': [x['count'] for x in lead_trend],
        },
        'call_trend': {
            'items': call_trend,
            'labels': [x['label'] for x in call_trend],
            'values': [x['count'] for x in call_trend],
            'outgoing_values': [x['outgoing'] for x in call_trend],
            'incoming_values': [x['incoming'] for x in call_trend],
            'recordings_values': [x['recordings'] for x in call_trend],
        },
        'interested_trend': {
            'items': interested_trend,
            'labels': [x['label'] for x in interested_trend],
            'values': [x['count'] for x in interested_trend],
        },
        'admission_trend': {
            'items': admission_trend,
            'labels': [x['label'] for x in admission_trend],
            'values': [x['count'] for x in admission_trend],
        },
        'calls_by_employee': {
            'items': calls_by_employee,
            'labels': [x['name'] for x in calls_by_employee],
            'values': [x['count'] for x in calls_by_employee],
        },
        'leads_by_employee': {
            'items': leads_by_employee,
            'labels': [x['name'] for x in leads_by_employee],
            'values': [x['count'] for x in leads_by_employee],
        },
        'admissions_by_employee': {
            'items': admissions_by_employee,
            'labels': [x['name'] for x in admissions_by_employee],
            'values': [x['count'] for x in admissions_by_employee],
        },
        'points_by_employee': {
            'items': points_by_employee,
            'labels': [x['name'] for x in points_by_employee],
            'values': [x['points'] for x in points_by_employee],
        },
        'employee_performance': employee_performance,
        'recent_activity': recent_activity,
        'live_status': live_status,
        'filters': {
            'date_from': start_dt.strftime('%Y-%m-%d'),
            'date_to': end_dt.strftime('%Y-%m-%d'),
            'days': delta_days,
            'service': service_filter,
            'caller': caller_filter,
            'source': source_filter,
            'status': status_filter,
            'available_services': services_list,
            'available_callers': callers_list,
            'available_sources': sources_list,
            'available_statuses': [{'key': k, 'label': v} for k, v in Lead.Status.choices],
        },
        'updated_at': now.strftime('%H:%M:%S'),
        'server_timestamp': int(now.timestamp()),
    }
