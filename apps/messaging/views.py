import json
import mimetypes
from datetime import datetime
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from apps.accounts.models import User
from apps.leads.models import Lead, LeadImportBatch, Service
from apps.leads.whatsapp_service import user_can_access_lead
from .api_views import _can_use_messaging, _is_manager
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
from .rendering import TEMPLATE_VARIABLES
from .services import (
    get_contact_whatsapp_state,
    get_or_init_channel_config,
    launch_campaign,
    list_whatsapp_conversations,
    preview_audience_reach,
    send_direct_message,
)


def _hub_url(tab: str = '', extra: str = '') -> str:
    base = reverse('messaging:hub')
    parts = []
    if tab:
        parts.append(f'tab={tab}')
    if extra:
        parts.append(extra.lstrip('&'))
    return f'{base}?{"&".join(parts)}' if parts else base


@login_required
def messaging_hub(request):
    if not _can_use_messaging(request.user):
        raise PermissionDenied('You do not have access to Messaging & Campaigns.')

    is_mgr = _is_manager(request.user)
    wa_cfg = get_or_init_channel_config(ChannelConfig.Channel.WHATSAPP)
    em_cfg = get_or_init_channel_config(ChannelConfig.Channel.EMAIL)

    # Tabs (AiSensy workflow order): livechat | campaigns | compose | templates | automations | logs | settings
    allowed_tabs = ['livechat', 'campaigns', 'compose', 'templates', 'automations', 'logs']
    if is_mgr:
        allowed_tabs.append('settings')
    raw_tab = request.GET.get('tab', '').strip().lower()
    if raw_tab in allowed_tabs:
        initial_tab = raw_tab
    elif request.GET.get('lead_id'):
        initial_tab = 'compose'
    else:
        initial_tab = 'livechat'

    # Scoped logs queryset
    logs_qs = MessageLog.objects.select_related('lead', 'campaign', 'template', 'media_asset', 'sent_by')
    if not is_mgr:
        logs_qs = logs_qs.filter(Q(sent_by=request.user) | Q(lead__assigned_caller=request.user))

    # KPI analytics (last 30 days + overall)
    thirty_days_ago = timezone.now() - timezone.timedelta(days=30)
    recent_logs = logs_qs.filter(created_at__gte=thirty_days_ago, direction=MessageLog.Direction.OUTBOUND)
    wa_recent = recent_logs.filter(channel=MessageLog.Channel.WHATSAPP)
    em_recent = recent_logs.filter(channel=MessageLog.Channel.EMAIL)

    wa_total = wa_recent.count()
    wa_delivered = wa_recent.filter(status__in=[MessageLog.Status.DELIVERED, MessageLog.Status.READ]).count()
    wa_read = wa_recent.filter(status=MessageLog.Status.READ).count()
    wa_sent_or_better = wa_recent.filter(status__in=[MessageLog.Status.SENT, MessageLog.Status.DELIVERED, MessageLog.Status.READ]).count()
    wa_delivery_pct = int(round((wa_delivered / wa_sent_or_better) * 100)) if wa_sent_or_better else 0

    em_total = em_recent.count()
    em_opened = em_recent.filter(open_count__gt=0).count()
    em_clicked = em_recent.filter(click_count__gt=0).count()
    em_sent_or_better = em_recent.filter(status__in=[
        MessageLog.Status.SENT, MessageLog.Status.DELIVERED, MessageLog.Status.OPENED, MessageLog.Status.CLICKED,
    ]).count()
    em_open_pct = int(round((em_opened / em_sent_or_better) * 100)) if em_sent_or_better else 0

    queued_total = logs_qs.filter(status=MessageLog.Status.QUEUED).count()
    failed_total = recent_logs.filter(status=MessageLog.Status.FAILED).count()
    inbound_total = logs_qs.filter(direction=MessageLog.Direction.INBOUND).count()

    # Log filters
    log_channel = request.GET.get('log_channel', '').strip().upper()
    log_status = request.GET.get('log_status', '').strip().upper()
    log_mode = request.GET.get('log_mode', '').strip().upper()
    log_q = request.GET.get('log_q', '').strip()

    filtered_logs = logs_qs
    if log_channel in {MessageLog.Channel.WHATSAPP, MessageLog.Channel.EMAIL}:
        filtered_logs = filtered_logs.filter(channel=log_channel)
    if log_status:
        filtered_logs = filtered_logs.filter(status=log_status)
    if log_mode:
        filtered_logs = filtered_logs.filter(mode=log_mode)
    if log_q:
        filtered_logs = filtered_logs.filter(
            Q(recipient_name__icontains=log_q)
            | Q(recipient_phone__icontains=log_q)
            | Q(recipient_email__icontains=log_q)
            | Q(subject__icontains=log_q)
            | Q(body_text__icontains=log_q)
        )

    paginator = Paginator(filtered_logs, 40)
    logs_page = paginator.get_page(request.GET.get('page'))

    # Leads picker for Quick Send (top 120 recent accessible leads + AJAX live search for all leads)
    leads_qs = Lead.objects.select_related('assigned_caller', 'service_type').order_by('-ai_score', '-updated_at')
    if not is_mgr:
        leads_qs = leads_qs.filter(assigned_caller=request.user)
    quick_leads = list(leads_qs[:120])

    # Pre-selected lead or bulk filter from /leads/ directory link
    preselected_lead = None
    preselected_lead_wa_state = None
    pre_lead_id = request.GET.get('lead_id', '').strip()
    if pre_lead_id.isdigit():
        cand = Lead.objects.filter(pk=int(pre_lead_id)).first()
        if cand and user_can_access_lead(request.user, cand):
            preselected_lead = cand
            preselected_lead_wa_state = get_contact_whatsapp_state(lead=cand)

    prefill_campaign_filters = {
        'audience_mode': request.GET.get('audience_mode', 'crm_segment').strip() or 'crm_segment',
        'temperatures': request.GET.get('temperatures', ''),
        'statuses': request.GET.get('statuses', ''),
        'lead_ids': request.GET.get('lead_ids', ''),
        'service_id': request.GET.get('service_id', ''),
        'import_batch_id': request.GET.get('import_batch_id', ''),
        'q': request.GET.get('q', ''),
    }
    initial_reach = preview_audience_reach(prefill_campaign_filters, user=request.user)

    templates_list = list(MessageTemplate.objects.select_related('media_asset').filter(is_active=True).order_by('name'))
    media_assets = list(MediaAsset.objects.filter(is_active=True).order_by('-created_at')[:60])
    campaigns = list(Campaign.objects.select_related('template', 'media_asset', 'created_by', 'source_campaign').order_by('-created_at')[:50])
    automations = list(AutomationRule.objects.select_related('template', 'template__media_asset').order_by('-is_active', 'name'))

    # Initial 2-way WhatsApp Live Chat threads
    initial_conversations = list_whatsapp_conversations(request.user, filter_mode='all', limit=40)
    active_24h_count = sum(1 for c in initial_conversations if c.get('within_24h'))
    needs_reply_count = sum(1 for c in initial_conversations if c.get('needs_reply'))

    # Serialize templates cleanly for JS template auto-fill & AiSensy live phone preview
    templates_json = [
        {
            'id': t.pk,
            'name': t.name,
            'channel': t.channel,
            'category': t.category,
            'header_text': t.header_text,
            'subject': t.subject,
            'body_text': t.body_text,
            'footer_text': t.footer_text,
            'buttons': t.buttons or [],
            'media_asset_id': t.media_asset_id or '',
            'image_url': t.image_url,
            'video_url': t.video_url,
            'cta_label': t.cta_label,
            'cta_url': t.cta_url,
            'wa_meta_template_name': t.wa_meta_template_name,
            'wa_meta_language': t.wa_meta_language,
            'wa_meta_header_type': t.wa_meta_header_type,
            'wa_meta_body_vars': t.wa_meta_body_vars or [],
            'wa_meta_status': t.wa_meta_status,
            'wa_meta_category': t.wa_meta_category,
        }
        for t in templates_list
    ]

    # Webhook callback URL & detected live origin
    webhook_url = request.build_absolute_uri(reverse('messaging:webhook-whatsapp'))
    detected_origin = request.build_absolute_uri('/').rstrip('/')
    opted_out_contacts = list(
        ContactPreference.objects.select_related('lead')
        .filter(Q(whatsapp_opted_out=True) | Q(email_opted_out=True))
        .order_by('-opted_out_at')[:60]
    )
    opted_out_count = ContactPreference.objects.filter(Q(whatsapp_opted_out=True) | Q(email_opted_out=True)).count()

    from apps.accounts.capabilities import can_access_calling_workspace, is_management_user

    context = {
        'section': 'messaging',
        'can_manage': is_management_user(request.user),
        'can_call': can_access_calling_workspace(request.user),
        'can_manage_employees': request.user.role in {'SUPER_ADMIN', 'ADMIN'},
        'can_finance': request.user.role in {'SUPER_ADMIN', 'ADMIN', 'ACCOUNTANT'},
        'display_name': request.user.get_full_name() or request.user.username,
        'current_time': timezone.localtime(),
        'workspace_timezone': timezone.get_current_timezone_name(),
        'is_manager': is_mgr,
        'initial_tab': initial_tab,
        'wa_cfg': wa_cfg,
        'em_cfg': em_cfg,
        'wa_health': wa_cfg.health_meta,
        'webhook_url': webhook_url,
        'detected_origin': detected_origin,
        'wa_masked_token': wa_cfg.masked_secret('access_token', 'WHATSAPP_ACCESS_TOKEN'),
        'wa_masked_secret': wa_cfg.masked_secret('app_secret', 'WHATSAPP_APP_SECRET'),
        'wa_masked_aisensy_key': wa_cfg.masked_secret('aisensy_api_key', 'AISENSY_API_KEY'),
        'wa_masked_bsp_key': wa_cfg.masked_secret('bsp_api_key', 'WHATSAPP_BSP_API_KEY'),
        'em_masked_smtp_pass': em_cfg.masked_secret('smtp_password', 'MESSAGING_SMTP_PASSWORD'),
        'em_masked_resend_key': em_cfg.masked_secret('resend_api_key', 'RESEND_API_KEY'),
        'em_masked_brevo_key': em_cfg.masked_secret('brevo_api_key', 'BREVO_API_KEY'),
        'kpis': {
            'total_30d': wa_total + em_total,
            'wa_total': wa_total,
            'wa_delivered': wa_delivered,
            'wa_read': wa_read,
            'wa_delivery_pct': wa_delivery_pct,
            'em_total': em_total,
            'em_opened': em_opened,
            'em_clicked': em_clicked,
            'em_open_pct': em_open_pct,
            'active_campaigns': sum(1 for c in campaigns if c.status in {Campaign.Status.RUNNING, Campaign.Status.SCHEDULED}),
            'active_automations': sum(1 for r in automations if r.is_active),
            'queued_total': queued_total,
            'failed_total': failed_total,
            'inbound_total': inbound_total,
            'opted_out_count': opted_out_count,
            'active_24h_count': active_24h_count,
            'needs_reply_count': needs_reply_count,
            'total_conversations': len(initial_conversations),
        },
        'initial_conversations': initial_conversations,
        'quick_leads': quick_leads,
        'preselected_lead': preselected_lead,
        'preselected_lead_wa_state': preselected_lead_wa_state,
        'templates': templates_list,
        'templates_json': templates_json,
        'media_assets': media_assets,
        'campaigns': campaigns,
        'automations': automations,
        'opted_out_contacts': opted_out_contacts,
        'logs_page': logs_page,
        'log_filters': {
            'channel': log_channel,
            'status': log_status,
            'mode': log_mode,
            'q': log_q,
        },
        'prefill_campaign_filters': prefill_campaign_filters,
        'initial_reach': initial_reach,
        'lead_temperatures': Lead.Temperature.choices,
        'lead_statuses': Lead.Status.choices,
        'services': Service.objects.filter(is_active=True).order_by('name'),
        'import_batches': LeadImportBatch.objects.order_by('-created_at')[:40],
        'callers': User.objects.filter(
            Q(role=User.Role.CALLER) | Q(can_act_as_caller=True), is_active=True,
        ).order_by('first_name', 'username'),
        'automation_triggers': AutomationRule.Trigger.choices,
        'template_categories': MessageTemplate.Category.choices,
        'template_header_types': MessageTemplate.MetaHeaderType.choices,
        'template_meta_statuses': MessageTemplate.MetaStatus.choices,
        'template_variables': TEMPLATE_VARIABLES,
        'asset_types': MediaAsset.AssetType.choices,
        'log_statuses': MessageLog.Status.choices,
        'log_modes': MessageLog.Mode.choices,
    }
    return render(request, 'messaging/hub.html', context)


@login_required
@require_POST
def direct_send_submit(request):
    if not _can_use_messaging(request.user):
        raise PermissionDenied('Forbidden')

    channel = (request.POST.get('channel') or 'WHATSAPP').strip().upper()
    if channel not in {'WHATSAPP', 'EMAIL', 'BOTH'}:
        messages.error(request, 'Please select a valid channel (WhatsApp, Email, or Both).')
        return redirect(_hub_url('compose'))

    lead = None
    lead_id = (request.POST.get('lead_id') or '').strip()
    if lead_id.isdigit():
        cand = Lead.objects.filter(pk=int(lead_id)).first()
        if cand and user_can_access_lead(request.user, cand):
            lead = cand

    template = None
    tpl_id = (request.POST.get('template_id') or '').strip()
    if tpl_id.isdigit():
        template = MessageTemplate.objects.filter(pk=int(tpl_id), is_active=True).first()

    asset = None
    asset_id = (request.POST.get('media_asset_id') or '').strip()
    if asset_id.isdigit():
        asset = MediaAsset.objects.filter(pk=int(asset_id), is_active=True).first()

    # Optional inline upload right from composer!
    upload_file = request.FILES.get('inline_media_file')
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
            messages.error(request, f'Attachment error: {exc.messages[0]}')
            return redirect(_hub_url('compose'))

    raw_vars = (request.POST.get('wa_meta_body_vars') or '').strip()
    body_vars = [v.strip() for v in raw_vars.split(',') if v.strip()] or None

    try:
        logs = send_direct_message(
            channel=channel,
            sent_by=request.user,
            lead=lead,
            recipient_name=(request.POST.get('recipient_name') or '').strip(),
            recipient_phone=(request.POST.get('recipient_phone') or '').strip(),
            recipient_email=(request.POST.get('recipient_email') or '').strip(),
            template=template,
            subject=(request.POST.get('subject') or '').strip(),
            body_text=(request.POST.get('body_text') or '').strip(),
            media_asset=asset,
            image_url=(request.POST.get('image_url') or '').strip(),
            video_url=(request.POST.get('video_url') or '').strip(),
            cta_label=(request.POST.get('cta_label') or '').strip(),
            cta_url=(request.POST.get('cta_url') or '').strip(),
            wa_meta_template_name=(request.POST.get('wa_meta_template_name') or '').strip(),
            wa_meta_language=(request.POST.get('wa_meta_language') or 'en').strip(),
            wa_meta_body_vars=body_vars,
            dispatch_now=True,
        )
        ok_count = sum(1 for l in logs if l.status in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED})
        if ok_count == len(logs):
            ch_names = ' + '.join(l.get_channel_display() for l in logs)
            messages.success(request, f'Message dispatched via {ch_names} ({logs[0].provider_name}).')
        else:
            errs = '; '.join(f'{l.channel}: {l.error_message or l.status}' for l in logs if l.status not in {MessageLog.Status.SENT, MessageLog.Status.DELIVERED})
            messages.warning(request, f'Partial / failed delivery: {errs}')
    except ValidationError as exc:
        messages.error(request, exc.messages[0] if hasattr(exc, 'messages') else str(exc))
        return redirect(_hub_url('compose'))

    next_url = (request.POST.get('next') or '').strip()
    if next_url.startswith('/'):
        return redirect(next_url)
    if channel in {'WHATSAPP', 'BOTH'}:
        if lead:
            return redirect(_hub_url('livechat', f'lead_id={lead.pk}'))
        return redirect(_hub_url('livechat'))
    return redirect(_hub_url('logs'))


@login_required
@require_POST
def campaign_create_submit(request):
    if not _is_manager(request.user):
        raise PermissionDenied('Only management can launch bulk campaigns.')

    name = (request.POST.get('name') or '').strip()
    channel = (request.POST.get('channel') or 'WHATSAPP').strip().upper()
    if not name:
        messages.error(request, 'Campaign name is required.')
        return redirect(_hub_url('campaigns'))
    if channel not in {'WHATSAPP', 'EMAIL', 'BOTH'}:
        messages.error(request, 'Select a valid campaign channel.')
        return redirect(_hub_url('campaigns'))

    template = None
    tpl_id = (request.POST.get('template_id') or '').strip()
    if tpl_id.isdigit():
        template = MessageTemplate.objects.filter(pk=int(tpl_id), is_active=True).first()

    asset = None
    asset_id = (request.POST.get('media_asset_id') or '').strip()
    if asset_id.isdigit():
        asset = MediaAsset.objects.filter(pk=int(asset_id), is_active=True).first()

    body_text = (request.POST.get('body_text') or '').strip()
    if not body_text and not template:
        messages.error(request, 'Select a template or enter a campaign message body.')
        return redirect(_hub_url('campaigns'))

    scheduled_at = None
    sched_raw = (request.POST.get('scheduled_at') or '').strip()
    if sched_raw:
        try:
            dt = datetime.fromisoformat(sched_raw)
            if timezone.is_naive(dt):
                dt = timezone.make_aware(dt, timezone.get_current_timezone())
            scheduled_at = dt
        except ValueError:
            messages.error(request, 'Invalid scheduled date/time format.')
            return redirect(_hub_url('campaigns'))

    # Combine pasted extra_recipients + uploaded CSV file (up to 2 MB)
    extra_text = (request.POST.get('extra_recipients') or '').strip()
    csv_file = request.FILES.get('csv_file')
    if csv_file:
        if csv_file.size > 2 * 1024 * 1024:
            messages.error(request, 'CSV file must be smaller than 2 MB.')
            return redirect(_hub_url('campaigns'))
        try:
            csv_content = csv_file.read().decode('utf-8-sig', errors='replace').strip()
            if csv_content:
                extra_text = f'{csv_content}\n{extra_text}'.strip() if extra_text else csv_content
        except Exception:
            messages.error(request, 'Could not read uploaded CSV file. Please upload a valid UTF-8 CSV.')
            return redirect(_hub_url('campaigns'))

    audience_mode = (request.POST.get('audience_mode') or 'crm_segment').strip().lower()
    if audience_mode not in {'crm_segment', 'csv_manual', 'retarget'}:
        audience_mode = 'crm_segment'

    filters = {
        'audience_mode': audience_mode,
        'temperatures': request.POST.getlist('temperatures'),
        'statuses': request.POST.getlist('statuses'),
        'min_score': (request.POST.get('min_score') or '').strip(),
        'max_score': (request.POST.get('max_score') or '').strip(),
        'service_id': (request.POST.get('service_id') or '').strip(),
        'import_batch_id': (request.POST.get('import_batch_id') or '').strip(),
        'assigned_caller_id': (request.POST.get('assigned_caller_id') or '').strip(),
        'source': (request.POST.get('source') or '').strip(),
        'q': (request.POST.get('q') or '').strip(),
        'lead_ids': (request.POST.get('lead_ids') or '').strip(),
        'extra_recipients': extra_text,
        'respect_quiet_hours': request.POST.get('respect_quiet_hours') == 'on',
    }

    try:
        throttle = max(1, min(600, int(request.POST.get('throttle_per_minute') or 45)))
    except ValueError:
        throttle = 45

    raw_vars = (request.POST.get('wa_meta_body_vars') or '').strip()
    meta_vars = [v.strip() for v in raw_vars.split(',') if v.strip()]
    if not meta_vars and template:
        meta_vars = list(template.wa_meta_body_vars or [])

    source_campaign = None
    src_id = (request.POST.get('source_campaign_id') or '').strip()
    if src_id.isdigit():
        source_campaign = Campaign.objects.filter(pk=int(src_id)).first()

    campaign = Campaign.objects.create(
        name=name,
        description=(request.POST.get('description') or '').strip(),
        channel=channel,
        template=template,
        subject=(request.POST.get('subject') or (template.subject if template else '')).strip(),
        body_text=body_text or (template.body_text if template else ''),
        media_asset=asset or (template.media_asset if template else None),
        image_url=(request.POST.get('image_url') or (template.image_url if template else '')).strip(),
        video_url=(request.POST.get('video_url') or (template.video_url if template else '')).strip(),
        cta_label=(request.POST.get('cta_label') or (template.cta_label if template else '')).strip(),
        cta_url=(request.POST.get('cta_url') or (template.cta_url if template else '')).strip(),
        wa_meta_template_name=(request.POST.get('wa_meta_template_name') or (template.wa_meta_template_name if template else '')).strip(),
        wa_meta_language=(request.POST.get('wa_meta_language') or (template.wa_meta_language if template else 'en')).strip(),
        wa_meta_body_vars=meta_vars,
        audience_filters=filters,
        source_campaign=source_campaign,
        retarget_segment=(request.POST.get('retarget_segment') or '').strip()[:32],
        scheduled_at=scheduled_at,
        throttle_per_minute=throttle,
        created_by=request.user,
    )

    launch_mode = (request.POST.get('launch_mode') or 'launch').strip()
    if launch_mode == 'draft':
        messages.success(request, f'Campaign "{campaign.name}" saved as Draft. Click Launch anytime from the Campaigns table.')
    else:
        launch_campaign(campaign, user=request.user, dispatch_inline_limit=30)
        if campaign.total_recipients == 0:
            messages.warning(request, f'Campaign "{campaign.name}" matched 0 reachable recipients for {campaign.get_channel_display()}.')
        elif campaign.status == Campaign.Status.SCHEDULED:
            messages.success(request, f'Campaign "{campaign.name}" scheduled for {campaign.total_recipients} recipients.')
        else:
            messages.success(
                request,
                f'Campaign "{campaign.name}" launched for {campaign.total_recipients} recipients '
                f'({campaign.sent_total} dispatched, {campaign.queued_count} queued).',
            )
    return redirect(_hub_url('campaigns'))


@login_required
@require_POST
def automation_create_submit(request):
    if not _is_manager(request.user):
        raise PermissionDenied('Only management can manage automation rules.')

    name = (request.POST.get('name') or '').strip()
    trigger = (request.POST.get('trigger') or '').strip()
    channel = (request.POST.get('channel') or 'WHATSAPP').strip().upper()
    tpl_id = (request.POST.get('template_id') or '').strip()

    if not name or trigger not in dict(AutomationRule.Trigger.choices) or not tpl_id.isdigit():
        messages.error(request, 'Please fill in Rule Name, Trigger Event, and Message Template.')
        return redirect(_hub_url('automations'))

    template = get_object_or_404(MessageTemplate, pk=int(tpl_id))
    conditions = {}
    if request.POST.get('target_status'):
        conditions['target_status'] = request.POST.get('target_status').strip().upper()
    if request.POST.get('target_outcome'):
        conditions['target_outcome'] = request.POST.get('target_outcome').strip().upper()
    if request.POST.get('service_id') and request.POST.get('service_id').isdigit():
        conditions['service_id'] = int(request.POST.get('service_id'))
    if request.POST.get('source_contains'):
        conditions['source_contains'] = request.POST.get('source_contains').strip()

    try:
        delay = max(0, int(request.POST.get('delay_minutes') or 0))
    except ValueError:
        delay = 0
    try:
        cooldown = max(0, int(request.POST.get('cooldown_hours') or 24))
    except ValueError:
        cooldown = 24

    AutomationRule.objects.create(
        name=name,
        description=(request.POST.get('description') or '').strip(),
        trigger=trigger,
        channel=channel if channel in {'WHATSAPP', 'EMAIL', 'BOTH'} else 'WHATSAPP',
        template=template,
        conditions=conditions,
        delay_minutes=delay,
        cooldown_hours=cooldown,
        respect_quiet_hours=request.POST.get('respect_quiet_hours') == 'on',
        is_active=request.POST.get('is_active') == 'on',
        created_by=request.user,
    )
    messages.success(request, f'Automation rule "{name}" created.')
    return redirect(_hub_url('automations'))


@login_required
@require_POST
def automation_delete_submit(request, pk):
    if not _is_manager(request.user):
        raise PermissionDenied('Forbidden')
    rule = get_object_or_404(AutomationRule, pk=pk)
    rule_name = rule.name
    rule.delete()
    messages.success(request, f'Automation rule "{rule_name}" deleted.')
    return redirect(_hub_url('automations'))


@login_required
@require_POST
def template_save_submit(request):
    if not _is_manager(request.user):
        raise PermissionDenied('Only management can manage omnichannel templates.')

    name = (request.POST.get('name') or '').strip()
    body_text = (request.POST.get('body_text') or '').strip()
    if not name or not body_text:
        messages.error(request, 'Template name and message body are required.')
        return redirect(_hub_url('templates'))

    tpl_id = (request.POST.get('template_id') or '').strip()
    asset = None
    asset_id = (request.POST.get('media_asset_id') or '').strip()
    if asset_id.isdigit():
        asset = MediaAsset.objects.filter(pk=int(asset_id), is_active=True).first()

    raw_vars = (request.POST.get('wa_meta_body_vars') or '').strip()
    meta_vars = [v.strip() for v in raw_vars.split(',') if v.strip()]

    channel = (request.POST.get('channel') or 'BOTH').strip().upper()
    if channel not in {'WHATSAPP', 'EMAIL', 'BOTH'}:
        channel = 'BOTH'
    category = (request.POST.get('category') or 'FOLLOWUP').strip().upper()
    if category not in dict(MessageTemplate.Category.choices):
        category = 'FOLLOWUP'
    header_type = (request.POST.get('wa_meta_header_type') or 'NONE').strip().upper()
    if header_type not in dict(MessageTemplate.MetaHeaderType.choices):
        header_type = 'NONE'

    # Parse quick reply / CTA buttons (up to 3)
    buttons = []
    raw_buttons_json = (request.POST.get('buttons_json') or '').strip()
    if raw_buttons_json:
        try:
            parsed = json.loads(raw_buttons_json)
            if isinstance(parsed, list):
                for b in parsed[:3]:
                    if isinstance(b, dict) and (b.get('text') or '').strip():
                        buttons.append({
                            'type': str(b.get('type') or 'QUICK_REPLY').upper(),
                            'text': str(b.get('text') or '').strip()[:25],
                            'url': str(b.get('url') or '').strip()[:300],
                            'phone': str(b.get('phone') or '').strip()[:25],
                        })
        except ValueError:
            pass
    else:
        for idx in (1, 2, 3):
            b_txt = (request.POST.get(f'btn_text_{idx}') or '').strip()[:25]
            if b_txt:
                buttons.append({
                    'type': (request.POST.get(f'btn_type_{idx}') or 'QUICK_REPLY').strip().upper(),
                    'text': b_txt,
                    'url': (request.POST.get(f'btn_url_{idx}') or '').strip()[:300],
                    'phone': (request.POST.get(f'btn_phone_{idx}') or '').strip()[:25],
                })

    if tpl_id.isdigit():
        tpl = get_object_or_404(MessageTemplate, pk=int(tpl_id))
    else:
        base_slug = slugify(name)[:140] or 'template'
        slug = base_slug
        n = 2
        while MessageTemplate.objects.filter(slug=slug).exists():
            slug = f'{base_slug}-{n}'
            n += 1
        tpl = MessageTemplate(slug=slug, created_by=request.user)

    tpl.name = name
    tpl.channel = channel
    tpl.category = category
    tpl.header_text = (request.POST.get('header_text') or '').strip()[:120]
    tpl.subject = (request.POST.get('subject') or '').strip()
    tpl.body_text = body_text
    tpl.footer_text = (request.POST.get('footer_text') or '').strip()[:120]
    tpl.buttons = buttons
    tpl.media_asset = asset
    tpl.image_url = (request.POST.get('image_url') or '').strip()
    tpl.video_url = (request.POST.get('video_url') or '').strip()
    tpl.cta_label = (request.POST.get('cta_label') or '').strip()
    tpl.cta_url = (request.POST.get('cta_url') or '').strip()
    tpl.wa_meta_template_name = (request.POST.get('wa_meta_template_name') or '').strip()
    tpl.wa_meta_language = (request.POST.get('wa_meta_language') or 'en').strip()
    tpl.wa_meta_header_type = header_type
    tpl.wa_meta_category = (request.POST.get('wa_meta_category') or '').strip().upper()[:32]
    tpl.wa_meta_body_vars = meta_vars
    tpl.updated_by = request.user
    tpl.save()
    messages.success(request, f'Template "{tpl.name}" saved.')
    return redirect(_hub_url('templates'))


@login_required
@require_POST
def template_delete_submit(request, pk):
    if not _is_manager(request.user):
        raise PermissionDenied('Forbidden')
    tpl = get_object_or_404(MessageTemplate, pk=pk)
    tpl.is_active = False
    tpl.save(update_fields=['is_active', 'updated_at'])
    messages.success(request, f'Template "{tpl.name}" archived.')
    return redirect(_hub_url('templates'))


@login_required
@require_POST
def media_upload_submit(request):
    if not _can_use_messaging(request.user):
        raise PermissionDenied('Forbidden')

    title = (request.POST.get('title') or '').strip()
    asset_type = (request.POST.get('asset_type') or MediaAsset.AssetType.IMAGE).strip().upper()
    external_url = (request.POST.get('external_url') or '').strip()
    file_obj = request.FILES.get('file')

    if asset_type not in dict(MediaAsset.AssetType.choices):
        asset_type = MediaAsset.AssetType.IMAGE

    if not file_obj and not external_url:
        messages.error(request, 'Upload an image/video/PDF file or enter a video/image link.')
        return redirect(_hub_url('templates'))

    if not title:
        title = (file_obj.name if file_obj else external_url)[:150]

    mime = ''
    if file_obj:
        try:
            validate_media_upload(file_obj)
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
            return redirect(_hub_url('templates'))
        mime = file_obj.content_type or mimetypes.guess_type(file_obj.name)[0] or ''

    asset = MediaAsset(
        title=title[:160],
        asset_type=asset_type,
        file=file_obj if file_obj else None,
        external_url=external_url,
        caption_default=(request.POST.get('caption_default') or '').strip()[:300],
        mime_type=mime[:100],
        file_size=(file_obj.size if file_obj else 0),
        uploaded_by=request.user,
    )
    try:
        asset.full_clean()
        asset.save()
        messages.success(request, f'Media asset "{asset.title}" added to library.')
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages))
    return redirect(_hub_url('templates'))


@login_required
@require_POST
def media_delete_submit(request, pk):
    if not _is_manager(request.user):
        raise PermissionDenied('Forbidden')
    asset = get_object_or_404(MediaAsset, pk=pk)
    asset.is_active = False
    asset.save(update_fields=['is_active'])
    messages.success(request, f'Media asset "{asset.title}" removed from library.')
    return redirect(_hub_url('templates'))


@login_required
@require_POST
def provider_settings_save(request):
    if not _is_manager(request.user):
        raise PermissionDenied('Only management can edit messaging provider settings.')

    channel = (request.POST.get('channel') or '').strip().upper()
    if channel not in {ChannelConfig.Channel.WHATSAPP, ChannelConfig.Channel.EMAIL}:
        messages.error(request, 'Invalid channel selected.')
        return redirect(_hub_url('settings'))

    cfg = get_or_init_channel_config(channel)
    provider = (request.POST.get('provider') or cfg.provider).strip().lower()
    if provider in dict(ChannelConfig.Provider.choices):
        cfg.provider = provider
    cfg.is_enabled = request.POST.get('is_enabled') == 'on'
    cfg.from_name = (request.POST.get('from_name') or cfg.from_name).strip()[:120]
    cfg.public_base_url = (request.POST.get('public_base_url') or '').strip()[:200]

    try:
        cfg.rate_limit_per_minute = max(1, min(600, int(request.POST.get('rate_limit_per_minute') or cfg.rate_limit_per_minute)))
        cfg.daily_limit = max(1, min(100000, int(request.POST.get('daily_limit') or cfg.daily_limit)))
        cfg.quiet_hours_start = max(0, min(23, int(request.POST.get('quiet_hours_start') or cfg.quiet_hours_start)))
        cfg.quiet_hours_end = max(0, min(23, int(request.POST.get('quiet_hours_end') or cfg.quiet_hours_end)))
    except ValueError:
        pass
    cfg.quiet_hours_enabled = request.POST.get('quiet_hours_enabled') == 'on'

    creds = dict(cfg.credentials or {})
    if channel == ChannelConfig.Channel.WHATSAPP:
        cfg.whatsapp_display_phone = (request.POST.get('whatsapp_display_phone') or '').strip()[:30]
        cfg.whatsapp_phone_number_id = (request.POST.get('whatsapp_phone_number_id') or '').strip()[:80]
        cfg.whatsapp_business_account_id = (request.POST.get('whatsapp_business_account_id') or '').strip()[:80]
        cfg.webhook_verify_token = (request.POST.get('webhook_verify_token') or cfg.webhook_verify_token).strip()[:128]
        for field_key in (
            'access_token', 'app_secret', 'api_version',
            'aisensy_api_key', 'aisensy_api_url', 'aisensy_default_campaign',
            'bsp_webhook_url', 'bsp_api_key',
        ):
            val = (request.POST.get(field_key) or '').strip()
            if val:
                creds[field_key] = val
    else:
        cfg.from_email = (request.POST.get('from_email') or '').strip()[:254]
        cfg.reply_to_email = (request.POST.get('reply_to_email') or '').strip()[:254]
        for field_key in ('smtp_host', 'smtp_port', 'smtp_user', 'smtp_password', 'resend_api_key', 'brevo_api_key'):
            val = (request.POST.get(field_key) or '').strip()
            if val:
                creds[field_key] = val
        creds['smtp_use_tls'] = 'True' if request.POST.get('smtp_use_tls') == 'on' else 'False'
        creds['smtp_use_ssl'] = 'True' if request.POST.get('smtp_use_ssl') == 'on' else 'False'

    cfg.credentials = creds
    cfg.updated_by = request.user
    cfg.save()
    messages.success(request, f'{cfg.get_channel_display()} provider settings saved ({cfg.get_provider_display()}).')
    return redirect(_hub_url('settings'))
