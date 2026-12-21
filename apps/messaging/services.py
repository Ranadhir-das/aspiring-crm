import csv
from datetime import timedelta
import hashlib
import hmac
import io
import logging
import re
import uuid
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import Count, F, Q
from django.utils import timezone
from django.utils.text import slugify

from apps.accounts.models import User
from apps.activity.models import ActivityLog
from apps.leads.courses import BLOCKED_CONTACT_OUTCOMES
from apps.leads.models import Lead
from apps.leads.whatsapp_service import build_whatsapp_urls, normalize_phone_for_whatsapp, user_can_access_lead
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
from .providers.whatsapp import MetaCloudWhatsAppProvider
from .rendering import build_branded_email_html, build_lead_context, render_message_text

logger = logging.getLogger(__name__)

OPT_OUT_KEYWORDS = {'stop', 'unsubscribe', 'cancel', 'optout', 'opt out', 'quit', 'end'}
OPT_IN_KEYWORDS = {'start', 'unstop', 'subscribe', 'optin', 'opt in', 'resume'}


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


def _excel_safe(val):
    if val is None:
        return ''
    s = str(val)
    if s and s[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + s
    return s


def _is_manager_user(user) -> bool:
    return bool(user and getattr(user, 'is_authenticated', False) and getattr(user, 'role', '') in {
        User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.MANAGER,
    })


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
    if lead is not None and not pref.lead_id:
        pref.lead = lead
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


def record_contact_opt_in(channel: str, *, lead=None, phone: str = '', email: str = ''):
    """Re-subscribes an opted-out contact (via CRM manager toggle or inbound START keyword)."""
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
        return None
    prefs = list(ContactPreference.objects.filter(q))
    for pref in prefs:
        if channel == MessageLog.Channel.WHATSAPP:
            pref.whatsapp_opted_out = False
        else:
            pref.email_opted_out = False
        if not pref.whatsapp_opted_out and not pref.email_opted_out:
            pref.opted_out_reason = ''
            pref.opted_out_at = None
        pref.save()
    return prefs[0] if prefs else None


def get_contact_whatsapp_state(*, lead=None, phone: str = '') -> dict:
    """Returns 24h Meta Customer Service Window state and opt-out compliance for a lead/phone."""
    norm_phone = _safe_normalize_phone(phone or (lead.phone if lead else ''))
    q = Q()
    if lead is not None:
        q |= Q(lead=lead)
    if norm_phone:
        q |= Q(phone_normalized=norm_phone)
    prefs = list(ContactPreference.objects.filter(q)) if q else []

    opted_out = any(p.whatsapp_opted_out for p in prefs)
    opted_out_reason = next((p.opted_out_reason for p in prefs if p.whatsapp_opted_out and p.opted_out_reason), '')
    inbound_times = [p.last_inbound_whatsapp_at for p in prefs if p.last_inbound_whatsapp_at]
    last_inbound = max(inbound_times) if inbound_times else None

    secs_left = 0
    if last_inbound:
        secs_left = max(0, int(86400 - (timezone.now() - last_inbound).total_seconds()))

    if secs_left > 0:
        hrs = secs_left // 3600
        mins = (secs_left % 3600) // 60
        window_label = f'24h Window Open · {hrs}h {mins}m left (Freeform OK)'
    else:
        window_label = '24h Window Closed · Approved Template Recommended'

    return {
        'phone_normalized': norm_phone,
        'opted_out': opted_out,
        'opted_out_reason': opted_out_reason,
        'within_24h': secs_left > 0,
        'window_seconds_left': secs_left,
        'window_label': window_label,
        'last_inbound_at': timezone.localtime(last_inbound).strftime('%d %b %Y, %I:%M %p') if last_inbound else '',
    }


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


def parse_bulk_recipients(raw_text: str = '', csv_rows: list | None = None) -> list[dict]:
    """Parses manual paste lines or uploaded CSV rows into normalized recipient dicts with custom variables.

    Supports formats:
      - Headered CSV: Name,Phone,Email,Course,City,Custom1,Custom2
      - Headerless lines: "Aarav Kumar, 9876543210" or "9876543210" or "Priya, priya@example.com"
    """
    entries: list[dict] = []

    if isinstance(csv_rows, list):
        for row in csv_rows:
            if not isinstance(row, dict):
                continue
            phone = _safe_normalize_phone(str(row.get('phone') or row.get('mobile') or row.get('whatsapp') or ''))
            email = _safe_normalize_email(str(row.get('email') or ''))
            name = str(row.get('name') or row.get('student_name') or '').strip()
            if not phone and not ('@' in email):
                continue
            extra = {
                k: str(v).strip()
                for k, v in row.items()
                if k not in {'name', 'phone', 'mobile', 'whatsapp', 'email'} and str(v or '').strip()
            }
            entries.append({'name': name, 'phone': phone, 'email': email, 'extra_context': extra})

    if isinstance(raw_text, str) and raw_text.strip():
        reader = csv.reader(io.StringIO(raw_text.strip()))
        rows = [
            [cell.strip() for cell in r]
            for r in reader
            if any(cell.strip() for cell in r)
        ]
        if rows:
            first_lower = [c.lower().replace(' ', '_') for c in rows[0]]
            header_tokens = {'name', 'student_name', 'phone', 'mobile', 'whatsapp', 'whatsapp_number', 'email', 'course', 'city'}
            has_header = any(col in header_tokens for col in first_lower)
            if has_header:
                headers = first_lower
                data_rows = rows[1:]
                for row in data_rows:
                    row_map = {headers[i]: (row[i] if i < len(row) else '').strip() for i in range(len(headers))}
                    name = row_map.get('name') or row_map.get('student_name') or ''
                    raw_phone = row_map.get('phone') or row_map.get('mobile') or row_map.get('whatsapp') or row_map.get('whatsapp_number') or ''
                    raw_email = row_map.get('email') or ''
                    phone = _safe_normalize_phone(raw_phone)
                    email = _safe_normalize_email(raw_email) if '@' in raw_email else ''
                    if not phone and not email:
                        continue
                    extra = {
                        k: v for k, v in row_map.items()
                        if k not in {'name', 'student_name', 'phone', 'mobile', 'whatsapp', 'whatsapp_number', 'email'} and v
                    }
                    entries.append({'name': name, 'phone': phone, 'email': email, 'extra_context': extra})
            else:
                for parts in rows:
                    clean_parts = [p for p in parts if p]
                    if not clean_parts:
                        continue
                    name = ''
                    phone = ''
                    email = ''
                    extra = {}
                    # Identify phone/email cells flexibly
                    remaining = []
                    for p in clean_parts:
                        if '@' in p and not email:
                            email = _safe_normalize_email(p)
                        elif not phone and _safe_normalize_phone(p) and sum(ch.isdigit() for ch in p) >= 10:
                            phone = _safe_normalize_phone(p)
                        else:
                            remaining.append(p)
                    if remaining:
                        name = remaining[0]
                    if len(remaining) > 1:
                        extra['course'] = remaining[1]
                    if len(remaining) > 2:
                        extra['custom_1'] = remaining[2]
                    if len(remaining) > 3:
                        extra['custom_2'] = remaining[3]
                    if phone or email:
                        entries.append({'name': name, 'phone': phone, 'email': email, 'extra_context': extra})

    return entries


def build_audience_queryset(filters: dict | None, user=None):
    """Builds a scoped Lead queryset from campaign audience filters."""
    filters = filters or {}
    qs = Lead.objects.select_related('assigned_caller', 'service_type', 'import_batch').all()

    # Role scoping: non-management callers only message their own assigned leads
    if user is not None and not _is_manager_user(user):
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
    filters = filters or {}
    audience_mode = (filters.get('audience_mode') or 'crm_segment').strip().lower()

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

    total = 0
    wa_reachable = 0
    email_reachable = 0
    wa_opted_out = 0
    email_opted_out = 0
    seen_phones = set()
    seen_emails = set()

    if audience_mode in {'crm_segment', 'retarget'}:
        use_qs = True
        if audience_mode == 'retarget':
            has_lead_ids = bool(filters.get('lead_ids'))
            use_qs = has_lead_ids
        if use_qs:
            qs = build_audience_queryset(filters, user=user)
            total = qs.count()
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

    # Manual / CSV / retarget-only phone recipients
    extra_entries = parse_bulk_recipients(
        raw_text=str(filters.get('extra_recipients') or ''),
        csv_rows=filters.get('csv_rows') if isinstance(filters.get('csv_rows'), list) else None,
    )
    for item in extra_entries:
        counted = False
        np = item.get('phone') or ''
        if np and np not in seen_phones:
            seen_phones.add(np)
            counted = True
            if np in opted_out_wa_phones:
                wa_opted_out += 1
            else:
                wa_reachable += 1
        ne = item.get('email') or ''
        if ne and '@' in ne and ne not in seen_emails:
            seen_emails.add(ne)
            counted = True
            if ne in opted_out_em_addrs:
                email_opted_out += 1
            else:
                email_reachable += 1
        if counted:
            total += 1

    return {
        'audience_mode': audience_mode,
        'total_leads': total,
        'whatsapp_reachable': wa_reachable,
        'email_reachable': email_reachable,
        'whatsapp_opted_out': wa_opted_out,
        'email_opted_out': email_opted_out,
    }


def _resolve_meta_param_value(var_expr: str, ctx: dict) -> str:
    """Supports `student_name`, `student_name|Student`, or literal fallback text."""
    raw = str(var_expr or '').strip()
    if not raw:
        return '-'
    if '|' in raw:
        key, fallback = raw.split('|', 1)
        key = key.strip()
        val = str(ctx.get(key) or '').strip()
        return val or fallback.strip() or '-'
    if raw in ctx:
        return str(ctx.get(raw) or '')
    return raw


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
        if wa_meta_body_vars is None or len(wa_meta_body_vars) == 0:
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

    meta_params = [_resolve_meta_param_value(var_name, ctx) for var_name in (wa_meta_body_vars or [])]

    final_name = recipient_name or (lead.name if lead else '')
    final_phone = recipient_phone or (lead.phone if lead else '')
    final_email = recipient_email or (lead.email if lead else '')

    initial_meta = {}
    if template is not None and template.header_text:
        initial_meta['rendered_header_text'] = render_message_text(template.header_text, ctx)
    if template is not None and template.footer_text:
        initial_meta['footer_text'] = template.footer_text
    if template is not None and template.buttons:
        initial_meta['buttons'] = template.buttons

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
        metadata=initial_meta,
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
    wa_meta_body_vars: list | None = None,
    dispatch_now: bool = True,
    mode: str = MessageLog.Mode.DIRECT,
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
            mode=mode,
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
            wa_meta_body_vars=wa_meta_body_vars,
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
    replied = MessageLog.objects.filter(campaign=campaign, metadata__replied=True).count()
    campaign.total_recipients = sum(counts.values())
    campaign.queued_count = counts.get(MessageLog.Status.QUEUED, 0) + counts.get(MessageLog.Status.SENDING, 0)
    campaign.sent_count = counts.get(MessageLog.Status.SENT, 0)
    campaign.delivered_count = counts.get(MessageLog.Status.DELIVERED, 0)
    campaign.read_count = counts.get(MessageLog.Status.READ, 0)
    campaign.replied_count = replied
    campaign.opened_count = counts.get(MessageLog.Status.OPENED, 0)
    campaign.clicked_count = counts.get(MessageLog.Status.CLICKED, 0)
    campaign.failed_count = counts.get(MessageLog.Status.FAILED, 0)
    campaign.skipped_count = counts.get(MessageLog.Status.SKIPPED, 0)

    update_fields = [
        'total_recipients', 'queued_count', 'sent_count', 'delivered_count',
        'read_count', 'replied_count', 'opened_count', 'clicked_count', 'failed_count', 'skipped_count', 'updated_at',
    ]
    if campaign.status == Campaign.Status.RUNNING and campaign.queued_count == 0 and campaign.total_recipients > 0:
        campaign.status = Campaign.Status.COMPLETED
        campaign.completed_at = timezone.now()
        update_fields.extend(['status', 'completed_at'])
    campaign.save(update_fields=update_fields)
    return campaign


def launch_campaign(campaign: Campaign, *, user=None, dispatch_inline_limit: int = 25) -> Campaign:
    """Expands audience filters safely (crm_segment / csv_manual / retarget), creates deduplicated MessageLog rows, and dispatches."""
    now = timezone.now()
    channels = (
        [MessageLog.Channel.WHATSAPP, MessageLog.Channel.EMAIL]
        if campaign.channel == Campaign.Channel.BOTH
        else [campaign.channel]
    )
    filters = campaign.audience_filters if isinstance(campaign.audience_filters, dict) else {}
    audience_mode = (filters.get('audience_mode') or 'crm_segment').strip().lower()

    is_future = bool(campaign.scheduled_at and campaign.scheduled_at > now + timedelta(seconds=30))
    sched_time = campaign.scheduled_at if is_future else now
    respect_quiet = bool(filters.get('respect_quiet_hours'))

    # Load existing configs once
    configs = {ch: get_or_init_channel_config(ch) for ch in channels}
    channel_sched = {
        ch: (compute_next_allowed_time(configs[ch], sched_time) if respect_quiet else sched_time)
        for ch in channels
    }
    if any(dt > now + timedelta(seconds=30) for dt in channel_sched.values()):
        is_future = True

    body_vars = campaign.wa_meta_body_vars or (campaign.template.wa_meta_body_vars if campaign.template_id and campaign.template else [])

    seen_wa = set()
    seen_em = set()
    created_count = 0

    # 1. CRM Lead segment (skipped when audience_mode == 'csv_manual' so tests/CSV uploads NEVER blast all CRM leads!)
    if audience_mode in {'crm_segment', 'retarget'}:
        use_qs = True
        if audience_mode == 'retarget' and not filters.get('lead_ids'):
            use_qs = False
        if use_qs:
            leads_qs = build_audience_queryset(filters, user=user)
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
                        wa_meta_body_vars=body_vars,
                        scheduled_for=channel_sched[ch],
                        sent_by=user or campaign.created_by,
                        config=configs[ch],
                    )
                    created_count += 1

    # 2. Manual paste / CSV upload / retarget extra numbers (supports custom CSV columns like course, city, custom_1!)
    extra_entries = parse_bulk_recipients(
        raw_text=str(filters.get('extra_recipients') or ''),
        csv_rows=filters.get('csv_rows') if isinstance(filters.get('csv_rows'), list) else None,
    )
    for item in extra_entries:
        r_name = item.get('name') or ''
        r_phone = item.get('phone') or ''
        r_email = item.get('email') or ''
        r_extra = item.get('extra_context') or {}
        for ch in channels:
            if ch == MessageLog.Channel.EMAIL and r_email and '@' in r_email:
                if r_email in seen_em:
                    continue
                seen_em.add(r_email)
                _create_message_log_entry(
                    channel=ch, mode=MessageLog.Mode.CAMPAIGN, campaign=campaign,
                    template=campaign.template, media_asset=campaign.media_asset,
                    recipient_name=r_name, recipient_email=r_email,
                    subject=campaign.subject, body_text=campaign.body_text, body_html=campaign.body_html,
                    image_url=campaign.image_url, video_url=campaign.video_url,
                    cta_label=campaign.cta_label, cta_url=campaign.cta_url,
                    scheduled_for=channel_sched[ch], sent_by=user or campaign.created_by,
                    extra_context=r_extra, config=configs[ch],
                )
                created_count += 1
            elif ch == MessageLog.Channel.WHATSAPP and r_phone:
                if r_phone in seen_wa:
                    continue
                seen_wa.add(r_phone)
                _create_message_log_entry(
                    channel=ch, mode=MessageLog.Mode.CAMPAIGN, campaign=campaign,
                    template=campaign.template, media_asset=campaign.media_asset,
                    recipient_name=r_name, recipient_phone=r_phone,
                    subject=campaign.subject, body_text=campaign.body_text, body_html=campaign.body_html,
                    image_url=campaign.image_url, video_url=campaign.video_url,
                    cta_label=campaign.cta_label, cta_url=campaign.cta_url,
                    wa_meta_template_name=campaign.wa_meta_template_name,
                    wa_meta_language=campaign.wa_meta_language,
                    wa_meta_body_vars=body_vars,
                    scheduled_for=channel_sched[ch], sent_by=user or campaign.created_by,
                    extra_context=r_extra, config=configs[ch],
                )
                created_count += 1

    if created_count == 0:
        campaign.status = Campaign.Status.FAILED
        campaign.save(update_fields=['status', 'updated_at'])
        return refresh_campaign_counters(campaign)

    if is_future:
        campaign.status = Campaign.Status.SCHEDULED
        if not campaign.scheduled_at:
            campaign.scheduled_at = min(channel_sched.values())
        campaign.save(update_fields=['status', 'scheduled_at', 'updated_at'])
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
    """Claims and dispatches due QUEUED messages safely using PostgreSQL skip_locked + per-minute throttling."""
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
    throttled = 0

    configs_cache: dict[str, ChannelConfig] = {}
    throttled_channels: set[str] = set()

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
            if throttled_channels:
                qs = qs.exclude(channel__in=list(throttled_channels))
            if campaign_id is not None:
                qs = qs.filter(campaign_id=campaign_id)
            log = qs.first()
            if log is None:
                break
            log.status = MessageLog.Status.SENDING
            log.save(update_fields=['status', 'updated_at'])
            log_pk = log.pk

        item = MessageLog.objects.select_related('lead', 'campaign', 'media_asset', 'template', 'sent_by').get(pk=log_pk)

        # Enforce per-minute rate limit (ChannelConfig.rate_limit_per_minute & Campaign.throttle_per_minute)
        if item.mode != MessageLog.Mode.TEST:
            cfg = configs_cache.get(item.channel)
            if cfg is None:
                cfg = get_or_init_channel_config(item.channel)
                configs_cache[item.channel] = cfg
            rate_cap = int(cfg.rate_limit_per_minute or 45)
            if item.campaign_id and item.campaign and item.campaign.throttle_per_minute:
                rate_cap = min(rate_cap, int(item.campaign.throttle_per_minute))
            if rate_cap > 0:
                one_min_ago = timezone.now() - timedelta(seconds=60)
                sent_last_min = MessageLog.objects.filter(
                    channel=item.channel,
                    direction=MessageLog.Direction.OUTBOUND,
                    sent_at__gte=one_min_ago,
                ).count()
                if sent_last_min >= rate_cap:
                    item.status = MessageLog.Status.QUEUED
                    item.scheduled_for = timezone.now() + timedelta(seconds=60)
                    item.save(update_fields=['status', 'scheduled_for', 'updated_at'])
                    throttled += 1
                    throttled_channels.add(item.channel)
                    if item.campaign_id:
                        refresh_campaign_counters(item.campaign)
                    continue

        dispatch_message_log(item)
        processed += 1
        if item.status in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED}:
            sent_ok += 1
        elif item.status == MessageLog.Status.SKIPPED:
            skipped += 1
        elif item.status == MessageLog.Status.FAILED:
            failed += 1

    return {
        'processed': processed,
        'sent': sent_ok,
        'failed': failed,
        'skipped': skipped,
        'throttled': throttled,
    }


def retry_failed_campaign_messages(campaign: Campaign, *, limit: int = 100) -> dict:
    """Resets FAILED recipients in a campaign back to QUEUED and dispatches immediately."""
    now = timezone.now()
    reset_count = MessageLog.objects.filter(
        campaign=campaign, status=MessageLog.Status.FAILED,
    ).update(
        status=MessageLog.Status.QUEUED,
        attempts=0,
        error_code='',
        error_message='',
        next_retry_at=None,
        scheduled_for=now,
    )
    if reset_count > 0:
        campaign.status = Campaign.Status.RUNNING
        campaign.completed_at = None
        campaign.save(update_fields=['status', 'completed_at', 'updated_at'])
        stats = process_pending_queue(limit=min(limit, reset_count), campaign_id=campaign.pk)
    else:
        stats = {'processed': 0, 'sent': 0, 'failed': 0, 'skipped': 0, 'throttled': 0}
    refresh_campaign_counters(campaign)
    return {'reset_count': reset_count, **stats}


def get_campaign_analytics(campaign: Campaign, *, status_filter: str = '', q: str = '') -> dict:
    """Returns AiSensy-style campaign funnel, error breakdown, retarget segments, and recipient rows."""
    refresh_campaign_counters(campaign)
    base_qs = MessageLog.objects.select_related('lead').filter(campaign=campaign)

    total = campaign.total_recipients or 0
    sent_total = campaign.sent_total
    delivered_total = campaign.delivered_total
    read_total = campaign.read_count + campaign.opened_count + campaign.clicked_count
    replied_total = campaign.replied_count

    # Retarget segment counts
    seg_counts = {
        'read': base_qs.filter(status__in=[MessageLog.Status.READ, MessageLog.Status.OPENED, MessageLog.Status.CLICKED]).count(),
        'unread': base_qs.filter(status__in=[MessageLog.Status.SENT, MessageLog.Status.DELIVERED]).count(),
        'replied': base_qs.filter(metadata__replied=True).count(),
        'delivered': base_qs.filter(status__in=[MessageLog.Status.DELIVERED, MessageLog.Status.READ, MessageLog.Status.OPENED, MessageLog.Status.CLICKED]).count(),
        'failed': base_qs.filter(status=MessageLog.Status.FAILED).count(),
    }

    # Top error breakdown
    error_breakdown = list(
        base_qs.filter(status__in=[MessageLog.Status.FAILED, MessageLog.Status.SKIPPED])
        .values('error_code', 'error_message')
        .annotate(count=Count('pk'))
        .order_by('-count')[:8]
    )

    # Filtered recipient rows
    rec_qs = base_qs.order_by('-updated_at')
    sf = (status_filter or '').strip().upper()
    if sf == 'REPLIED':
        rec_qs = rec_qs.filter(metadata__replied=True)
    elif sf == 'UNREAD':
        rec_qs = rec_qs.filter(status__in=[MessageLog.Status.SENT, MessageLog.Status.DELIVERED])
    elif sf == 'DELIVERED':
        rec_qs = rec_qs.filter(status__in=[MessageLog.Status.DELIVERED, MessageLog.Status.READ, MessageLog.Status.OPENED, MessageLog.Status.CLICKED])
    elif sf and sf in dict(MessageLog.Status.choices):
        rec_qs = rec_qs.filter(status=sf)

    if q:
        rec_qs = rec_qs.filter(
            Q(recipient_name__icontains=q)
            | Q(recipient_phone__icontains=q)
            | Q(recipient_email__icontains=q)
            | Q(error_message__icontains=q)
        )

    recipients = []
    for m in rec_qs[:150]:
        recipients.append({
            'id': m.pk,
            'lead_id': m.lead_id,
            'name': m.recipient_name or 'Recipient',
            'phone': m.recipient_phone,
            'email': m.recipient_email,
            'channel': m.channel,
            'status': m.status,
            'status_display': m.get_status_display(),
            'replied': bool((m.metadata or {}).get('replied')),
            'error_code': m.error_code,
            'error_message': m.error_message,
            'sent_at': timezone.localtime(m.sent_at).strftime('%d %b, %I:%M %p') if m.sent_at else '',
            'delivered_at': timezone.localtime(m.delivered_at).strftime('%d %b, %I:%M %p') if m.delivered_at else '',
            'read_at': timezone.localtime(m.read_at).strftime('%d %b, %I:%M %p') if m.read_at else '',
        })

    return {
        'campaign': {
            'id': campaign.pk,
            'name': campaign.name,
            'channel': campaign.channel,
            'channel_display': campaign.get_channel_display(),
            'status': campaign.status,
            'status_display': campaign.get_status_display(),
            'template_name': campaign.wa_meta_template_name or (campaign.template.name if campaign.template_id else 'Custom'),
            'progress_pct': campaign.progress_pct,
            'created_at': timezone.localtime(campaign.created_at).strftime('%d %b %Y, %I:%M %p'),
            'scheduled_at': timezone.localtime(campaign.scheduled_at).strftime('%d %b %Y, %I:%M %p') if campaign.scheduled_at else '',
            'source_campaign_id': campaign.source_campaign_id,
            'retarget_segment': campaign.retarget_segment,
        },
        'funnel': {
            'total': total,
            'queued': campaign.queued_count,
            'sent_total': sent_total,
            'delivered_total': delivered_total,
            'read_total': read_total,
            'replied_total': replied_total,
            'failed': campaign.failed_count,
            'skipped': campaign.skipped_count,
            'delivery_rate': int(round((delivered_total / sent_total) * 100)) if sent_total else 0,
            'read_rate': int(round((read_total / delivered_total) * 100)) if delivered_total else 0,
            'reply_rate': int(round((replied_total / delivered_total) * 100)) if delivered_total else 0,
        },
        'retarget_segments': seg_counts,
        'error_breakdown': error_breakdown,
        'recipients': recipients,
    }


def get_retarget_audience(campaign: Campaign, segment: str) -> dict:
    """Computes AiSensy 1-click retarget audience (lead_ids + external phones) for a finished/running campaign."""
    seg = (segment or '').strip().lower()
    qs = MessageLog.objects.filter(campaign=campaign)
    labels = {
        'read': 'Read / Opened',
        'unread': 'Delivered but Unread',
        'replied': 'Replied on WhatsApp',
        'delivered': 'All Delivered',
        'failed': 'Failed Delivery',
    }
    if seg == 'read':
        qs = qs.filter(status__in=[MessageLog.Status.READ, MessageLog.Status.OPENED, MessageLog.Status.CLICKED])
    elif seg == 'unread':
        qs = qs.filter(status__in=[MessageLog.Status.SENT, MessageLog.Status.DELIVERED])
    elif seg == 'replied':
        qs = qs.filter(metadata__replied=True)
    elif seg == 'delivered':
        qs = qs.filter(status__in=[MessageLog.Status.DELIVERED, MessageLog.Status.READ, MessageLog.Status.OPENED, MessageLog.Status.CLICKED])
    elif seg == 'failed':
        qs = qs.filter(status=MessageLog.Status.FAILED)
    else:
        raise ValidationError(f'Unsupported retarget segment "{segment}".')

    lead_ids = []
    seen_leads = set()
    extra_lines = []
    seen_extra = set()
    for log in qs.only('lead_id', 'recipient_name', 'recipient_phone', 'recipient_email').iterator(chunk_size=500):
        if log.lead_id:
            if log.lead_id not in seen_leads:
                seen_leads.add(log.lead_id)
                lead_ids.append(log.lead_id)
        else:
            contact_val = log.recipient_phone or log.recipient_email
            if contact_val and contact_val not in seen_extra:
                seen_extra.add(contact_val)
                name_clean = (log.recipient_name or '').replace(',', ' ').strip()
                extra_lines.append(f'{name_clean}, {contact_val}' if name_clean else contact_val)

    return {
        'source_campaign_id': campaign.pk,
        'source_campaign_name': campaign.name,
        'segment': seg,
        'segment_label': labels.get(seg, seg.title()),
        'suggested_name': f'{campaign.name} — Retarget ({labels.get(seg, seg.title())})'[:175],
        'lead_ids': lead_ids,
        'lead_ids_csv': ','.join(str(x) for x in lead_ids),
        'extra_recipients': '\n'.join(extra_lines),
        'count': len(lead_ids) + len(extra_lines),
    }


def export_campaign_excel_bytes(campaign: Campaign) -> bytes:
    """Exports a styled AiSensy-grade Excel (.xlsx) report for a bulk campaign with formula-injection protection."""
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    analytics = get_campaign_analytics(campaign)
    wb = openpyxl.Workbook()

    # Sheet 1: Campaign Funnel Summary
    ws_sum = wb.active
    ws_sum.title = 'Campaign Summary'
    header_fill = PatternFill(start_color='1E293B', end_color='1E293B', fill_type='solid')
    header_font = Font(color='FFFFFF', bold=True, size=11)

    ws_sum.append(['Vaani CRM — Broadcast Campaign Delivery Report'])
    ws_sum['A1'].font = Font(bold=True, size=14, color='0F172A')
    ws_sum.append(['Metric', 'Value'])
    for cell in ws_sum[2]:
        cell.fill = header_fill
        cell.font = header_font

    c_info = analytics['campaign']
    fn = analytics['funnel']
    summary_rows = [
        ('Campaign Name', c_info['name']),
        ('Channel', c_info['channel_display']),
        ('Status', c_info['status_display']),
        ('Template', c_info['template_name']),
        ('Created At', c_info['created_at']),
        ('Total Recipients', fn['total']),
        ('Queued', fn['queued']),
        ('Sent (Cumulative)', fn['sent_total']),
        ('Delivered (Cumulative)', fn['delivered_total']),
        ('Read / Opened', fn['read_total']),
        ('Replied on WhatsApp', fn['replied_total']),
        ('Failed', fn['failed']),
        ('Skipped (Opted-out / Disabled)', fn['skipped']),
        ('Delivery Rate (%)', f"{fn['delivery_rate']}%"),
        ('Read Rate (%)', f"{fn['read_rate']}%"),
        ('Reply Rate (%)', f"{fn['reply_rate']}%"),
    ]
    for label, val in summary_rows:
        ws_sum.append([_excel_safe(label), _excel_safe(val)])
    ws_sum.column_dimensions['A'].width = 32
    ws_sum.column_dimensions['B'].width = 48

    # Sheet 2: Recipient-Level Delivery Log
    ws_rec = wb.create_sheet('Recipient Delivery Log')
    rec_headers = [
        'Log ID', 'Recipient Name', 'Phone', 'Email', 'Channel', 'Status',
        'Replied', 'Provider', 'Provider Msg ID', 'Sent At', 'Delivered At', 'Read At',
        'Error Code', 'Error Message',
    ]
    ws_rec.append(rec_headers)
    for cell in ws_rec[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='left', vertical='center')

    logs_qs = MessageLog.objects.filter(campaign=campaign).order_by('pk')
    for m in logs_qs.iterator(chunk_size=500):
        ws_rec.append([
            m.pk,
            _excel_safe(m.recipient_name),
            _excel_safe(m.recipient_phone),
            _excel_safe(m.recipient_email),
            m.channel,
            m.get_status_display(),
            'Yes' if (m.metadata or {}).get('replied') else 'No',
            _excel_safe(m.provider_name),
            _excel_safe(m.provider_message_id),
            timezone.localtime(m.sent_at).strftime('%Y-%m-%d %H:%M') if m.sent_at else '',
            timezone.localtime(m.delivered_at).strftime('%Y-%m-%d %H:%M') if m.delivered_at else '',
            timezone.localtime(m.read_at).strftime('%Y-%m-%d %H:%M') if m.read_at else '',
            _excel_safe(m.error_code),
            _excel_safe(m.error_message),
        ])

    col_widths = [10, 24, 18, 26, 12, 14, 10, 14, 28, 18, 18, 18, 16, 40]
    for idx, width in enumerate(col_widths, start=1):
        ws_rec.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = width
    ws_rec.freeze_panes = 'A2'

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# AiSensy-Style 2-Way Live Chat Inbox Services
# ---------------------------------------------------------------------------

def _scoped_whatsapp_logs_qs(user):
    qs = MessageLog.objects.select_related('lead', 'lead__service_type', 'lead__assigned_caller', 'template', 'sent_by').filter(
        channel=MessageLog.Channel.WHATSAPP,
    )
    if not _is_manager_user(user):
        qs = qs.filter(Q(sent_by=user) | Q(lead__assigned_caller=user))
    return qs


def list_whatsapp_conversations(user, *, filter_mode: str = 'all', q: str = '', limit: int = 60) -> list[dict]:
    """Groups WhatsApp messages into AiSensy-style 2-way conversation threads sorted by latest activity."""
    qs = _scoped_whatsapp_logs_qs(user).order_by('-created_at')
    if q:
        qs = qs.filter(
            Q(recipient_name__icontains=q)
            | Q(recipient_phone__icontains=q)
            | Q(body_text__icontains=q)
            | Q(lead__name__icontains=q)
            | Q(lead__phone__icontains=q)
        )

    # Pull recent logs (capped for speed) and group by normalized phone (or lead_id)
    threads: dict[str, dict] = {}
    lead_ids_seen: set[int] = set()
    phones_seen: set[str] = set()

    for log in qs[:1200]:
        norm_phone = _safe_normalize_phone(log.recipient_phone or (log.lead.phone if log.lead_id and log.lead else ''))
        if not norm_phone and not log.lead_id:
            continue
        key = norm_phone or f'lead:{log.lead_id}'
        if key not in threads:
            if len(threads) >= limit * 2:
                continue
            lead = log.lead
            if lead:
                lead_ids_seen.add(lead.pk)
            if norm_phone:
                phones_seen.add(norm_phone)
            threads[key] = {
                'thread_key': key,
                'phone': norm_phone or (lead.phone if lead else log.recipient_phone),
                'lead_id': lead.pk if lead else None,
                'name': (lead.name if lead and lead.name else log.recipient_name) or norm_phone or 'Unknown Contact',
                'last_message': (log.body_text or (f'[{log.get_media_type_display()}]' if log.media_type != 'NONE' else ''))[:140],
                'last_direction': log.direction,
                'last_status': log.status,
                'last_at': timezone.localtime(log.created_at).strftime('%d %b, %I:%M %p'),
                'last_at_iso': log.created_at.isoformat(),
                'message_count': 1,
                'inbound_count': 1 if log.direction == MessageLog.Direction.INBOUND else 0,
                'needs_reply': log.direction == MessageLog.Direction.INBOUND,
                'lead_status': lead.get_status_display() if lead else '',
                'lead_temperature': lead.ai_temperature if lead else '',
                'lead_ai_score': lead.ai_score if lead else None,
                'course': (lead.service_type.name if lead and lead.service_type_id else (lead.service if lead else '')) or '',
            }
        else:
            t = threads[key]
            t['message_count'] += 1
            if log.direction == MessageLog.Direction.INBOUND:
                t['inbound_count'] += 1
            if not t['lead_id'] and log.lead_id and log.lead:
                t['lead_id'] = log.lead_id
                t['name'] = log.lead.name or t['name']
                t['lead_status'] = log.lead.get_status_display()
                t['lead_temperature'] = log.lead.ai_temperature
                t['lead_ai_score'] = log.lead.ai_score
                lead_ids_seen.add(log.lead_id)

    # Batch-fetch ContactPreferences for 24h window & opt-out badges (zero N+1!)
    prefs_q = Q()
    if lead_ids_seen:
        prefs_q |= Q(lead_id__in=lead_ids_seen)
    if phones_seen:
        prefs_q |= Q(phone_normalized__in=phones_seen)
    pref_by_lead = {}
    pref_by_phone = {}
    if prefs_q:
        for p in ContactPreference.objects.filter(prefs_q):
            if p.lead_id:
                pref_by_lead[p.lead_id] = p
            if p.phone_normalized:
                pref_by_phone[p.phone_normalized] = p

    fm = (filter_mode or 'all').strip().lower()
    result = []
    for t in threads.values():
        pref = pref_by_lead.get(t['lead_id']) or pref_by_phone.get(t['phone'])
        secs = pref.window_24h_seconds_left if pref else 0
        opted_out = bool(pref.whatsapp_opted_out) if pref else False
        t['within_24h'] = secs > 0
        t['window_seconds_left'] = secs
        t['opted_out'] = opted_out

        if fm == 'active_24h' and not t['within_24h']:
            continue
        if fm in {'inbound', 'needs_reply'} and not (t['needs_reply'] or t['inbound_count'] > 0):
            continue
        if fm == 'opted_out' and not opted_out:
            continue
        result.append(t)
        if len(result) >= limit:
            break

    return result


def get_whatsapp_thread(user, *, lead_id: int | None = None, phone: str = '') -> dict:
    """Fetches full chronological 2-way WhatsApp thread + CRM contact card + 24h window state."""
    lead = None
    if lead_id:
        lead = Lead.objects.select_related('assigned_caller', 'service_type').filter(pk=lead_id).first()
        if not lead:
            raise ValidationError('Lead not found.')
        if not user_can_access_lead(user, lead):
            raise PermissionDenied('You do not have access to this lead conversation.')

    norm_phone = _safe_normalize_phone(phone or (lead.phone if lead else ''))
    if lead is None and norm_phone and len(norm_phone) >= 10:
        cand = Lead.objects.select_related('assigned_caller', 'service_type').filter(phone__endswith=norm_phone[-10:]).order_by('-updated_at').first()
        if cand and user_can_access_lead(user, cand):
            lead = cand

    if lead is None and not norm_phone:
        raise ValidationError('Specify a lead_id or phone number.')

    logs_qs = _scoped_whatsapp_logs_qs(user)
    match_q = Q()
    if lead is not None:
        match_q |= Q(lead=lead)
    if norm_phone and len(norm_phone) >= 10:
        match_q |= Q(recipient_phone__endswith=norm_phone[-10:])
    logs_qs = logs_qs.filter(match_q).order_by('created_at', 'pk')

    # If non-manager has no lead match and no accessible logs, forbid arbitrary phone snooping
    logs = list(logs_qs[:150])
    if lead is None and not _is_manager_user(user) and not logs:
        raise PermissionDenied('You do not have access to this conversation.')

    wa_state = get_contact_whatsapp_state(lead=lead, phone=norm_phone)
    wa_cfg = get_or_init_channel_config(ChannelConfig.Channel.WHATSAPP)

    wa_web_link = ''
    if wa_state['phone_normalized']:
        try:
            wa_web_link = build_whatsapp_urls(wa_state['phone_normalized'], '')['web_link']
        except Exception:
            wa_web_link = ''

    contact_name = (
        (lead.name if lead and lead.name else '')
        or next((l.recipient_name for l in reversed(logs) if l.recipient_name), '')
        or wa_state['phone_normalized']
        or phone
    )

    messages_data = []
    for m in logs:
        prov_resp = (m.metadata or {}).get('provider_response') if isinstance(m.metadata, dict) else {}
        handoff_urls = prov_resp.get('handoff_urls') if isinstance(prov_resp, dict) else {}
        messages_data.append({
            'id': m.pk,
            'direction': m.direction,
            'mode': m.get_mode_display(),
            'status': m.status,
            'status_display': m.get_status_display(),
            'body_text': m.body_text,
            'header_text': (m.metadata or {}).get('rendered_header_text', ''),
            'footer_text': (m.metadata or {}).get('footer_text', ''),
            'buttons': (m.metadata or {}).get('buttons', []),
            'media_type': m.media_type,
            'media_url': m.media_url,
            'video_url': m.video_url,
            'cta_label': m.cta_label,
            'cta_url': m.cta_url,
            'wa_meta_template_name': m.wa_meta_template_name,
            'provider_name': m.provider_name,
            'provider_message_id': m.provider_message_id,
            'error_code': m.error_code,
            'error_message': m.error_message,
            'handoff_web_url': handoff_urls.get('web_link', '') if isinstance(handoff_urls, dict) else '',
            'sent_by_name': (m.sent_by.get_full_name() or m.sent_by.username) if m.sent_by_id else '',
            'time_label': timezone.localtime(m.created_at).strftime('%I:%M %p'),
            'date_label': timezone.localtime(m.created_at).strftime('%d %b %Y'),
            'created_at_iso': m.created_at.isoformat(),
        })

    return {
        'contact': {
            'name': contact_name,
            'phone': wa_state['phone_normalized'] or phone,
            'email': lead.email if lead else '',
            'lead_id': lead.pk if lead else None,
            'lead_status': lead.get_status_display() if lead else '',
            'lead_temperature': lead.ai_temperature if lead else '',
            'lead_ai_score': lead.ai_score if lead else None,
            'course': (lead.service_type.name if lead and lead.service_type_id else (lead.service if lead else '')) or '',
            'location': lead.location if lead else '',
            'assigned_caller': (lead.assigned_caller.get_full_name() or lead.assigned_caller.username) if lead and lead.assigned_caller_id else '',
            'wa_web_link': wa_web_link,
            **wa_state,
        },
        'provider': wa_cfg.provider,
        'messages': messages_data,
    }


def simulate_sandbox_event(*, phone: str = '', text: str = '', mark_status: str = '', log_id: int | None = None, lead=None) -> dict:
    """Simulates a real Meta webhook inbound reply OR delivery/read receipt for zero-cost real-life testing."""
    norm_phone = _safe_normalize_phone(phone or (lead.phone if lead else ''))
    if log_id and mark_status in {'delivered', 'read', 'failed'}:
        log = MessageLog.objects.filter(pk=log_id, channel=MessageLog.Channel.WHATSAPP).first()
        if not log:
            raise ValidationError('Message log not found.')
        wamid = log.provider_message_id or f'wamid.sim.{log.pk}'
        if not log.provider_message_id:
            log.provider_message_id = wamid
            log.save(update_fields=['provider_message_id'])
        status_obj = {'id': wamid, 'status': mark_status}
        if mark_status == 'failed':
            status_obj['errors'] = [{'code': '131047', 'title': 'Simulated delivery failure (outside 24h window)'}]
        payload = {'entry': [{'changes': [{'value': {'statuses': [status_obj]}}]}]}
        return process_meta_whatsapp_webhook(payload)

    if not norm_phone:
        raise ValidationError('A valid phone number is required to simulate an inbound reply.')
    reply_text = (text or '').strip()
    if not reply_text:
        raise ValidationError('Enter an inbound customer message to simulate.')

    contact_name = lead.name if lead and lead.name else norm_phone
    payload = {
        'entry': [{
            'changes': [{
                'value': {
                    'contacts': [{'wa_id': norm_phone, 'profile': {'name': contact_name}}],
                    'messages': [{
                        'id': f'wamid.sim.in.{uuid.uuid4().hex[:14]}',
                        'from': norm_phone,
                        'type': 'text',
                        'text': {'body': reply_text},
                    }],
                }
            }]
        }]
    }
    return process_meta_whatsapp_webhook(payload)


# ---------------------------------------------------------------------------
# Meta Cloud API / Provider Health Check, Template Sync & Submission
# ---------------------------------------------------------------------------

def verify_whatsapp_connection() -> dict:
    """Runs live connection verification against Meta Cloud API / AiSensy / BSP / Sandbox and caches health."""
    cfg = get_or_init_channel_config(ChannelConfig.Channel.WHATSAPP)
    provider = get_whatsapp_provider(cfg)
    result = provider.verify_connection() if hasattr(provider, 'verify_connection') else {
        'ok': True, 'provider': cfg.provider, 'message': f'Provider {cfg.provider} ready.',
    }
    creds = dict(cfg.credentials or {})
    creds['_health_meta'] = {
        'verified_name': result.get('verified_name', ''),
        'display_phone_number': result.get('display_phone_number', ''),
        'quality_rating': result.get('quality_rating', ''),
        'messaging_limit_tier': result.get('messaging_limit_tier', ''),
        'checked_at': timezone.localtime().strftime('%d %b %Y, %I:%M %p'),
    }
    cfg.credentials = creds
    cfg.last_tested_at = timezone.now()
    cfg.last_test_ok = bool(result.get('ok'))
    cfg.last_test_message = str(result.get('message') or '')[:300]
    if result.get('display_phone_number') and cfg.provider == ChannelConfig.Provider.WA_META_CLOUD and not cfg.whatsapp_display_phone:
        cfg.whatsapp_display_phone = str(result['display_phone_number'])[:30]
    cfg.save(update_fields=['credentials', 'last_tested_at', 'last_test_ok', 'last_test_message', 'whatsapp_display_phone', 'updated_at'])
    return result


def sync_meta_templates(user=None) -> dict:
    """Pulls official Meta WABA templates and approval badges into MessageTemplate (AiSensy Sync Templates)."""
    cfg = get_or_init_channel_config(ChannelConfig.Channel.WHATSAPP)
    provider = MetaCloudWhatsAppProvider(cfg)
    ok, items, err = provider.fetch_templates()
    if not ok:
        return {'ok': False, 'error': err, 'total': 0, 'created': 0, 'updated': 0}

    now = timezone.now()
    created = 0
    updated = 0
    counts = {'APPROVED': 0, 'PENDING': 0, 'REJECTED': 0}
    valid_statuses = set(dict(MessageTemplate.MetaStatus.choices).keys())

    for item in items:
        if not isinstance(item, dict):
            continue
        meta_name = str(item.get('name') or '').strip()
        if not meta_name:
            continue
        meta_id = str(item.get('id') or '').strip()
        lang = str(item.get('language') or 'en').strip()
        status = str(item.get('status') or 'PENDING').upper()
        if status not in valid_statuses:
            status = MessageTemplate.MetaStatus.PENDING
        if status in counts:
            counts[status] += 1
        meta_cat = str(item.get('category') or '').upper()
        rej_reason = str(item.get('rejected_reason') or '')[:300]

        header_type = MessageTemplate.MetaHeaderType.NONE
        header_text = ''
        body_text = ''
        footer_text = ''
        buttons = []

        for comp in (item.get('components') or []):
            if not isinstance(comp, dict):
                continue
            ctype = str(comp.get('type') or '').upper()
            if ctype == 'HEADER':
                fmt = str(comp.get('format') or 'TEXT').upper()
                if fmt in dict(MessageTemplate.MetaHeaderType.choices):
                    header_type = fmt
                if fmt == 'TEXT':
                    header_text = str(comp.get('text') or '')[:120]
            elif ctype == 'BODY':
                body_text = str(comp.get('text') or '')[:4000]
            elif ctype == 'FOOTER':
                footer_text = str(comp.get('text') or '')[:120]
            elif ctype == 'BUTTONS':
                for b in (comp.get('buttons') or []):
                    if isinstance(b, dict):
                        buttons.append({
                            'type': str(b.get('type') or 'QUICK_REPLY').upper(),
                            'text': str(b.get('text') or '')[:40],
                            'url': str(b.get('url') or ''),
                            'phone': str(b.get('phone_number') or ''),
                        })

        # Detect positional placeholders {{1}}, {{2}}...
        var_nums = sorted({int(x) for x in re.findall(r'\{\{(\d+)\}\}', body_text)})
        default_var_order = ['student_name', 'course', 'caller_name', 'intake', 'city', 'phone']

        existing = MessageTemplate.objects.filter(
            Q(wa_meta_template_id=meta_id) if meta_id else Q(pk=-1)
        ).first() or MessageTemplate.objects.filter(
            wa_meta_template_name=meta_name, wa_meta_language=lang,
        ).first()

        if existing:
            existing.wa_meta_template_id = meta_id or existing.wa_meta_template_id
            existing.wa_meta_template_name = meta_name
            existing.wa_meta_language = lang
            existing.wa_meta_status = status
            existing.wa_meta_category = meta_cat
            existing.wa_meta_rejection_reason = rej_reason if rej_reason != 'NONE' else ''
            existing.wa_meta_header_type = header_type
            existing.header_text = header_text or existing.header_text
            if body_text:
                existing.body_text = body_text
            existing.footer_text = footer_text or existing.footer_text
            if buttons:
                existing.buttons = buttons
            if not existing.wa_meta_body_vars and var_nums:
                existing.wa_meta_body_vars = [
                    default_var_order[i - 1] if i - 1 < len(default_var_order) else f'custom_{i}'
                    for i in var_nums
                ]
            existing.wa_meta_synced_at = now
            existing.is_active = True
            existing.updated_by = user
            existing.save()
            updated += 1
        else:
            base_slug = slugify(f'{meta_name}-{lang}')[:140] or 'meta-template'
            slug = base_slug
            n = 2
            while MessageTemplate.objects.filter(slug=slug).exists():
                slug = f'{base_slug}-{n}'
                n += 1
            local_cat = MessageTemplate.Category.MARKETING if meta_cat == 'MARKETING' else MessageTemplate.Category.UTILITY
            mapped_vars = [
                default_var_order[i - 1] if i - 1 < len(default_var_order) else f'custom_{i}'
                for i in var_nums
            ]
            MessageTemplate.objects.create(
                name=meta_name.replace('_', ' ').title()[:150],
                slug=slug,
                channel=MessageTemplate.Channel.WHATSAPP,
                category=local_cat,
                header_text=header_text,
                body_text=body_text or f'Meta template {meta_name}',
                footer_text=footer_text,
                buttons=buttons,
                wa_meta_template_id=meta_id,
                wa_meta_template_name=meta_name,
                wa_meta_language=lang,
                wa_meta_header_type=header_type,
                wa_meta_body_vars=mapped_vars,
                wa_meta_status=status,
                wa_meta_category=meta_cat,
                wa_meta_rejection_reason=rej_reason if rej_reason != 'NONE' else '',
                wa_meta_synced_at=now,
                created_by=user,
                updated_by=user,
            )
            created += 1

    return {
        'ok': True,
        'total': len(items),
        'created': created,
        'updated': updated,
        'approved': counts['APPROVED'],
        'pending': counts['PENDING'],
        'rejected': counts['REJECTED'],
    }


def submit_template_to_meta(template: MessageTemplate) -> dict:
    """Submits a local Vaani template to Meta WhatsApp Business Manager for official approval."""
    cfg = get_or_init_channel_config(ChannelConfig.Channel.WHATSAPP)
    provider = MetaCloudWhatsAppProvider(cfg)
    ok, data, err = provider.submit_template(template)
    if not ok:
        return {'ok': False, 'error': err}
    template.wa_meta_template_id = data.get('id') or template.wa_meta_template_id
    template.wa_meta_template_name = data.get('meta_name') or template.wa_meta_template_name
    if data.get('ordered_vars'):
        template.wa_meta_body_vars = data['ordered_vars']
    status_val = data.get('status') or MessageTemplate.MetaStatus.PENDING
    if status_val in dict(MessageTemplate.MetaStatus.choices):
        template.wa_meta_status = status_val
    template.wa_meta_category = data.get('category') or template.wa_meta_category
    template.wa_meta_rejection_reason = ''
    template.wa_meta_synced_at = timezone.now()
    template.save()
    return {
        'ok': True,
        'id': template.wa_meta_template_id,
        'meta_name': template.wa_meta_template_name,
        'status': template.wa_meta_status,
        'status_display': template.get_wa_meta_status_display(),
    }


# ---------------------------------------------------------------------------
# Event Automations + Rule Dry-Run Tester
# ---------------------------------------------------------------------------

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


def test_automation_rule(rule: AutomationRule, *, user, lead=None, test_phone: str = '', test_email: str = '') -> list[MessageLog]:
    """Tests an AutomationRule live on a sample lead or admin's own phone/email without tripping cooldown."""
    return send_direct_message(
        channel=rule.channel,
        sent_by=user,
        lead=lead,
        recipient_name=(lead.name if lead else (user.get_full_name() or user.username)),
        recipient_phone=test_phone or (lead.phone if lead else ''),
        recipient_email=test_email or (lead.email if lead else (user.email or '')),
        template=rule.template,
        dispatch_now=True,
        mode=MessageLog.Mode.TEST,
    )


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
    # Fail closed: never accept unauthenticated webhook posts when app_secret is unset.
    if not app_secret or not str(app_secret).strip():
        return False
    if not signature_header or not signature_header.startswith('sha256='):
        return False
    expected = 'sha256=' + hmac.new(app_secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())


def _extract_inbound_message_text(msg: dict) -> str:
    msg_type = str(msg.get('type') or 'text').lower()
    if msg_type == 'text':
        return ((msg.get('text') or {}).get('body') or '').strip()
    if msg_type == 'button':
        return ((msg.get('button') or {}).get('text') or '').strip()
    if msg_type == 'interactive':
        inter = msg.get('interactive') or {}
        if inter.get('button_reply'):
            return str(inter['button_reply'].get('title') or inter['button_reply'].get('id') or '[Button Reply]').strip()
        if inter.get('list_reply'):
            return str(inter['list_reply'].get('title') or inter['list_reply'].get('id') or '[List Selection]').strip()
    if msg_type in {'image', 'video', 'document'}:
        caption = ((msg.get(msg_type) or {}).get('caption') or '').strip()
        return f'[{msg_type.upper()}] {caption}'.strip() if caption else f'[{msg_type.upper()} received]'
    if msg_type == 'location':
        loc = msg.get('location') or {}
        return f"[LOCATION] {loc.get('name') or loc.get('address') or ''} ({loc.get('latitude')}, {loc.get('longitude')})".strip()
    return f'[{msg_type.upper()} message received]'


def process_meta_whatsapp_webhook(payload: dict) -> dict:
    """Processes Meta WhatsApp Cloud API delivery receipts (sent/delivered/read/failed) & inbound replies."""
    updated_statuses = 0
    inbound_logged = 0
    opt_outs = 0
    opt_ins = 0
    campaign_replies = 0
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

            # 2. Inbound Customer Replies (opens 24-hour Meta service window + STOP/START compliance + campaign reply tracking!)
            contacts_by_wa = {
                str(c.get('wa_id') or ''): (c.get('profile') or {}).get('name', '')
                for c in (val.get('contacts') or [])
                if isinstance(c, dict)
            }
            for msg in (val.get('messages') or []):
                from_phone = _safe_normalize_phone(str(msg.get('from') or ''))
                msg_id = str(msg.get('id') or '')
                text_body = _extract_inbound_message_text(msg)

                # Match lead by indexed phone_identity scoped to active organization (replaces full-table __endswith scan)
                lead = None
                if len(from_phone) >= 7:
                    from apps.calls.phone import phone_identity as _compute_phone_identity
                    from apps.tenants.context import get_current_organization
                    ctx_org = get_current_organization()
                    lead_qs = Lead.objects.filter(organization=ctx_org) if ctx_org is not None else Lead.objects.all()
                    ident = _compute_phone_identity(from_phone)
                    if ident:
                        lead = lead_qs.filter(phone_identity=ident).order_by('-updated_at').first()
                    if lead is None and len(from_phone) >= 10:
                        lead = lead_qs.filter(phone=from_phone[-10:]).order_by('-updated_at').first()

                # Update 24h Meta customer service window (avoiding duplicate ContactPreference rows)
                pref_q = Q()
                if lead is not None:
                    pref_q |= Q(lead=lead)
                if from_phone:
                    pref_q |= Q(phone_normalized=from_phone)
                pref = ContactPreference.objects.filter(pref_q).first() if pref_q else None
                if pref is None:
                    pref = ContactPreference(lead=lead, phone_normalized=from_phone)
                if lead is not None and not pref.lead_id:
                    pref.lead = lead
                if from_phone and not pref.phone_normalized:
                    pref.phone_normalized = from_phone
                pref.last_inbound_whatsapp_at = now

                lower_txt = text_body.strip().lower()
                if lower_txt in OPT_OUT_KEYWORDS:
                    pref.whatsapp_opted_out = True
                    pref.opted_out_reason = f'Inbound WhatsApp reply: {text_body[:80]}'
                    pref.opted_out_at = now
                    opt_outs += 1
                elif lower_txt in OPT_IN_KEYWORDS and pref.whatsapp_opted_out:
                    pref.whatsapp_opted_out = False
                    pref.opted_out_reason = ''
                    pref.opted_out_at = None
                    opt_ins += 1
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

                    # Attribute reply to the most recent outbound campaign within 7 days (AiSensy Replied funnel!)
                    if lower_txt not in OPT_OUT_KEYWORDS:
                        seven_days_ago = now - timedelta(days=7)
                        camp_match = Q()
                        if lead is not None:
                            camp_match |= Q(lead=lead)
                        if len(from_phone) >= 10:
                            camp_match |= Q(recipient_phone__endswith=from_phone[-10:])
                        if camp_match:
                            recent_camp_log = (
                                MessageLog.objects
                                .select_related('campaign')
                                .filter(
                                    camp_match,
                                    channel=MessageLog.Channel.WHATSAPP,
                                    direction=MessageLog.Direction.OUTBOUND,
                                    campaign_id__isnull=False,
                                    created_at__gte=seven_days_ago,
                                )
                                .order_by('-created_at')
                                .first()
                            )
                            if recent_camp_log:
                                meta = dict(recent_camp_log.metadata or {})
                                if not meta.get('replied'):
                                    meta['replied'] = True
                                    meta['replied_at'] = now.isoformat()
                                    recent_camp_log.metadata = meta
                                    recent_camp_log.save(update_fields=['metadata', 'updated_at'])
                                    refresh_campaign_counters(recent_camp_log.campaign)
                                    campaign_replies += 1

    return {
        'updated_statuses': updated_statuses,
        'inbound_logged': inbound_logged,
        'opt_outs': opt_outs,
        'opt_ins': opt_ins,
        'campaign_replies': campaign_replies,
    }
