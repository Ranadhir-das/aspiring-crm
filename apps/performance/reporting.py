from dataclasses import dataclass
from datetime import datetime, time, timedelta
from django import forms
from django.db.models import Avg, Count, Q, Sum
from django.db.models.functions import TruncDate, TruncHour
from django.utils import timezone
from apps.calls.models import Call
from apps.followups.models import FollowUp
from .models import PointsEntry
from .services import connected_q


class ReportFilterForm(forms.Form):
    start_date = forms.DateField(widget=forms.DateInput(attrs={'type': 'date'}))
    end_date = forms.DateField(widget=forms.DateInput(attrs={'type': 'date'}))
    start_hour = forms.IntegerField(min_value=0, max_value=23, required=False, initial=0, widget=forms.NumberInput(attrs={'min': 0, 'max': 23}))
    end_hour = forms.IntegerField(min_value=0, max_value=23, required=False, initial=23, widget=forms.NumberInput(attrs={'min': 0, 'max': 23}))
    interval = forms.ChoiceField(choices=[('day', 'Daily'), ('hour', 'Hourly')], required=False, initial='day')

    def clean(self):
        data = super().clean()
        start, end = data.get('start_date'), data.get('end_date')
        if start and end:
            if end < start:
                raise forms.ValidationError('End date must be on or after start date.')
            limit = 31 if data.get('interval') == 'hour' else 366
            if (end-start).days >= limit:
                raise forms.ValidationError(f'Select at most {limit} days for this interval.')
            if start == end and (data.get('start_hour') or 0) > (data.get('end_hour') if data.get('end_hour') is not None else 23):
                raise forms.ValidationError('End hour must be on or after start hour.')
        return data


@dataclass
class Window:
    start: datetime
    end: datetime
    interval: str = 'day'


def report_window(params, days=30):
    today = timezone.localdate()
    defaults = {'start_date': today-timedelta(days=days-1), 'end_date': today, 'start_hour': 0, 'end_hour': 23, 'interval': 'day'}
    values = {key: params.get(key) or default for key, default in defaults.items()}
    form = ReportFilterForm(values)
    valid = form.is_valid()
    data = form.cleaned_data if valid else defaults
    start = timezone.make_aware(datetime.combine(data['start_date'], time(data.get('start_hour') or 0)))
    end_hour = data.get('end_hour') if data.get('end_hour') is not None else 23
    end = timezone.make_aware(datetime.combine(data['end_date'], time(end_hour))) + timedelta(hours=1)
    return form, Window(start, end, data.get('interval') or 'day'), valid


def between(query, field, window):
    return query.filter(**{field+'__gte': window.start, field+'__lt': window.end})


def point_totals(entries):
    values = entries.aggregate(total_points=Sum('points'), positive_points=Sum('points', filter=Q(points__gt=0)), negative_points=Sum('points', filter=Q(points__lt=0)))
    return {key: value or 0 for key, value in values.items()}


def calendar_points(entries):
    today = timezone.localdate()
    now = timezone.now()
    starts = {'daily_points': today, 'weekly_points': today-timedelta(days=today.weekday()), 'monthly_points': today.replace(day=1)}
    return {key: entries.filter(occurred_at__gte=timezone.make_aware(datetime.combine(day, time.min)), occurred_at__lte=now).aggregate(n=Sum('points'))['n'] or 0 for key, day in starts.items()}


def metrics(caller, window):
    from apps.calls.models import CallRecording
    from apps.leads.models import Admission, Counselling, WhatsAppActivity
    from apps.leads.apostille import Apostille
    from apps.leads.counselor import AdmissionRequest
    from apps.messaging.models import MessageLog

    calls = between(Call.objects.filter(caller=caller), 'started_at', window)
    entries = between(PointsEntry.objects.filter(caller=caller), 'occurred_at', window)
    stats = calls.aggregate(
        calls=Count('pk'),
        outbound_calls=Count('pk', filter=Q(direction=Call.Direction.OUTBOUND)),
        inbound_calls=Count('pk', filter=Q(direction=Call.Direction.INBOUND)),
        external_calls=Count('pk', filter=Q(lead__isnull=True)),
        connected_calls=Count('pk', filter=connected_q()),
        talk_time=Sum('duration_seconds', filter=connected_q()),
        avg_duration=Avg('duration_seconds', filter=connected_q()),
        recordings_count=Count('pk', filter=Q(recording__isnull=False)),
        ai_analyzed_recordings=Count(
            'pk',
            filter=Q(recording__transcript_status=CallRecording.TranscriptStatus.COMPLETED),
        ),
    )
    stats = {key: round(value or 0) for key, value in stats.items()}
    total_calls_val = stats['calls']
    stats['connection_rate_pct'] = round(stats['connected_calls'] / total_calls_val * 100, 1) if total_calls_val else 0.0
    stats['recording_coverage_pct'] = round(stats['recordings_count'] / total_calls_val * 100, 1) if total_calls_val else 0.0

    stats.update(point_totals(entries))
    stats['own_course_conversions'] = calls.filter(outcome='INTERESTED', course_classification='OWN').values('lead_id').distinct().count()
    stats['other_course_conversions'] = calls.filter(outcome='INTERESTED', course_classification='OTHER').values('lead_id').distinct().count()
    stats['lifetime_points'] = PointsEntry.objects.filter(caller=caller).aggregate(n=Sum('points'))['n'] or 0
    stats.update(calendar_points(PointsEntry.objects.filter(caller=caller)))
    events = dict(entries.order_by().values('event').annotate(n=Count('pk')).values_list('event', 'n'))
    call_outcomes = dict(calls.order_by().values('outcome').annotate(n=Count('pk')).values_list('outcome', 'n'))

    window_end_date = (window.end - timedelta(microseconds=1)).date()
    admissions_count = Admission.objects.filter(caller=caller).filter(
        Q(created_at__gte=window.start, created_at__lt=window.end) |
        Q(admission_date__gte=window.start.date(), admission_date__lte=window_end_date)
    ).count()
    counsellings_count = Counselling.objects.filter(
        caller=caller, conducted_at__gte=window.start, conducted_at__lt=window.end
    ).count()
    apostilles_count = Apostille.objects.filter(
        caller=caller, created_at__gte=window.start, created_at__lt=window.end
    ).count()
    admission_requests_count = AdmissionRequest.objects.filter(
        counselor=caller, created_at__gte=window.start, created_at__lt=window.end
    ).count()

    wa_activity_count = WhatsAppActivity.objects.filter(
        user=caller, created_at__gte=window.start, created_at__lt=window.end
    ).count()
    msg_qs = MessageLog.objects.filter(
        sent_by=caller, created_at__gte=window.start, created_at__lt=window.end
    )
    msg_wa_count = msg_qs.filter(channel=MessageLog.Channel.WHATSAPP).count()
    msg_email_count = msg_qs.filter(channel=MessageLog.Channel.EMAIL).count()
    whatsapp_sent = wa_activity_count + msg_wa_count

    conversions = max(admissions_count, call_outcomes.get('ADMISSION_DONE', 0), events.get('ADMISSION', 0))
    interested = max(call_outcomes.get('INTERESTED', 0), events.get('INTERESTED', 0))
    not_interested = call_outcomes.get('NOT_INTERESTED', 0)
    applications = max(events.get('APPLICATION', 0), conversions)

    stats.update(
        interested=interested,
        not_interested=not_interested,
        applications=applications,
        conversions=conversions,
        counselling=max(events.get('COUNSELLING', 0), counsellings_count),
        apostilles=apostilles_count,
        admission_requests=admission_requests_count,
        whatsapp_sent=whatsapp_sent,
        emails_sent=msg_email_count,
        messages_sent=whatsapp_sent + msg_email_count,
        completed_followups=events.get('FOLLOWUP_COMPLETED', 0) or between(FollowUp.objects.filter(caller=caller, status='COMPLETED'), 'updated_at', window).count(),
        missed_followups=events.get('MISSED_FOLLOWUP', 0) or between(FollowUp.objects.filter(caller=caller, status='PENDING', scheduled_at__lt=timezone.now()), 'scheduled_at', window).count(),
        followups=between(FollowUp.objects.filter(caller=caller), 'scheduled_at', window).count(),
    )
    return stats


def trend(caller, window):
    trunc = TruncHour if window.interval == 'hour' else TruncDate
    calls = between(Call.objects.filter(caller=caller), 'started_at', window).order_by().annotate(bucket=trunc('started_at')).values('bucket').annotate(count=Count('pk'), connected=Count('pk', filter=connected_q()), seconds=Sum('duration_seconds', filter=connected_q()))
    points = between(PointsEntry.objects.filter(caller=caller), 'occurred_at', window).order_by().annotate(bucket=trunc('occurred_at')).values('bucket').annotate(points=Sum('points'))
    call_map = {item['bucket']: item for item in calls}
    point_map = {item['bucket']: item['points'] for item in points}
    current = window.start.replace(minute=0, second=0, microsecond=0) if window.interval == 'hour' else window.start.date()
    last = window.end if window.interval == 'hour' else (window.end-timedelta(microseconds=1)).date()+timedelta(days=1)
    result = []
    while current < last:
        call = call_map.get(current, {})
        result.append({'date': current.strftime('%d %b %H:00' if window.interval == 'hour' else '%d %b %Y'),
                       'count': call.get('count', 0), 'connected': call.get('connected', 0), 'seconds': call.get('seconds') or 0, 'points': point_map.get(current, 0)})
        current += timedelta(hours=1) if window.interval == 'hour' else timedelta(days=1)
    return result
