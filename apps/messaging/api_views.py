import base64
import json
import logging
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import F
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.accounts.models import User
from apps.leads.models import Lead
from apps.leads.whatsapp_service import user_can_access_lead
from .models import AutomationRule, Campaign, ChannelConfig, MediaAsset, MessageLog, MessageTemplate
from .rendering import build_branded_email_html, build_lead_context, render_message_text
from .services import (
    dispatch_message_log,
    get_or_init_channel_config,
    preview_audience_reach,
    process_meta_whatsapp_webhook,
    process_pending_queue,
    record_contact_opt_out,
    refresh_campaign_counters,
    send_channel_test,
    send_direct_message,
    verify_meta_webhook_signature,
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


# ---------------------------------------------------------------------------
# Public Tracking & Official Meta WhatsApp Cloud API Webhooks
# ---------------------------------------------------------------------------

@csrf_exempt
@require_http_methods(['GET', 'POST'])
def meta_whatsapp_webhook(request):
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
    log = MessageLog.objects.filter(tracking_token=token).first()
    if log:
        now = timezone.now()
        updates = {'open_count': F('open_count') + 1}
        if not log.opened_at:
            updates['opened_at'] = now
        if log.status in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED}:
            updates['status'] = MessageLog.Status.OPENED
        MessageLog.objects.filter(pk=log.pk).update(**updates)
        if log.campaign_id:
            refresh_campaign_counters(log.campaign)
    resp = HttpResponse(PIXEL_GIF_BYTES, content_type='image/gif')
    resp['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return resp


@require_GET
def email_click_redirect(request, token):
    dest = (request.GET.get('u') or '').strip()
    if not dest.lower().startswith(('http://', 'https://')):
        return HttpResponseBadRequest('Invalid destination URL.')
    log = MessageLog.objects.filter(tracking_token=token).first()
    if log:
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
@require_GET
def audience_preview_api(request):
    if not _can_use_messaging(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    filters = {
        'temperatures': request.GET.get('temperatures', ''),
        'statuses': request.GET.get('statuses', ''),
        'min_score': request.GET.get('min_score', ''),
        'max_score': request.GET.get('max_score', ''),
        'service_id': request.GET.get('service_id', ''),
        'import_batch_id': request.GET.get('import_batch_id', ''),
        'assigned_caller_id': request.GET.get('assigned_caller_id', ''),
        'source': request.GET.get('source', ''),
        'q': request.GET.get('q', ''),
        'lead_ids': request.GET.get('lead_ids', ''),
    }
    reach = preview_audience_reach(filters, user=request.user)
    return JsonResponse(reach)


@login_required
@require_POST
def live_render_preview_api(request):
    if not _can_use_messaging(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except ValueError:
        data = request.POST

    lead = None
    lead_id = data.get('lead_id')
    if lead_id and str(lead_id).isdigit():
        candidate = Lead.objects.select_related('assigned_caller', 'service_type').filter(pk=int(lead_id)).first()
        if candidate and user_can_access_lead(request.user, candidate):
            lead = candidate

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
    return JsonResponse({
        'subject': subject,
        'body_text': body_text,
        'email_html': email_html,
        'image_url': image_url,
        'video_url': video_url,
        'asset_title': asset.title if asset else '',
        'asset_type': asset.asset_type if asset else '',
    })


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
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except ValueError:
        data = request.POST
    channel = (data.get('channel') or 'WHATSAPP').upper()
    destination = (data.get('destination') or '').strip()
    if channel not in {MessageLog.Channel.WHATSAPP, MessageLog.Channel.EMAIL}:
        return JsonResponse({'error': 'Invalid channel.'}, status=400)
    if not destination:
        return JsonResponse({'error': 'Enter a destination phone or email address.'}, status=400)
    log = send_channel_test(channel, destination, request.user)
    ok = log.status in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED}
    return JsonResponse({
        'ok': ok,
        'status': log.status,
        'provider': log.provider_name,
        'provider_message_id': log.provider_message_id,
        'error_code': log.error_code,
        'error_message': log.error_message,
    })


@login_required
@require_POST
def campaign_action_api(request, pk):
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    campaign = get_object_or_404(Campaign, pk=pk)
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except ValueError:
        data = request.POST
    action = (data.get('action') or '').strip().lower()
    if action == 'pause' and campaign.status in {Campaign.Status.RUNNING, Campaign.Status.SCHEDULED}:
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
    else:
        return JsonResponse({'error': f'Unsupported action "{action}" for status {campaign.status}.'}, status=400)
    refresh_campaign_counters(campaign)
    return JsonResponse({
        'status': campaign.status,
        'status_display': campaign.get_status_display(),
        'progress_pct': campaign.progress_pct,
        'sent_count': campaign.sent_count,
        'delivered_count': campaign.delivered_count,
        'queued_count': campaign.queued_count,
        'failed_count': campaign.failed_count,
    })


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
def lead_quick_send_api(request, lead_id):
    if not _can_use_messaging(request.user):
        return JsonResponse({'error': 'Forbidden'}, status=403)
    lead = get_object_or_404(Lead, pk=lead_id)
    if not user_can_access_lead(request.user, lead):
        return JsonResponse({'error': 'You are not authorized to message this lead.'}, status=403)
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except ValueError:
        data = request.POST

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
