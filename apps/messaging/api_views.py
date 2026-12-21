import base64
import json
import logging
import mimetypes
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import F, Q
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.accounts.models import User
from apps.leads.models import Lead
from apps.leads.whatsapp_service import user_can_access_lead
from .models import (
    AutomationRule,
    Campaign,
    ChannelConfig,
    ContactPreference,
    MediaAsset,
    MessageLog,
    MessageTemplate,
    validate_media_upload,
)
from .rendering import build_branded_email_html, build_lead_context, render_message_text
from .services import (
    dispatch_message_log,
    export_campaign_excel_bytes,
    get_campaign_analytics,
    get_contact_whatsapp_state,
    get_or_init_channel_config,
    get_retarget_audience,
    get_whatsapp_thread,
    launch_campaign,
    list_whatsapp_conversations,
    preview_audience_reach,
    process_meta_whatsapp_webhook,
    process_pending_queue,
    record_contact_opt_in,
    record_contact_opt_out,
    refresh_campaign_counters,
    retry_failed_campaign_messages,
    send_channel_test,
    send_direct_message,
    simulate_sandbox_event,
    submit_template_to_meta,
    sync_meta_templates,
    test_automation_rule,
    verify_meta_webhook_signature,
    verify_whatsapp_connection,
)

logger = logging.getLogger(__name__)

# Standard 1x1 transparent GIF for Email open tracking pixel
PIXEL_GIF_BYTES = base64.b64decode('R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7')


def _is_manager(user) -> bool:
    return bool(user and user.is_authenticated and user.role in {
        User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.MANAGER,
    })


def _can_use_messaging(user) -> bool:
    if not user or not user.is_authenticated or not user.is_active:
        return False
    return (
        user.role in {
            User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.MANAGER,
            User.Role.CALLER, User.Role.COUNSELOR,
        }
        or getattr(user, 'can_act_as_caller', False)
        or getattr(user, 'can_act_as_counselor', False)
        or getattr(user, 'can_contact_via_message', False)
    )


def _json_payload(request) -> dict:
    if request.content_type and 'application/json' in request.content_type:
        try:
            data = json.loads(request.body.decode('utf-8') or '{}')
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}
    return request.POST


# ---------------------------------------------------------------------------
# Public Tracking & Official Meta WhatsApp Cloud API Webhooks
# ---------------------------------------------------------------------------

@csrf_exempt
@require_http_methods(['GET', 'POST'])
def meta_whatsapp_webhook(request):
    from apps.web.rate_limit import check_rate_limit, trusted_client_ip
    allowed, retry_after = check_rate_limit(
        'meta_wa_webhook', trusted_client_ip(request), limit=120, window_seconds=60
    )
    if not allowed:
        resp = HttpResponse('Rate limit exceeded.', status=429)
        resp['Retry-After'] = str(retry_after)
        return resp

    cfg = get_or_init_channel_config(ChannelConfig.Channel.WHATSAPP)

    if request.method == 'GET':
        mode = request.GET.get('hub.mode', '')
        token = request.GET.get('hub.verify_token', '')
        challenge = request.GET.get('hub.challenge', '')
        expected_token = cfg.webhook_verify_token or cfg.get_credential('webhook_verify_token', 'WHATSAPP_WEBHOOK_VERIFY_TOKEN')
        if mode == 'subscribe' and expected_token and token == expected_token:
            return HttpResponse(challenge, content_type='text/plain', status=200)
        return HttpResponseForbidden('Invalid webhook verify token.')

    raw_body = request.body
    app_secret = cfg.get_credential('app_secret', 'WHATSAPP_APP_SECRET')
    sig = request.META.get('HTTP_X_HUB_SIGNATURE_256', '')
    if not verify_meta_webhook_signature(raw_body, sig, app_secret):
        return HttpResponseForbidden('Invalid webhook signature.')

    try:
        payload = json.loads(raw_body.decode('utf-8') or '{}')
    except ValueError:
        return HttpResponseBadRequest('Malformed JSON payload.')

    stats = process_meta_whatsapp_webhook(payload)
    return JsonResponse({'status': 'ok', **stats})


@require_GET
def email_open_pixel(request, token):
    from apps.tenants.context import organization_scope
    log = MessageLog.all_objects.select_related('organization', 'campaign').filter(tracking_token=token).first()
    if log:
        with organization_scope(log.organization):
            now = timezone.now()
            updates = {'open_count': F('open_count') + 1}
            if not log.opened_at:
                updates['opened_at'] = now
            if log.status in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED}:
                updates['status'] = MessageLog.Status.OPENED
            MessageLog.all_objects.filter(pk=log.pk).update(**updates)
            if log.campaign_id:
                refresh_campaign_counters(log.campaign)
    resp = HttpResponse(PIXEL_GIF_BYTES, content_type='image/gif')
    resp['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return resp


@require_GET
def email_click_redirect(request, token):
    from .rendering import verify_click_url_signature

    dest = (request.GET.get('u') or '').strip()
    sig = (request.GET.get('sig') or '').strip()
    if not dest.lower().startswith(('http://', 'https://')):
        return HttpResponseBadRequest('Invalid destination URL.')

    log = MessageLog.all_objects.select_related('organization', 'template', 'campaign').filter(tracking_token=token).first()
    if not log:
        return HttpResponseBadRequest('Invalid tracking link.')

    # Prevent open-redirect abuse: require valid HMAC signature or exact match to stored CTA URL
    allowed_urls = set()
    if log.template and getattr(log.template, 'cta_url', ''):
        allowed_urls.add(log.template.cta_url.strip())
    if log.campaign and getattr(log.campaign, 'cta_url', ''):
        allowed_urls.add(log.campaign.cta_url.strip())

    if not (verify_click_url_signature(token, dest, sig) or (allowed_urls and dest in allowed_urls)):
        return HttpResponseForbidden('Untrusted redirect destination.')

    now = timezone.now()
    updates = {'click_count': F('click_count') + 1}
    if not log.clicked_at:
        updates['clicked_at'] = now
    if log.status in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED, MessageLog.Status.OPENED}:
        updates['status'] = MessageLog.Status.CLICKED
    MessageLog.objects.filter(pk=log.pk).update(**updates)
    if log.campaign_id:
        refresh_campaign_counters(log.campaign)
    return HttpResponseRedirect(dest)


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def public_unsubscribe(request, token):
    log = get_object_or_404(MessageLog, tracking_token=token)
    confirmed = False
    if request.method == 'POST' or request.GET.get('confirm') == '1':
        record_contact_opt_out(
            log.channel,
            lead=log.lead,
            phone=log.recipient_phone,
            email=log.recipient_email,
            reason='One-click unsubscribe link',
        )
        confirmed = True
    return render(request, 'messaging/unsubscribe.html', {
        'log': log,
        'confirmed': confirmed,
    })


# ---------------------------------------------------------------------------
# Authenticated CRM JSON Endpoints (Live Preview, Audience Calc, Controls)
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(['GET', 'POST'])
def audience_preview_api(request):
    if not _can_use_messaging(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    src = _json_payload(request) if request.method == 'POST' else request.GET
    filters = {
        'audience_mode': src.get('audience_mode', 'crm_segment'),
        'temperatures': src.get('temperatures', ''),
        'statuses': src.get('statuses', ''),
        'min_score': src.get('min_score', ''),
        'max_score': src.get('max_score', ''),
        'service_id': src.get('service_id', ''),
        'import_batch_id': src.get('import_batch_id', ''),
        'assigned_caller_id': src.get('assigned_caller_id', ''),
        'source': src.get('source', ''),
        'q': src.get('q', ''),
        'lead_ids': src.get('lead_ids', ''),
        'extra_recipients': src.get('extra_recipients', ''),
    }
    reach = preview_audience_reach(filters, user=request.user)
    return JsonResponse(reach)


@login_required
@require_GET
def leads_search_api(request):
    """Live AJAX search across all accessible CRM leads (replaces 120-lead dropdown cap)."""
    if not _can_use_messaging(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    q = (request.GET.get('q') or '').strip()
    qs = Lead.objects.select_related('service_type', 'assigned_caller').order_by('-ai_score', '-updated_at')
    if not _is_manager(request.user):
        qs = qs.filter(assigned_caller=request.user)
    if q:
        qs = qs.filter(
            Q(name__icontains=q)
            | Q(phone__icontains=q)
            | Q(email__icontains=q)
            | Q(location__icontains=q)
            | Q(service__icontains=q)
        )
    leads = list(qs[:25])
    lead_ids = [l.pk for l in leads]
    prefs = {p.lead_id: p for p in ContactPreference.objects.filter(lead_id__in=lead_ids)}
    results = []
    for l in leads:
        p = prefs.get(l.pk)
        results.append({
            'id': l.pk,
            'name': l.name or 'Unnamed Lead',
            'phone': l.phone or '',
            'email': l.email or '',
            'course': (l.service_type.name if l.service_type_id else l.service) or '',
            'status': l.get_status_display(),
            'ai_score': l.ai_score,
            'ai_temperature': l.ai_temperature,
            'within_24h': p.within_24h_whatsapp_window if p else False,
            'opted_out': p.whatsapp_opted_out if p else False,
        })
    return JsonResponse({'leads': results})


@login_required
@require_POST
def live_render_preview_api(request):
    if not _can_use_messaging(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    data = _json_payload(request)

    lead = None
    lead_id = data.get('lead_id')
    if lead_id and str(lead_id).isdigit():
        candidate = Lead.objects.select_related('assigned_caller', 'service_type').filter(pk=int(lead_id)).first()
        if candidate and user_can_access_lead(request.user, candidate):
            lead = candidate

    template = None
    tpl_id = data.get('template_id')
    if tpl_id and str(tpl_id).isdigit():
        template = MessageTemplate.objects.filter(pk=int(tpl_id), is_active=True).first()

    asset = None
    asset_id = data.get('media_asset_id')
    if asset_id and str(asset_id).isdigit():
        asset = MediaAsset.objects.filter(pk=int(asset_id), is_active=True).first()

    cfg = get_or_init_channel_config(ChannelConfig.Channel.EMAIL)
    base_url = cfg.get_public_base_url()
    image_url = (data.get('image_url') or '').strip()
    video_url = (data.get('video_url') or '').strip()
    if asset:
        if asset.asset_type == MediaAsset.AssetType.IMAGE and not image_url:
            image_url = asset.resolved_url(base_url)
        elif asset.asset_type in {MediaAsset.AssetType.VIDEO, MediaAsset.AssetType.VIDEO_LINK} and not video_url:
            video_url = asset.resolved_url(base_url)

    ctx = build_lead_context(lead=lead, user=request.user, extra={'video_url': video_url, 'cta_url': data.get('cta_url', '')})
    if data.get('recipient_name'):
        ctx['student_name'] = data['recipient_name']
        ctx['name'] = data['recipient_name']

    raw_header = (data.get('header_text') or (template.header_text if template else '') or '').strip()
    raw_footer = (data.get('footer_text') or (template.footer_text if template else '') or '').strip()
    buttons = data.get('buttons') if isinstance(data.get('buttons'), list) else (template.buttons if template else [])

    header_text = render_message_text(raw_header, ctx) if raw_header else ''
    subject = render_message_text(data.get('subject') or '', ctx)
    body_text = render_message_text(data.get('body_text') or '', ctx)
    email_html = build_branded_email_html(
        subject=subject or 'Preview Subject',
        body_text=body_text or 'Type your message to see a live preview...',
        brand_name=cfg.from_name or 'Vaani Admissions',
        image_url=image_url,
        video_url=video_url,
        cta_label=data.get('cta_label') or '',
        cta_url=data.get('cta_url') or '',
        include_tracking=False,
    )
    wa_state = get_contact_whatsapp_state(lead=lead, phone=(data.get('recipient_phone') or ''))
    return JsonResponse({
        'subject': subject,
        'header_text': header_text,
        'body_text': body_text,
        'footer_text': raw_footer,
        'buttons': buttons,
        'email_html': email_html,
        'image_url': image_url,
        'video_url': video_url,
        'asset_title': asset.title if asset else '',
        'asset_type': asset.asset_type if asset else '',
        'wa_state': wa_state,
    })


# ---------------------------------------------------------------------------
# AiSensy-Style 2-Way Live Chat Inbox APIs
# ---------------------------------------------------------------------------

@login_required
@require_GET
def inbox_conversations_api(request):
    if not _can_use_messaging(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    filter_mode = (request.GET.get('filter') or 'all').strip().lower()
    q = (request.GET.get('q') or '').strip()
    conversations = list_whatsapp_conversations(request.user, filter_mode=filter_mode, q=q, limit=60)
    return JsonResponse({'conversations': conversations})


@login_required
@require_GET
def inbox_thread_api(request):
    if not _can_use_messaging(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    lead_id_raw = (request.GET.get('lead_id') or '').strip()
    lead_id = int(lead_id_raw) if lead_id_raw.isdigit() else None
    phone = (request.GET.get('phone') or '').strip()
    try:
        data = get_whatsapp_thread(request.user, lead_id=lead_id, phone=phone)
    except PermissionDenied as exc:
        return JsonResponse({'error': str(exc)}, status=403)
    except ValidationError as exc:
        return JsonResponse({'error': exc.messages[0] if hasattr(exc, 'messages') else str(exc)}, status=400)
    return JsonResponse(data)


@login_required
@require_POST
def inbox_reply_api(request):
    """Sends an instant 1:1 WhatsApp reply from Live Chat (text, approved template, or attached media)."""
    if not _can_use_messaging(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    data = _json_payload(request)

    lead = None
    lead_id = data.get('lead_id')
    if lead_id and str(lead_id).isdigit():
        cand = Lead.objects.filter(pk=int(lead_id)).first()
        if not cand:
            return JsonResponse({'error': 'Lead not found.'}, status=404)
        if not user_can_access_lead(request.user, cand):
            return JsonResponse({'error': 'You are not authorized to message this lead.'}, status=403)
        lead = cand

    phone = (data.get('phone') or '').strip()
    if lead is None and not _is_manager(request.user):
        return JsonResponse({'error': 'Callers can only chat with assigned leads.'}, status=403)

    template = None
    tpl_id = data.get('template_id')
    if tpl_id and str(tpl_id).isdigit():
        template = MessageTemplate.objects.filter(pk=int(tpl_id), is_active=True).first()

    asset = None
    asset_id = data.get('media_asset_id')
    if asset_id and str(asset_id).isdigit():
        asset = MediaAsset.objects.filter(pk=int(asset_id), is_active=True).first()

    # Optional inline media upload inside Live Chat
    upload_file = request.FILES.get('media_file')
    if upload_file:
        try:
            validate_media_upload(upload_file)
            mime = upload_file.content_type or mimetypes.guess_type(upload_file.name)[0] or ''
            if mime.startswith('image/'):
                a_type = MediaAsset.AssetType.IMAGE
            elif mime.startswith('video/'):
                a_type = MediaAsset.AssetType.VIDEO
            else:
                a_type = MediaAsset.AssetType.DOCUMENT
            asset = MediaAsset.objects.create(
                title=upload_file.name[:150],
                asset_type=a_type,
                file=upload_file,
                mime_type=mime[:100],
                file_size=upload_file.size or 0,
                uploaded_by=request.user,
            )
        except ValidationError as exc:
            return JsonResponse({'error': exc.messages[0]}, status=400)

    body_text = (data.get('body_text') or '').strip()
    if not body_text and not template and not asset:
        return JsonResponse({'error': 'Type a message, pick a template, or attach a file.'}, status=400)

    try:
        logs = send_direct_message(
            channel=MessageLog.Channel.WHATSAPP,
            sent_by=request.user,
            lead=lead,
            recipient_name=(data.get('recipient_name') or '').strip(),
            recipient_phone=phone,
            template=template,
            body_text=body_text,
            media_asset=asset,
            video_url=(data.get('video_url') or '').strip(),
            cta_label=(data.get('cta_label') or '').strip(),
            cta_url=(data.get('cta_url') or '').strip(),
            dispatch_now=True,
        )
    except ValidationError as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        return JsonResponse({'error': msg}, status=400)

    m = logs[0]
    prov_resp = (m.metadata or {}).get('provider_response') if isinstance(m.metadata, dict) else {}
    handoff_urls = prov_resp.get('handoff_urls') if isinstance(prov_resp, dict) else {}
    return JsonResponse({
        'ok': m.status in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED},
        'message': {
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
            'wa_meta_template_name': m.wa_meta_template_name,
            'provider_name': m.provider_name,
            'provider_message_id': m.provider_message_id,
            'error_code': m.error_code,
            'error_message': m.error_message,
            'handoff_web_url': handoff_urls.get('web_link', '') if isinstance(handoff_urls, dict) else '',
            'sent_by_name': request.user.get_full_name() or request.user.username,
            'time_label': timezone.localtime(m.created_at).strftime('%I:%M %p'),
            'date_label': timezone.localtime(m.created_at).strftime('%d %b %Y'),
        },
    })


@login_required
@require_POST
def inbox_simulate_api(request):
    """Manager Sandbox Simulator: simulate incoming student reply or Delivered/Read receipt for realistic E2E testing."""
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Only management can run Sandbox simulations.'}, status=403)
    data = _json_payload(request)
    lead = None
    lead_id = data.get('lead_id')
    if lead_id and str(lead_id).isdigit():
        lead = Lead.objects.filter(pk=int(lead_id)).first()
    log_id = int(data['log_id']) if str(data.get('log_id') or '').isdigit() else None
    try:
        stats = simulate_sandbox_event(
            phone=(data.get('phone') or '').strip(),
            text=(data.get('text') or '').strip(),
            mark_status=(data.get('mark_status') or '').strip().lower(),
            log_id=log_id,
            lead=lead,
        )
    except ValidationError as exc:
        return JsonResponse({'error': exc.messages[0] if hasattr(exc, 'messages') else str(exc)}, status=400)
    return JsonResponse({'ok': True, **stats})


@login_required
@require_POST
def contact_opt_toggle_api(request):
    """Manager 1-click Opt-Out / Opt-In toggle for WhatsApp or Email compliance."""
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Only management can modify opt-out preferences.'}, status=403)
    data = _json_payload(request)
    channel = (data.get('channel') or MessageLog.Channel.WHATSAPP).strip().upper()
    action = (data.get('action') or 'opt_out').strip().lower()
    lead = None
    if str(data.get('lead_id') or '').isdigit():
        lead = Lead.objects.filter(pk=int(data['lead_id'])).first()
    phone = (data.get('phone') or '').strip()
    email = (data.get('email') or '').strip()
    if action == 'opt_in':
        record_contact_opt_in(channel, lead=lead, phone=phone, email=email)
        opted_out = False
    else:
        record_contact_opt_out(channel, lead=lead, phone=phone, email=email, reason=data.get('reason') or 'Opted out by manager in CRM')
        opted_out = True
    state = get_contact_whatsapp_state(lead=lead, phone=phone)
    return JsonResponse({'ok': True, 'opted_out': opted_out, 'wa_state': state})


# ---------------------------------------------------------------------------
# Message Inspector, Queue & Provider Diagnostics
# ---------------------------------------------------------------------------

@login_required
@require_GET
def message_detail_api(request, pk):
    if not _can_use_messaging(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    log = get_object_or_404(MessageLog.objects.select_related('lead', 'campaign', 'template', 'media_asset', 'sent_by'), pk=pk)
    if not _is_manager(request.user) and log.sent_by_id != request.user.pk:
        if not (log.lead and user_can_access_lead(request.user, log.lead)):
            return JsonResponse({'error': 'Forbidden'}, status=403)
    return JsonResponse({
        'id': log.pk,
        'channel': log.channel,
        'direction': log.direction,
        'mode': log.get_mode_display(),
        'status': log.status,
        'status_display': log.get_status_display(),
        'recipient_name': log.recipient_name,
        'recipient_phone': log.recipient_phone,
        'recipient_email': log.recipient_email,
        'subject': log.subject,
        'body_text': log.body_text,
        'body_html': log.body_html,
        'media_type': log.media_type,
        'media_url': log.media_url,
        'video_url': log.video_url,
        'cta_label': log.cta_label,
        'cta_url': log.cta_url,
        'provider_name': log.provider_name,
        'provider_message_id': log.provider_message_id,
        'error_code': log.error_code,
        'error_message': log.error_message,
        'open_count': log.open_count,
        'click_count': log.click_count,
        'attempts': log.attempts,
        'created_at': timezone.localtime(log.created_at).strftime('%d %b %Y, %I:%M %p'),
        'sent_at': timezone.localtime(log.sent_at).strftime('%d %b %Y, %I:%M %p') if log.sent_at else '',
        'delivered_at': timezone.localtime(log.delivered_at).strftime('%d %b %Y, %I:%M %p') if log.delivered_at else '',
        'read_at': timezone.localtime(log.read_at).strftime('%d %b %Y, %I:%M %p') if log.read_at else '',
        'metadata': log.metadata,
    })


@login_required
@require_POST
def retry_message_api(request, pk):
    if not _can_use_messaging(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    log = get_object_or_404(MessageLog, pk=pk)
    if not _is_manager(request.user) and log.sent_by_id != request.user.pk:
        return JsonResponse({'error': 'Forbidden'}, status=403)
    log.status = MessageLog.Status.QUEUED
    log.attempts = 0
    log.error_code = ''
    log.error_message = ''
    log.scheduled_for = timezone.now()
    log.save(update_fields=['status', 'attempts', 'error_code', 'error_message', 'scheduled_for', 'updated_at'])
    dispatch_message_log(log)
    return JsonResponse({
        'status': log.status,
        'status_display': log.get_status_display(),
        'provider_message_id': log.provider_message_id,
        'error_message': log.error_message,
    })


@login_required
@require_POST
def process_queue_api(request):
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Only management can process the global queue.'}, status=403)
    stats = process_pending_queue(limit=100)
    return JsonResponse({'status': 'ok', **stats})


@login_required
@require_POST
def test_channel_api(request):
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Only management can run provider tests.'}, status=403)
    data = _json_payload(request)
    channel = (data.get('channel') or 'WHATSAPP').upper()
    destination = (data.get('destination') or '').strip()
    if channel not in {MessageLog.Channel.WHATSAPP, MessageLog.Channel.EMAIL}:
        return JsonResponse({'error': 'Invalid channel.'}, status=400)
    if not destination:
        return JsonResponse({'error': 'Enter a destination phone or email address.'}, status=400)
    log = send_channel_test(channel, destination, request.user)
    ok = log.status in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED}
    prov_resp = (log.metadata or {}).get('provider_response') if isinstance(log.metadata, dict) else {}
    handoff_urls = prov_resp.get('handoff_urls') if isinstance(prov_resp, dict) else {}
    return JsonResponse({
        'ok': ok,
        'status': log.status,
        'provider': log.provider_name,
        'provider_message_id': log.provider_message_id,
        'handoff_web_url': handoff_urls.get('web_link', '') if isinstance(handoff_urls, dict) else '',
        'error_code': log.error_code,
        'error_message': log.error_message,
    })


@login_required
@require_POST
def whatsapp_verify_api(request):
    """Live provider connection verification (Meta WABA Quality Rating & Tier / AiSensy / BSP / Sandbox)."""
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Only management can verify provider connection.'}, status=403)
    result = verify_whatsapp_connection()
    return JsonResponse(result, status=200 if result.get('ok') else 400)


@login_required
@require_POST
def templates_sync_meta_api(request):
    """Pulls official Meta WABA message templates + approval statuses directly into Vaani CRM."""
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Only management can sync Meta templates.'}, status=403)
    result = sync_meta_templates(user=request.user)
    return JsonResponse(result, status=200 if result.get('ok') else 400)


@login_required
@require_POST
def template_submit_meta_api(request, pk):
    """Submits a local Vaani template to Meta WABA for official approval."""
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Only management can submit templates to Meta.'}, status=403)
    tpl = get_object_or_404(MessageTemplate, pk=pk)
    result = submit_template_to_meta(tpl)
    return JsonResponse(result, status=200 if result.get('ok') else 400)


# ---------------------------------------------------------------------------
# Bulk Broadcast Campaign Actions, Analytics, Retargeting, Test & Excel Export
# ---------------------------------------------------------------------------

@login_required
@require_POST
def campaign_action_api(request, pk):
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    campaign = get_object_or_404(Campaign, pk=pk)
    data = _json_payload(request)
    action = (data.get('action') or '').strip().lower()
    extra_resp = {}

    if action == 'launch' and campaign.status == Campaign.Status.DRAFT:
        launch_campaign(campaign, user=request.user, dispatch_inline_limit=30)
    elif action == 'pause' and campaign.status in {Campaign.Status.RUNNING, Campaign.Status.SCHEDULED}:
        campaign.status = Campaign.Status.PAUSED
        campaign.save(update_fields=['status', 'updated_at'])
    elif action == 'resume' and campaign.status == Campaign.Status.PAUSED:
        campaign.status = Campaign.Status.RUNNING
        campaign.save(update_fields=['status', 'updated_at'])
        process_pending_queue(limit=50, campaign_id=campaign.pk)
    elif action == 'cancel' and campaign.status not in {Campaign.Status.COMPLETED, Campaign.Status.CANCELLED}:
        campaign.status = Campaign.Status.CANCELLED
        campaign.save(update_fields=['status', 'updated_at'])
        MessageLog.objects.filter(campaign=campaign, status=MessageLog.Status.QUEUED).update(
            status=MessageLog.Status.SKIPPED, error_code='CAMPAIGN_CANCELLED', error_message='Campaign cancelled by admin.',
        )
    elif action == 'dispatch_now' and campaign.status in {Campaign.Status.RUNNING, Campaign.Status.SCHEDULED}:
        if campaign.status == Campaign.Status.SCHEDULED:
            campaign.status = Campaign.Status.RUNNING
            campaign.started_at = timezone.now()
            campaign.save(update_fields=['status', 'started_at', 'updated_at'])
            MessageLog.objects.filter(campaign=campaign, status=MessageLog.Status.QUEUED).update(scheduled_for=timezone.now())
        process_pending_queue(limit=100, campaign_id=campaign.pk)
    elif action == 'retry_failed':
        extra_resp = retry_failed_campaign_messages(campaign, limit=100)
    else:
        return JsonResponse({'error': f'Unsupported action "{action}" for status {campaign.status}.'}, status=400)

    refresh_campaign_counters(campaign)
    return JsonResponse({
        'status': campaign.status,
        'status_display': campaign.get_status_display(),
        'progress_pct': campaign.progress_pct,
        'total_recipients': campaign.total_recipients,
        'sent_count': campaign.sent_total,
        'delivered_count': campaign.delivered_total,
        'read_count': campaign.read_count,
        'replied_count': campaign.replied_count,
        'queued_count': campaign.queued_count,
        'failed_count': campaign.failed_count,
        **extra_resp,
    })


@login_required
@require_GET
def campaign_analytics_api(request, pk):
    """AiSensy-style Campaign Delivery Funnel, Error Breakdown & Recipient List."""
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    campaign = get_object_or_404(Campaign.objects.select_related('template', 'source_campaign'), pk=pk)
    status_filter = (request.GET.get('status') or '').strip()
    q = (request.GET.get('q') or '').strip()
    return JsonResponse(get_campaign_analytics(campaign, status_filter=status_filter, q=q))


@login_required
@require_POST
def campaign_retarget_api(request, pk):
    """AiSensy 1-click Retargeting: extracts matching recipient segment from a campaign to prefill a follow-up broadcast."""
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    campaign = get_object_or_404(Campaign, pk=pk)
    data = _json_payload(request)
    segment = (data.get('segment') or 'read').strip().lower()
    try:
        res = get_retarget_audience(campaign, segment)
    except ValidationError as exc:
        return JsonResponse({'error': exc.messages[0] if hasattr(exc, 'messages') else str(exc)}, status=400)
    return JsonResponse({'ok': True, **res})


@login_required
@require_GET
def campaign_export_excel(request, pk):
    """Downloads styled Excel (.xlsx) report for a broadcast campaign."""
    if not _is_manager(request.user):
        return HttpResponseForbidden('Only management can export campaign reports.')
    campaign = get_object_or_404(Campaign, pk=pk)
    content = export_campaign_excel_bytes(campaign)
    safe_slug = slugify(campaign.name)[:50] or f'campaign-{campaign.pk}'
    resp = HttpResponse(
        content,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = f'attachment; filename="vaani-campaign-{safe_slug}-{campaign.pk}.xlsx"'
    return resp


@login_required
@require_POST
def campaign_send_test_api(request):
    """Sends 1 live test message of the current Broadcast Wizard content to the admin's own phone/email BEFORE launch."""
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Only management can send campaign test previews.'}, status=403)
    data = _json_payload(request)
    channel = (data.get('channel') or 'WHATSAPP').strip().upper()
    if channel not in {'WHATSAPP', 'EMAIL', 'BOTH'}:
        return JsonResponse({'error': 'Invalid channel.'}, status=400)
    test_phone = (data.get('test_phone') or '').strip()
    test_email = (data.get('test_email') or '').strip()
    if channel in {'WHATSAPP', 'BOTH'} and not test_phone:
        return JsonResponse({'error': 'Enter your WhatsApp phone number to send a live test preview.'}, status=400)
    if channel in {'EMAIL', 'BOTH'} and not test_email:
        return JsonResponse({'error': 'Enter your email address to send a live test preview.'}, status=400)

    template = None
    if str(data.get('template_id') or '').isdigit():
        template = MessageTemplate.objects.filter(pk=int(data['template_id']), is_active=True).first()
    asset = None
    if str(data.get('media_asset_id') or '').isdigit():
        asset = MediaAsset.objects.filter(pk=int(data['media_asset_id']), is_active=True).first()

    raw_vars = data.get('wa_meta_body_vars') or ''
    if isinstance(raw_vars, str):
        body_vars = [v.strip() for v in raw_vars.split(',') if v.strip()]
    elif isinstance(raw_vars, list):
        body_vars = [str(v).strip() for v in raw_vars if str(v).strip()]
    else:
        body_vars = []

    try:
        logs = send_direct_message(
            channel=channel,
            sent_by=request.user,
            recipient_name=(data.get('recipient_name') or request.user.get_full_name() or request.user.username),
            recipient_phone=test_phone,
            recipient_email=test_email,
            template=template,
            subject=(data.get('subject') or '').strip(),
            body_text=(data.get('body_text') or '').strip(),
            media_asset=asset,
            image_url=(data.get('image_url') or '').strip(),
            video_url=(data.get('video_url') or '').strip(),
            cta_label=(data.get('cta_label') or '').strip(),
            cta_url=(data.get('cta_url') or '').strip(),
            wa_meta_template_name=(data.get('wa_meta_template_name') or '').strip(),
            wa_meta_language=(data.get('wa_meta_language') or 'en').strip(),
            wa_meta_body_vars=body_vars or None,
            dispatch_now=True,
            mode=MessageLog.Mode.TEST,
        )
    except ValidationError as exc:
        return JsonResponse({'error': exc.messages[0] if hasattr(exc, 'messages') else str(exc)}, status=400)

    wa_log = next((l for l in logs if l.channel == MessageLog.Channel.WHATSAPP), logs[0])
    prov_resp = (wa_log.metadata or {}).get('provider_response') if isinstance(wa_log.metadata, dict) else {}
    handoff_urls = prov_resp.get('handoff_urls') if isinstance(prov_resp, dict) else {}
    ok = all(l.status in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED} for l in logs)
    return JsonResponse({
        'ok': ok,
        'status': wa_log.status,
        'provider': wa_log.provider_name,
        'handoff_web_url': handoff_urls.get('web_link', '') if isinstance(handoff_urls, dict) else '',
        'error_message': '; '.join(l.error_message for l in logs if l.error_message),
    })


# ---------------------------------------------------------------------------
# Automations Toggle & Test + Lead Quick Send
# ---------------------------------------------------------------------------

@login_required
@require_POST
def automation_toggle_api(request, pk):
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    rule = get_object_or_404(AutomationRule, pk=pk)
    rule.is_active = not rule.is_active
    rule.save(update_fields=['is_active', 'updated_at'])
    return JsonResponse({'id': rule.pk, 'is_active': rule.is_active})


@login_required
@require_POST
def automation_test_api(request, pk):
    """Tests an AutomationRule live on a sample lead or manager test phone/email."""
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    rule = get_object_or_404(AutomationRule.objects.select_related('template'), pk=pk)
    data = _json_payload(request)
    lead = None
    if str(data.get('lead_id') or '').isdigit():
        lead = Lead.objects.filter(pk=int(data['lead_id'])).first()
    test_phone = (data.get('phone') or '').strip()
    test_email = (data.get('email') or '').strip()
    if not lead and not test_phone and not test_email:
        lead = Lead.objects.order_by('-ai_score', '-updated_at').first()
    try:
        logs = test_automation_rule(rule, user=request.user, lead=lead, test_phone=test_phone, test_email=test_email)
    except ValidationError as exc:
        return JsonResponse({'error': exc.messages[0] if hasattr(exc, 'messages') else str(exc)}, status=400)
    ok = all(l.status in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED} for l in logs)
    return JsonResponse({
        'ok': ok,
        'dispatched': len(logs),
        'channels': [l.channel for l in logs],
        'statuses': [l.status for l in logs],
        'error_message': '; '.join(l.error_message for l in logs if l.error_message),
    })


@login_required
@require_POST
def lead_quick_send_api(request, lead_id):
    if not _can_use_messaging(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    lead = get_object_or_404(Lead, pk=lead_id)
    if not user_can_access_lead(request.user, lead):
        return JsonResponse({'error': 'You are not authorized to message this lead.'}, status=403)
    data = _json_payload(request)

    channel = (data.get('channel') or 'EMAIL').upper()
    if channel not in {'WHATSAPP', 'EMAIL', 'BOTH'}:
        return JsonResponse({'error': 'Invalid channel.'}, status=400)
    template = None
    tpl_id = data.get('template_id')
    if tpl_id and str(tpl_id).isdigit():
        template = MessageTemplate.objects.filter(pk=int(tpl_id), is_active=True).first()
    asset = None
    asset_id = data.get('media_asset_id')
    if asset_id and str(asset_id).isdigit():
        asset = MediaAsset.objects.filter(pk=int(asset_id), is_active=True).first()

    try:
        logs = send_direct_message(
            channel=channel,
            sent_by=request.user,
            lead=lead,
            template=template,
            subject=data.get('subject') or '',
            body_text=data.get('body_text') or '',
            media_asset=asset,
            image_url=data.get('image_url') or '',
            video_url=data.get('video_url') or '',
            cta_label=data.get('cta_label') or '',
            cta_url=data.get('cta_url') or '',
            dispatch_now=True,
        )
    except ValidationError as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        return JsonResponse({'error': msg}, status=400)

    return JsonResponse({
        'ok': True,
        'messages': [
            {
                'id': l.pk,
                'channel': l.channel,
                'status': l.status,
                'status_display': l.get_status_display(),
                'provider': l.provider_name,
                'provider_message_id': l.provider_message_id,
                'error_message': l.error_message,
            }
            for l in logs
        ],
    })
