from datetime import timedelta
import hashlib
import hmac
import logging
import re
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Count, Q
from django.utils import timezone

from apps.accounts.models import User
from apps.activity.models import ActivityLog
from apps.leads.courses import BLOCKED_CONTACT_OUTCOMES
from apps.leads.models import Lead
from apps.leads.whatsapp_service import normalize_phone_for_whatsapp
from .models import (
    AutomationRule,
    Campaign,
    ChannelConfig,
    ContactPreference,
    MediaAsset,
    MessageLog,
    MessageTemplate,
)
from .providers import get_email_provider, get_whatsapp_provider
from .rendering import build_branded_email_html, build_lead_context, render_message_text

logger = logging.getLogger(__name__)

OPT_OUT_KEYWORDS = {'stop', 'unsubscribe', 'cancel', 'optout', 'opt out', 'quit', 'end'}


def _safe_normalize_phone(raw: str) -> str:
    if not raw:
        return ''
    try:
        return normalize_phone_for_whatsapp(raw)
    except Exception:
        digits = re.sub(r'\D', '', raw or '')
        return digits if len(digits) >= 10 else ''


def _safe_normalize_email(raw: str) -> str:
    return (raw or '').strip().lower()


def get_or_init_channel_config(channel: str) -> ChannelConfig:
    channel = (channel or ChannelConfig.Channel.WHATSAPP).upper()
    if channel == ChannelConfig.Channel.WHATSAPP:
        default_provider = getattr(settings, 'WHATSAPP_PROVIDER', ChannelConfig.Provider.WA_SANDBOX) or 'sandbox'
        defaults = {
            'provider': default_provider,
            'is_enabled': True,
            'from_name': getattr(settings, 'DEFAULT_FROM_NAME', 'Vaani Admissions'),
            'whatsapp_phone_number_id': getattr(settings, 'WHATSAPP_PHONE_NUMBER_ID', ''),
            'whatsapp_business_account_id': getattr(settings, 'WHATSAPP_BUSINESS_ACCOUNT_ID', ''),
            'webhook_verify_token': getattr(settings, 'WHATSAPP_WEBHOOK_VERIFY_TOKEN', 'vaani-whatsapp-verify'),
            'public_base_url': getattr(settings, 'PUBLIC_BASE_URL', ''),
            'rate_limit_per_minute': 45,
            'daily_limit': 1000,
        }
    else:
        default_provider = getattr(settings, 'MESSAGING_EMAIL_PROVIDER', ChannelConfig.Provider.WA_SANDBOX) or 'sandbox'
        defaults = {
            'provider': default_provider,
            'is_enabled': True,
            'from_name': getattr(settings, 'DEFAULT_FROM_NAME', 'Vaani Admissions'),
            'from_email': getattr(settings, 'DEFAULT_FROM_EMAIL', 'admissions@vaaniapp.co.in'),
            'reply_to_email': getattr(settings, 'DEFAULT_REPLY_TO_EMAIL', ''),
            'public_base_url': getattr(settings, 'PUBLIC_BASE_URL', ''),
            'rate_limit_per_minute': 60,
            'daily_limit': 2000,
        }
    config, _ = ChannelConfig.objects.get_or_create(channel=channel, defaults=defaults)
    return config


def is_contact_opted_out(channel: str, *, lead=None, phone: str = '', email: str = '') -> bool:
    norm_phone = _safe_normalize_phone(phone or (lead.phone if lead else ''))
    norm_email = _safe_normalize_email(email or (lead.email if lead else ''))
    q = Q()
    if lead is not None:
        q |= Q(lead=lead)
    if norm_phone:
        q |= Q(phone_normalized=norm_phone)
    if norm_email:
        q |= Q(email_normalized=norm_email)
    if not q:
        return False
    qs = ContactPreference.objects.filter(q)
    if channel == MessageLog.Channel.WHATSAPP:
        return qs.filter(whatsapp_opted_out=True).exists()
    return qs.filter(email_opted_out=True).exists()


def record_contact_opt_out(channel: str, *, lead=None, phone: str = '', email: str = '', reason: str = 'User unsubscribed'):
    norm_phone = _safe_normalize_phone(phone or (lead.phone if lead else ''))
    norm_email = _safe_normalize_email(email or (lead.email if lead else ''))
    pref = None
    if lead is not None:
        pref = ContactPreference.objects.filter(lead=lead).first()
    if pref is None and norm_phone:
        pref = ContactPreference.objects.filter(phone_normalized=norm_phone).first()
    if pref is None and norm_email:
        pref = ContactPreference.objects.filter(email_normalized=norm_email).first()
    if pref is None:
        pref = ContactPreference(
            lead=lead,
            phone_normalized=norm_phone,
            email_normalized=norm_email,
        )
    if norm_phone and not pref.phone_normalized:
        pref.phone_normalized = norm_phone
    if norm_email and not pref.email_normalized:
        pref.email_normalized = norm_email
    if channel == MessageLog.Channel.WHATSAPP:
        pref.whatsapp_opted_out = True
    else:
        pref.email_opted_out = True
    pref.opted_out_reason = (reason or '')[:250]
    pref.opted_out_at = timezone.now()
    pref.save()
    return pref


def compute_next_allowed_time(config: ChannelConfig, target_dt=None):
    """If quiet hours are enabled and target_dt falls inside quiet window, push to quiet_hours_end."""
    dt = target_dt or timezone.now()
    if not config or not config.quiet_hours_enabled:
        return dt
    local_dt = timezone.localtime(dt)
    start_h = int(config.quiet_hours_start)
    end_h = int(config.quiet_hours_end)
    cur_h = local_dt.hour
    in_quiet = False
    if start_h > end_h:
        in_quiet = (cur_h >= start_h) or (cur_h < end_h)
    elif start_h < end_h:
        in_quiet = start_h <= cur_h < end_h
    if not in_quiet:
        return dt
    next_day = local_dt.date()
    if start_h > end_h and cur_h >= start_h:
        next_day = next_day + timedelta(days=1)
    resumed = local_dt.replace(year=next_day.year, month=next_day.month, day=next_day.day, hour=end_h, minute=5, second=0, microsecond=0)
    return resumed


def resolve_media_fields(*, media_asset=None, image_url: str = '', video_url: str = '', base_url: str = ''):
    """Resolves media_type, media_url, video_url consistently for both WhatsApp and Email."""
    img = (image_url or '').strip()
    vid = (video_url or '').strip()
    m_type = MessageLog.MediaType.NONE
    m_url = ''

    if media_asset is not None:
        asset_url = media_asset.resolved_url(base_url)
        if media_asset.asset_type == MediaAsset.AssetType.IMAGE:
            m_type = MessageLog.MediaType.IMAGE
            m_url = asset_url
            if not img:
                img = asset_url
        elif media_asset.asset_type == MediaAsset.AssetType.VIDEO:
            m_type = MessageLog.MediaType.VIDEO
            m_url = asset_url
            if not vid:
                vid = asset_url
        elif media_asset.asset_type == MediaAsset.AssetType.DOCUMENT:
            m_type = MessageLog.MediaType.DOCUMENT
            m_url = asset_url
        elif media_asset.asset_type == MediaAsset.AssetType.VIDEO_LINK:
            m_type = MessageLog.MediaType.VIDEO_LINK
            m_url = asset_url
            if not vid:
                vid = asset_url

    if m_type == MessageLog.MediaType.NONE:
        if img:
            m_type = MessageLog.MediaType.IMAGE
            m_url = img
        elif vid:
            m_type = MessageLog.MediaType.VIDEO_LINK
            m_url = vid

    return m_type, m_url, img, vid


def build_audience_queryset(filters: dict | None, user=None):
    """Builds a scoped Lead queryset from campaign audience filters."""
    filters = filters or {}
    qs = Lead.objects.select_related('assigned_caller', 'service_type', 'import_batch').all()

    # Role scoping: non-management callers only message their own assigned leads
    if user is not None and getattr(user, 'role', '') not in {
        User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.MANAGER,
    }:
        qs = qs.filter(assigned_caller=user)

    # Exclude blocked/disqualified outcomes unless explicitly forced
    if not filters.get('include_blocked'):
        qs = qs.exclude(status__in=list(BLOCKED_CONTACT_OUTCOMES))

    temps = filters.get('temperatures') or []
    if isinstance(temps, str):
        temps = [t.strip().upper() for t in temps.split(',') if t.strip()]
    if temps:
        qs = qs.filter(ai_temperature__in=temps)

    statuses = filters.get('statuses') or []
    if isinstance(statuses, str):
        statuses = [s.strip().upper() for s in statuses.split(',') if s.strip()]
    if statuses:
        qs = qs.filter(status__in=statuses)

    min_score = filters.get('min_score')
    if min_score not in (None, ''):
        try:
            qs = qs.filter(ai_score__gte=int(min_score))
        except (TypeError, ValueError):
            pass

    max_score = filters.get('max_score')
    if max_score not in (None, ''):
        try:
            qs = qs.filter(ai_score__lte=int(max_score))
        except (TypeError, ValueError):
            pass

    service_id = filters.get('service_id')
    if service_id not in (None, ''):
        try:
            qs = qs.filter(service_type_id=int(service_id))
        except (TypeError, ValueError):
            pass

    batch_id = filters.get('import_batch_id')
    if batch_id not in (None, ''):
        try:
            qs = qs.filter(import_batch_id=int(batch_id))
        except (TypeError, ValueError):
            pass

    caller_id = filters.get('assigned_caller_id')
    if caller_id not in (None, ''):
        try:
            qs = qs.filter(assigned_caller_id=int(caller_id))
        except (TypeError, ValueError):
            pass

    source_q = (filters.get('source') or '').strip()
    if source_q:
        qs = qs.filter(source__icontains=source_q)

    search_q = (filters.get('q') or '').strip()
    if search_q:
        qs = qs.filter(
            Q(name__icontains=search_q)
            | Q(phone__icontains=search_q)
            | Q(email__icontains=search_q)
            | Q(location__icontains=search_q)
            | Q(campaign__icontains=search_q)
        )

    lead_ids = filters.get('lead_ids') or []
    if isinstance(lead_ids, str):
        lead_ids = [int(x) for x in lead_ids.split(',') if x.strip().isdigit()]
    if lead_ids:
        qs = qs.filter(pk__in=lead_ids)

    return qs.order_by('-ai_score', '-updated_at')


def preview_audience_reach(filters: dict | None, user=None) -> dict:
    qs = build_audience_queryset(filters, user=user)
    total = qs.count()
    opted_out_wa_phones = set(
        ContactPreference.objects.filter(whatsapp_opted_out=True)
        .exclude(phone_normalized='')
        .values_list('phone_normalized', flat=True)
    )
    opted_out_wa_leads = set(
        ContactPreference.objects.filter(whatsapp_opted_out=True, lead_id__isnull=False)
        .values_list('lead_id', flat=True)
    )
    opted_out_em_addrs = set(
        ContactPreference.objects.filter(email_opted_out=True)
        .exclude(email_normalized='')
        .values_list('email_normalized', flat=True)
    )
    opted_out_em_leads = set(
        ContactPreference.objects.filter(email_opted_out=True, lead_id__isnull=False)
        .values_list('lead_id', flat=True)
    )

    wa_reachable = 0
    email_reachable = 0
    wa_opted_out = 0
    email_opted_out = 0
    seen_phones = set()
    seen_emails = set()

    for lead_id, phone, email in qs.values_list('pk', 'phone', 'email').iterator(chunk_size=1000):
        np = _safe_normalize_phone(phone)
        if np and np not in seen_phones:
            seen_phones.add(np)
            if lead_id in opted_out_wa_leads or np in opted_out_wa_phones:
                wa_opted_out += 1
            else:
                wa_reachable += 1
        ne = _safe_normalize_email(email)
        if ne and '@' in ne and ne not in seen_emails:
            seen_emails.add(ne)
            if lead_id in opted_out_em_leads or ne in opted_out_em_addrs:
                email_opted_out += 1
            else:
                email_reachable += 1

    return {
        'total_leads': total,
        'whatsapp_reachable': wa_reachable,
        'email_reachable': email_reachable,
        'whatsapp_opted_out': wa_opted_out,
        'email_opted_out': email_opted_out,
    }


def _create_message_log_entry(
    *,
    channel: str,
    mode: str,
    lead=None,
    campaign=None,
    automation_rule=None,
    template=None,
    media_asset=None,
    recipient_name: str = '',
    recipient_phone: str = '',
    recipient_email: str = '',
    subject: str = '',
    body_text: str = '',
    body_html: str = '',
    image_url: str = '',
    video_url: str = '',
    cta_label: str = '',
    cta_url: str = '',
    wa_meta_template_name: str = '',
    wa_meta_language: str = 'en',
    wa_meta_body_vars: list | None = None,
    scheduled_for=None,
    sent_by=None,
    extra_context: dict | None = None,
    config: ChannelConfig | None = None,
) -> MessageLog:
    cfg = config or get_or_init_channel_config(channel)
    base_url = cfg.get_public_base_url()

    # Inherit template defaults when inline fields are left empty
    if template is not None:
        subject = subject or template.subject
        body_text = body_text or template.body_text
        body_html = body_html or template.body_html
        media_asset = media_asset or template.media_asset
        image_url = image_url or template.image_url
        video_url = video_url or template.video_url
        cta_label = cta_label or template.cta_label
        cta_url = cta_url or template.cta_url
        wa_meta_template_name = wa_meta_template_name or template.wa_meta_template_name
        wa_meta_language = wa_meta_language or template.wa_meta_language or 'en'
        if wa_meta_body_vars is None:
            wa_meta_body_vars = template.wa_meta_body_vars or []

    m_type, m_url, resolved_img, resolved_vid = resolve_media_fields(
        media_asset=media_asset, image_url=image_url, video_url=video_url, base_url=base_url,
    )

    ctx_extra = dict(extra_context or {})
    if resolved_vid:
        ctx_extra.setdefault('video_url', resolved_vid)
    if cta_url:
        ctx_extra.setdefault('cta_url', cta_url)
    ctx = build_lead_context(lead=lead, user=sent_by, extra=ctx_extra)
    if recipient_name:
        ctx['student_name'] = recipient_name
        ctx['name'] = recipient_name

    rendered_subject = render_message_text(subject, ctx)
    rendered_text = render_message_text(body_text, ctx)
    rendered_custom_html = render_message_text(body_html, ctx) if body_html else ''
    rendered_cta_url = render_message_text(cta_url, ctx) if cta_url else ''
    rendered_video_url = render_message_text(resolved_vid, ctx) if resolved_vid else ''

    meta_params = [str(ctx.get(var_name, '')) for var_name in (wa_meta_body_vars or [])]

    final_name = recipient_name or (lead.name if lead else '')
    final_phone = recipient_phone or (lead.phone if lead else '')
    final_email = recipient_email or (lead.email if lead else '')

    log = MessageLog(
        channel=channel,
        direction=MessageLog.Direction.OUTBOUND,
        mode=mode,
        lead=lead,
        campaign=campaign,
        automation_rule=automation_rule,
        template=template,
        media_asset=media_asset,
        recipient_name=final_name[:200],
        recipient_phone=final_phone[:32],
        recipient_email=final_email[:254],
        subject=rendered_subject[:240],
        body_text=rendered_text,
        media_type=m_type,
        media_url=m_url[:500],
        video_url=rendered_video_url[:500],
        cta_label=(cta_label or '')[:80],
        cta_url=rendered_cta_url[:500],
        wa_meta_template_name=(wa_meta_template_name or '')[:120],
        wa_meta_language=(wa_meta_language or 'en')[:20],
        wa_meta_params=meta_params,
        provider_name=cfg.provider,
        status=MessageLog.Status.QUEUED,
        scheduled_for=scheduled_for or timezone.now(),
        sent_by=sent_by,
    )

    if channel == MessageLog.Channel.EMAIL:
        log.body_html = build_branded_email_html(
            subject=rendered_subject or cfg.from_name or 'Vaani Admissions',
            body_text=rendered_text,
            body_html=rendered_custom_html,
            brand_name=cfg.from_name or 'Vaani Admissions',
            image_url=resolved_img,
            video_url=rendered_video_url,
            cta_label=cta_label,
            cta_url=rendered_cta_url,
            tracking_token=log.tracking_token,
            base_url=base_url,
            include_tracking=True,
        )

    log.save()
    return log


def dispatch_message_log(log: MessageLog) -> MessageLog:
    """Executes delivery of a single MessageLog through its configured provider, updating status & retries."""
    cfg = get_or_init_channel_config(log.channel)

    if not cfg.is_enabled:
        log.status = MessageLog.Status.SKIPPED
        log.error_code = 'CHANNEL_DISABLED'
        log.error_message = f'{cfg.get_channel_display()} channel is currently disabled in Provider Settings.'
        log.save(update_fields=['status', 'error_code', 'error_message', 'updated_at'])
        if log.campaign_id:
            refresh_campaign_counters(log.campaign)
        return log

    if log.mode != MessageLog.Mode.TEST and is_contact_opted_out(
        log.channel, lead=log.lead, phone=log.recipient_phone, email=log.recipient_email,
    ):
        log.status = MessageLog.Status.SKIPPED
        log.error_code = 'OPTED_OUT'
        log.error_message = 'Recipient opted out of this channel.'
        log.save(update_fields=['status', 'error_code', 'error_message', 'updated_at'])
        if log.campaign_id:
            refresh_campaign_counters(log.campaign)
        return log

    # Daily cap guard (skipped for manual TEST sends)
    if log.mode != MessageLog.Mode.TEST and cfg.daily_limit:
        today_start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        sent_today = MessageLog.objects.filter(
            channel=log.channel,
            direction=MessageLog.Direction.OUTBOUND,
            sent_at__gte=today_start,
        ).count()
        if sent_today >= cfg.daily_limit:
            log.status = MessageLog.Status.QUEUED
            log.next_retry_at = today_start + timedelta(days=1, minutes=5)
            log.scheduled_for = log.next_retry_at
            log.error_code = 'DAILY_LIMIT_REACHED'
            log.error_message = f'Daily sending cap ({cfg.daily_limit}) reached; deferred to tomorrow.'
            log.save(update_fields=['status', 'next_retry_at', 'scheduled_for', 'error_code', 'error_message', 'updated_at'])
            return log

    provider = get_whatsapp_provider(cfg) if log.channel == MessageLog.Channel.WHATSAPP else get_email_provider(cfg)
    log.attempts = (log.attempts or 0) + 1
    log.provider_name = provider.name
    log.status = MessageLog.Status.SENDING
    log.save(update_fields=['attempts', 'provider_name', 'status', 'updated_at'])

    result = provider.send(log)
    now = timezone.now()

    if result.ok:
        log.provider_message_id = result.provider_message_id[:180]
        log.sent_at = now
        if result.status == 'DELIVERED':
            log.status = MessageLog.Status.DELIVERED
            log.delivered_at = now
        else:
            log.status = MessageLog.Status.SENT
        log.error_code = ''
        log.error_message = ''
        log.next_retry_at = None
        meta = dict(log.metadata or {})
        meta['provider_response'] = result.raw_response
        log.metadata = meta
        log.save(update_fields=[
            'provider_message_id', 'sent_at', 'delivered_at', 'status',
            'error_code', 'error_message', 'next_retry_at', 'metadata', 'updated_at',
        ])

        # Record ActivityLog for Lead Timeline visibility (never collides with manual WHATSAPP_INITIATED)
        if log.lead_id:
            try:
                verb = (
                    ActivityLog.Verb.WHATSAPP_SENT
                    if log.channel == MessageLog.Channel.WHATSAPP
                    else ActivityLog.Verb.EMAIL_SENT
                )
                mode_lbl = log.get_mode_display()
                summary_txt = (log.subject or log.body_text or '')[:120].replace('\n', ' ')
                ActivityLog.objects.create(
                    actor=log.sent_by,
                    lead=log.lead,
                    verb=verb,
                    description=f'{log.get_channel_display()} sent ({mode_lbl}, {provider.name}): {summary_txt}'[:300],
                )
            except Exception:
                logger.warning('Could not create ActivityLog for MessageLog #%s', log.pk)

        if log.automation_rule_id:
            AutomationRule.objects.filter(pk=log.automation_rule_id).update(
                sent_count=models_f_inc('sent_count'),
            )
    else:
        log.error_code = (result.error_code or 'SEND_FAILED')[:80]
        log.error_message = (result.error_message or 'Unknown provider error')[:1000]
        meta = dict(log.metadata or {})
        meta['last_error_response'] = result.raw_response
        log.metadata = meta
        if result.retryable and log.attempts < (log.max_attempts or 3):
            backoff_minutes = 2 ** log.attempts  # 2m, 4m, 8m
            log.status = MessageLog.Status.QUEUED
            log.next_retry_at = now + timedelta(minutes=backoff_minutes)
            log.scheduled_for = log.next_retry_at
        else:
            log.status = MessageLog.Status.FAILED
            log.next_retry_at = None
        log.save(update_fields=[
            'status', 'error_code', 'error_message', 'next_retry_at', 'scheduled_for', 'metadata', 'updated_at',
        ])

    if log.campaign_id:
        refresh_campaign_counters(log.campaign)
    return log


def models_f_inc(field_name: str):
    from django.db.models import F
    return F(field_name) + 1


def send_direct_message(
    *,
    channel: str,
    sent_by=None,
    lead=None,
    recipient_name: str = '',
    recipient_phone: str = '',
    recipient_email: str = '',
    template: MessageTemplate | None = None,
    subject: str = '',
    body_text: str = '',
    body_html: str = '',
    media_asset: MediaAsset | None = None,
    image_url: str = '',
    video_url: str = '',
    cta_label: str = '',
    cta_url: str = '',
    wa_meta_template_name: str = '',
    wa_meta_language: str = 'en',
    dispatch_now: bool = True,
) -> list[MessageLog]:
    """Sends a 1:1 WhatsApp, Email, or Dual-Channel message (with optional image/video/document)."""
    channels = (
        [MessageLog.Channel.WHATSAPP, MessageLog.Channel.EMAIL]
        if channel == 'BOTH'
        else [channel]
    )
    created_logs = []
    for ch in channels:
        dest_phone = recipient_phone or (lead.phone if lead else '')
        dest_email = recipient_email or (lead.email if lead else '')
        if ch == MessageLog.Channel.WHATSAPP and not _safe_normalize_phone(dest_phone):
            if channel == 'BOTH':
                continue
            raise ValidationError('A valid phone number is required to send WhatsApp.')
        if ch == MessageLog.Channel.EMAIL and not _safe_normalize_email(dest_email):
            if channel == 'BOTH':
                continue
            raise ValidationError('A valid email address is required to send Email.')

        log = _create_message_log_entry(
            channel=ch,
            mode=MessageLog.Mode.DIRECT,
            lead=lead,
            template=template,
            media_asset=media_asset,
            recipient_name=recipient_name,
            recipient_phone=dest_phone,
            recipient_email=dest_email,
            subject=subject,
            body_text=body_text,
            body_html=body_html,
            image_url=image_url,
            video_url=video_url,
            cta_label=cta_label,
            cta_url=cta_url,
            wa_meta_template_name=wa_meta_template_name,
            wa_meta_language=wa_meta_language,
            sent_by=sent_by,
        )
        if dispatch_now:
            dispatch_message_log(log)
        created_logs.append(log)

    if not created_logs:
        raise ValidationError('Recipient has neither a valid phone nor email for the selected channel(s).')
    return created_logs


def refresh_campaign_counters(campaign: Campaign) -> Campaign:
    counts = dict(
        MessageLog.objects.filter(campaign=campaign)
        .values_list('status')
        .annotate(c=Count('pk'))
    )
    campaign.total_recipients = sum(counts.values())
    campaign.queued_count = counts.get(MessageLog.Status.QUEUED, 0) + counts.get(MessageLog.Status.SENDING, 0)
    campaign.sent_count = counts.get(MessageLog.Status.SENT, 0)
    campaign.delivered_count = counts.get(MessageLog.Status.DELIVERED, 0)
    campaign.read_count = counts.get(MessageLog.Status.READ, 0)
    campaign.opened_count = counts.get(MessageLog.Status.OPENED, 0)
    campaign.clicked_count = counts.get(MessageLog.Status.CLICKED, 0)
    campaign.failed_count = counts.get(MessageLog.Status.FAILED, 0)
    campaign.skipped_count = counts.get(MessageLog.Status.SKIPPED, 0)

    update_fields = [
        'total_recipients', 'queued_count', 'sent_count', 'delivered_count',
        'read_count', 'opened_count', 'clicked_count', 'failed_count', 'skipped_count', 'updated_at',
    ]
    if campaign.status == Campaign.Status.RUNNING and campaign.queued_count == 0 and campaign.total_recipients > 0:
        campaign.status = Campaign.Status.COMPLETED
        campaign.completed_at = timezone.now()
        update_fields.extend(['status', 'completed_at'])
    campaign.save(update_fields=update_fields)
    return campaign


def launch_campaign(campaign: Campaign, *, user=None, dispatch_inline_limit: int = 25) -> Campaign:
    """Expands audience filters, creates deduplicated queued MessageLog rows, and starts/schedules dispatch."""
    now = timezone.now()
    channels = (
        [MessageLog.Channel.WHATSAPP, MessageLog.Channel.EMAIL]
        if campaign.channel == Campaign.Channel.BOTH
        else [campaign.channel]
    )
    is_future = bool(campaign.scheduled_at and campaign.scheduled_at > now + timedelta(seconds=30))
    sched_time = campaign.scheduled_at if is_future else now

    leads_qs = build_audience_queryset(campaign.audience_filters, user=user)
    seen_wa = set()
    seen_em = set()

    # Load existing configs once
    configs = {ch: get_or_init_channel_config(ch) for ch in channels}

    created_count = 0
    for lead in leads_qs.iterator(chunk_size=500):
        for ch in channels:
            if ch == MessageLog.Channel.WHATSAPP:
                np = _safe_normalize_phone(lead.phone)
                if not np or np in seen_wa:
                    continue
                seen_wa.add(np)
            else:
                ne = _safe_normalize_email(lead.email)
                if not ne or '@' not in ne or ne in seen_em:
                    continue
                seen_em.add(ne)

            _create_message_log_entry(
                channel=ch,
                mode=MessageLog.Mode.CAMPAIGN,
                lead=lead,
                campaign=campaign,
                template=campaign.template,
                media_asset=campaign.media_asset,
                subject=campaign.subject,
                body_text=campaign.body_text,
                body_html=campaign.body_html,
                image_url=campaign.image_url,
                video_url=campaign.video_url,
                cta_label=campaign.cta_label,
                cta_url=campaign.cta_url,
                wa_meta_template_name=campaign.wa_meta_template_name,
                wa_meta_language=campaign.wa_meta_language,
                scheduled_for=sched_time,
                sent_by=user or campaign.created_by,
                config=configs[ch],
            )
            created_count += 1

    # Optional extra manual recipients ("Name, phone_or_email" lines)
    extra_raw = (campaign.audience_filters or {}).get('extra_recipients') or ''
    if isinstance(extra_raw, str) and extra_raw.strip():
        for line in extra_raw.splitlines():
            parts = [p.strip() for p in line.split(',') if p.strip()]
            if not parts:
                continue
            r_name = parts[0] if len(parts) > 1 else ''
            r_val = parts[-1]
            for ch in channels:
                if ch == MessageLog.Channel.EMAIL and '@' in r_val:
                    ne = _safe_normalize_email(r_val)
                    if ne in seen_em:
                        continue
                    seen_em.add(ne)
                    _create_message_log_entry(
                        channel=ch, mode=MessageLog.Mode.CAMPAIGN, campaign=campaign,
                        template=campaign.template, media_asset=campaign.media_asset,
                        recipient_name=r_name, recipient_email=ne,
                        subject=campaign.subject, body_text=campaign.body_text, body_html=campaign.body_html,
                        image_url=campaign.image_url, video_url=campaign.video_url,
                        cta_label=campaign.cta_label, cta_url=campaign.cta_url,
                        scheduled_for=sched_time, sent_by=user or campaign.created_by, config=configs[ch],
                    )
                    created_count += 1
                elif ch == MessageLog.Channel.WHATSAPP and '@' not in r_val:
                    np = _safe_normalize_phone(r_val)
                    if not np or np in seen_wa:
                        continue
                    seen_wa.add(np)
                    _create_message_log_entry(
                        channel=ch, mode=MessageLog.Mode.CAMPAIGN, campaign=campaign,
                        template=campaign.template, media_asset=campaign.media_asset,
                        recipient_name=r_name, recipient_phone=np,
                        subject=campaign.subject, body_text=campaign.body_text, body_html=campaign.body_html,
                        image_url=campaign.image_url, video_url=campaign.video_url,
                        cta_label=campaign.cta_label, cta_url=campaign.cta_url,
                        wa_meta_template_name=campaign.wa_meta_template_name,
                        wa_meta_language=campaign.wa_meta_language,
                        scheduled_for=sched_time, sent_by=user or campaign.created_by, config=configs[ch],
                    )
                    created_count += 1

    if created_count == 0:
        campaign.status = Campaign.Status.FAILED
        campaign.save(update_fields=['status', 'updated_at'])
        return refresh_campaign_counters(campaign)

    if is_future:
        campaign.status = Campaign.Status.SCHEDULED
        campaign.save(update_fields=['status', 'updated_at'])
        return refresh_campaign_counters(campaign)

    campaign.status = Campaign.Status.RUNNING
    campaign.started_at = now
    campaign.save(update_fields=['status', 'started_at', 'updated_at'])
    refresh_campaign_counters(campaign)

    # Dispatch initial chunk immediately so small campaigns finish synchronously & show instant feedback!
    if dispatch_inline_limit > 0:
        process_pending_queue(limit=dispatch_inline_limit, campaign_id=campaign.pk)
    return refresh_campaign_counters(campaign)


def process_pending_queue(*, limit: int = 50, campaign_id: int | None = None) -> dict:
    """Claims and dispatches due QUEUED messages safely using PostgreSQL skip_locked."""
    now = timezone.now()

    # Promote due SCHEDULED campaigns into RUNNING automatically
    Campaign.objects.filter(
        status=Campaign.Status.SCHEDULED,
        scheduled_at__lte=now,
    ).update(status=Campaign.Status.RUNNING, started_at=now)

    select_kwargs = {'skip_locked': True, 'of': ('self',)} if connection.features.has_select_for_update_skip_locked else {}
    processed = 0
    sent_ok = 0
    failed = 0
    skipped = 0

    for _ in range(max(1, int(limit))):
        with transaction.atomic():
            inactive_campaign_ids = Campaign.objects.filter(
                status__in=[Campaign.Status.PAUSED, Campaign.Status.CANCELLED],
            ).values('pk')
            qs = (
                MessageLog.objects
                .select_for_update(**select_kwargs)
                .filter(
                    status=MessageLog.Status.QUEUED,
                    scheduled_for__lte=timezone.now(),
                )
                .exclude(campaign_id__in=inactive_campaign_ids)
                .order_by('scheduled_for', 'pk')
            )
            if campaign_id is not None:
                qs = qs.filter(campaign_id=campaign_id)
            log = qs.first()
            if log is None:
                break
            log.status = MessageLog.Status.SENDING
            log.save(update_fields=['status', 'updated_at'])
            log_pk = log.pk

        item = MessageLog.objects.select_related('lead', 'campaign', 'media_asset', 'template', 'sent_by').get(pk=log_pk)
        dispatch_message_log(item)
        processed += 1
        if item.status in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED}:
            sent_ok += 1
        elif item.status == MessageLog.Status.SKIPPED:
            skipped += 1
        elif item.status == MessageLog.Status.FAILED:
            failed += 1

    return {'processed': processed, 'sent': sent_ok, 'failed': failed, 'skipped': skipped}


def _rule_matches_conditions(rule: AutomationRule, lead: Lead, context_extra: dict) -> bool:
    cond = rule.conditions if isinstance(rule.conditions, dict) else {}
    target_status = (cond.get('target_status') or '').strip().upper()
    if target_status and (lead.status or '').upper() != target_status:
        return False
    target_outcome = (cond.get('target_outcome') or '').strip().upper()
    if target_outcome and (context_extra.get('outcome') or '').upper() != target_outcome:
        return False
    service_id = cond.get('service_id')
    if service_id not in (None, '') and str(lead.service_type_id or '') != str(service_id):
        return False
    min_score = cond.get('min_score')
    if min_score not in (None, ''):
        try:
            if (lead.ai_score or 0) < int(min_score):
                return False
        except (TypeError, ValueError):
            pass
    source_contains = (cond.get('source_contains') or '').strip().lower()
    if source_contains and source_contains not in (lead.source or '').lower():
        return False
    return True


def trigger_automations_for_event(trigger: str, lead: Lead, *, actor=None, context_extra: dict | None = None) -> int:
    """Evaluates active AutomationRules for a CRM lifecycle event and queues/dispatches matching auto-messages."""
    if lead is None or (lead.status in BLOCKED_CONTACT_OUTCOMES and trigger != AutomationRule.Trigger.ADMISSION_CREATED):
        return 0
    rules = list(
        AutomationRule.objects.select_related('template', 'template__media_asset')
        .filter(trigger=trigger, is_active=True)
    )
    if not rules:
        return 0

    extra = dict(context_extra or {})
    now = timezone.now()
    queued_total = 0

    for rule in rules:
        if not _rule_matches_conditions(rule, lead, extra):
            continue

        # Anti-spam cooldown check per (rule, lead)
        if rule.cooldown_hours and rule.cooldown_hours > 0:
            cutoff = now - timedelta(hours=rule.cooldown_hours)
            if MessageLog.objects.filter(
                automation_rule=rule, lead=lead, created_at__gte=cutoff,
            ).exists():
                continue

        channels = (
            [MessageLog.Channel.WHATSAPP, MessageLog.Channel.EMAIL]
            if rule.channel == AutomationRule.Channel.BOTH
            else [rule.channel]
        )
        fired_for_rule = False
        for ch in channels:
            if ch == MessageLog.Channel.WHATSAPP and not _safe_normalize_phone(lead.phone):
                continue
            if ch == MessageLog.Channel.EMAIL and not _safe_normalize_email(lead.email):
                continue
            if is_contact_opted_out(ch, lead=lead):
                continue

            cfg = get_or_init_channel_config(ch)
            sched = now + timedelta(minutes=int(rule.delay_minutes or 0))
            if rule.respect_quiet_hours:
                sched = compute_next_allowed_time(cfg, sched)

            log = _create_message_log_entry(
                channel=ch,
                mode=MessageLog.Mode.AUTOMATION,
                lead=lead,
                automation_rule=rule,
                template=rule.template,
                scheduled_for=sched,
                sent_by=actor,
                extra_context=extra,
                config=cfg,
            )
            fired_for_rule = True
            queued_total += 1
            # Instant dispatch when delay == 0 and scheduled <= now!
            if rule.delay_minutes == 0 and sched <= timezone.now() + timedelta(seconds=2):
                dispatch_message_log(log)

        if fired_for_rule:
            AutomationRule.objects.filter(pk=rule.pk).update(
                triggered_count=models_f_inc('triggered_count'),
                last_triggered_at=now,
            )
    return queued_total


def send_channel_test(channel: str, destination: str, user) -> MessageLog:
    """Sends a live diagnostic test message (with sample image/video card) and updates ChannelConfig health."""
    cfg = get_or_init_channel_config(channel)
    dest = (destination or '').strip()
    if channel == MessageLog.Channel.WHATSAPP:
        log = _create_message_log_entry(
            channel=channel,
            mode=MessageLog.Mode.TEST,
            recipient_name=user.get_full_name() or user.username,
            recipient_phone=dest,
            body_text=(
                f'Hello {user.get_full_name() or user.username}! '
                f'This is a live Vaani CRM WhatsApp integration test via [{cfg.provider}]. '
                f'Everything is connected and ready for bulk & automated campaigns.'
            ),
            sent_by=user,
            config=cfg,
        )
    else:
        log = _create_message_log_entry(
            channel=channel,
            mode=MessageLog.Mode.TEST,
            recipient_name=user.get_full_name() or user.username,
            recipient_email=dest,
            subject='Vaani CRM — Live Email Integration Verification',
            body_text=(
                f'Hello {user.get_full_name() or user.username},\n\n'
                f'Your Vaani CRM Email integration ({cfg.provider}) is connected and working properly.\n\n'
                f'You can now send 1:1 messages, branded HTML campaigns, images, video link cards, and automated workflows.'
            ),
            cta_label='Open Vaani CRM',
            cta_url=cfg.get_public_base_url(),
            sent_by=user,
            config=cfg,
        )

    dispatch_message_log(log)
    ok = log.status in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED}
    cfg.last_tested_at = timezone.now()
    cfg.last_test_ok = ok
    cfg.last_test_message = (
        f'OK ({log.provider_message_id})' if ok else f'Failed: {log.error_code} — {log.error_message[:220]}'
    )
    cfg.save(update_fields=['last_tested_at', 'last_test_ok', 'last_test_message', 'updated_at'])
    return log


def verify_meta_webhook_signature(raw_body: bytes, signature_header: str, app_secret: str) -> bool:
    if not app_secret:
        return True  # Allow unsigned test deliveries ONLY when no WHATSAPP_APP_SECRET is configured
    if not signature_header or not signature_header.startswith('sha256='):
        return False
    expected = 'sha256=' + hmac.new(app_secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())


def process_meta_whatsapp_webhook(payload: dict) -> dict:
    """Processes Meta WhatsApp Cloud API delivery receipts (sent/delivered/read/failed) & inbound replies."""
    updated_statuses = 0
    inbound_logged = 0
    opt_outs = 0
    now = timezone.now()

    for entry in (payload.get('entry') or []):
        for change in (entry.get('changes') or []):
            val = change.get('value') or {}

            # 1. Delivery / Read / Failed Status Receipts
            for st in (val.get('statuses') or []):
                wamid = str(st.get('id') or '').strip()
                raw_status = str(st.get('status') or '').lower()
                if not wamid:
                    continue
                log = MessageLog.objects.filter(provider_message_id=wamid).first()
                if not log:
                    continue
                changed = False
                if raw_status == 'sent' and log.status == MessageLog.Status.QUEUED:
                    log.status = MessageLog.Status.SENT
                    log.sent_at = log.sent_at or now
                    changed = True
                elif raw_status == 'delivered' and log.status in {MessageLog.Status.QUEUED, MessageLog.Status.SENT}:
                    log.status = MessageLog.Status.DELIVERED
                    log.delivered_at = now
                    changed = True
                elif raw_status == 'read':
                    log.status = MessageLog.Status.READ
                    log.delivered_at = log.delivered_at or now
                    log.read_at = now
                    changed = True
                elif raw_status == 'failed':
                    errors = st.get('errors') or []
                    err0 = errors[0] if errors and isinstance(errors[0], dict) else {}
                    log.status = MessageLog.Status.FAILED
                    log.error_code = str(err0.get('code') or 'WEBHOOK_FAILED')[:80]
                    log.error_message = str(err0.get('title') or err0.get('message') or 'Delivery failed')[:500]
                    changed = True
                if changed:
                    log.save()
                    if log.campaign_id:
                        refresh_campaign_counters(log.campaign)
                    updated_statuses += 1

            # 2. Inbound Customer Replies (opens 24-hour Meta service window + auto STOP opt-out!)
            contacts_by_wa = {
                str(c.get('wa_id') or ''): (c.get('profile') or {}).get('name', '')
                for c in (val.get('contacts') or [])
                if isinstance(c, dict)
            }
            for msg in (val.get('messages') or []):
                from_phone = _safe_normalize_phone(str(msg.get('from') or ''))
                msg_id = str(msg.get('id') or '')
                msg_type = str(msg.get('type') or 'text')
                text_body = ''
                if msg_type == 'text':
                    text_body = ((msg.get('text') or {}).get('body') or '').strip()
                elif msg_type == 'button':
                    text_body = ((msg.get('button') or {}).get('text') or '').strip()
                else:
                    text_body = f'[{msg_type.upper()} message received]'

                # Match lead by last 10 digits
                lead = None
                if len(from_phone) >= 10:
                    lead = Lead.objects.filter(phone__endswith=from_phone[-10:]).order_by('-updated_at').first()

                # Update 24h Meta customer service window
                pref = ContactPreference.objects.filter(
                    Q(lead=lead) if lead else Q(phone_normalized=from_phone)
                ).first()
                if pref is None:
                    pref = ContactPreference(lead=lead, phone_normalized=from_phone)
                pref.last_inbound_whatsapp_at = now
                if text_body.strip().lower() in OPT_OUT_KEYWORDS:
                    pref.whatsapp_opted_out = True
                    pref.opted_out_reason = f'Inbound WhatsApp reply: {text_body[:80]}'
                    pref.opted_out_at = now
                    opt_outs += 1
                pref.save()

                if not (msg_id and MessageLog.objects.filter(provider_message_id=msg_id).exists()):
                    MessageLog.objects.create(
                        channel=MessageLog.Channel.WHATSAPP,
                        direction=MessageLog.Direction.INBOUND,
                        mode=MessageLog.Mode.DIRECT,
                        lead=lead,
                        recipient_name=contacts_by_wa.get(str(msg.get('from') or ''), lead.name if lead else '')[:200],
                        recipient_phone=from_phone,
                        body_text=text_body[:4000],
                        provider_name='meta_cloud',
                        provider_message_id=msg_id[:180],
                        status=MessageLog.Status.RECEIVED,
                        sent_at=now,
                        delivered_at=now,
                        metadata={'raw_inbound': msg},
                    )
                    inbound_logged += 1

    return {
        'updated_statuses': updated_statuses,
        'inbound_logged': inbound_logged,
        'opt_outs': opt_outs,
    }
