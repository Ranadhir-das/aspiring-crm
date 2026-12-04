import logging
import mimetypes
import os
import re
import uuid
import requests
from django.utils import timezone

from apps.leads.whatsapp_service import build_whatsapp_urls, normalize_phone_for_whatsapp
from .base import BaseChannelProvider, ProviderSendResult

logger = logging.getLogger(__name__)

AISENSY_DEFAULT_API_URL = 'https://backend.aisensy.com/campaign/t1/api/v2'


def sanitize_meta_param(value) -> str:
    """Meta Cloud API rejects empty strings, newlines, tabs, and >4 consecutive spaces in template params."""
    text = str(value if value is not None else '')
    text = re.sub(r'[\r\n\t]+', ' ', text)
    text = re.sub(r' {2,}', ' ', text).strip()
    return text[:1024] if text else '-'


def _compose_whatsapp_full_text(message_log) -> str:
    parts = [(message_log.body_text or '').strip()]
    if message_log.video_url and message_log.video_url not in (message_log.body_text or ''):
        parts.append(f'Watch Video: {message_log.video_url}')
    if (
        message_log.media_url
        and message_log.media_type not in {'NONE', 'VIDEO_LINK'}
        and message_log.media_url not in (message_log.body_text or '')
    ):
        parts.append(f'Media: {message_log.media_url}')
    if message_log.cta_url and message_log.cta_url not in (message_log.body_text or ''):
        parts.append(f'{message_log.cta_label or "Open Link"}: {message_log.cta_url}')
    return '\n\n'.join(p for p in parts if p)


class SandboxWhatsAppProvider(BaseChannelProvider):
    """Realistic local simulator for testing 1:1 Live Chat, bulk campaigns, images, videos & auto-messages."""
    name = 'sandbox'

    def send(self, message_log) -> ProviderSendResult:
        try:
            phone = normalize_phone_for_whatsapp(message_log.recipient_phone)
            handoff_urls = build_whatsapp_urls(phone, _compose_whatsapp_full_text(message_log))
        except Exception as exc:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='INVALID_PHONE',
                error_message=str(exc),
                retryable=False,
            )

        fake_wamid = f'wamid.sandbox.{uuid.uuid4().hex[:18]}'
        return ProviderSendResult(
            ok=True,
            provider_name=self.name,
            status='DELIVERED',
            provider_message_id=fake_wamid,
            raw_response={
                'simulated': True,
                'to': phone,
                'media_type': message_log.media_type,
                'media_url': message_log.media_url,
                'video_url': message_log.video_url,
                'meta_template': message_log.wa_meta_template_name or None,
                'template_params': message_log.wa_meta_params or [],
                'handoff_urls': handoff_urls,
                'timestamp': timezone.now().isoformat(),
            },
        )

    def verify_connection(self) -> dict:
        return {
            'ok': True,
            'provider': self.name,
            'verified_name': self.config.from_name or 'Vaani Sandbox Simulator',
            'display_phone_number': self.config.whatsapp_display_phone or '+91 00000 00000 (Sandbox)',
            'quality_rating': 'SANDBOX',
            'messaging_limit_tier': 'UNLIMITED_TEST',
            'message': 'Sandbox Simulator active. Messages simulate instant delivery and support Live Chat Inbound Simulator + wa.me handoff preview.',
        }


class ManualHandoffWhatsAppProvider(BaseChannelProvider):
    """Zero-API fallback generating official wa.me deep link including media/video URLs."""
    name = 'manual_handoff'

    def send(self, message_log) -> ProviderSendResult:
        try:
            urls = build_whatsapp_urls(message_log.recipient_phone, _compose_whatsapp_full_text(message_log))
        except Exception as exc:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='INVALID_PHONE',
                error_message=str(exc),
                retryable=False,
            )

        return ProviderSendResult(
            ok=True,
            provider_name=self.name,
            status='SENT',
            provider_message_id=f'handoff.{uuid.uuid4().hex[:12]}',
            raw_response={'handoff_urls': urls},
        )

    def verify_connection(self) -> dict:
        return {
            'ok': True,
            'provider': self.name,
            'verified_name': self.config.from_name or 'Manual wa.me Handoff',
            'display_phone_number': self.config.whatsapp_display_phone or 'Agent WhatsApp Device',
            'quality_rating': 'MANUAL',
            'messaging_limit_tier': 'DIRECT_HANDOFF',
            'message': 'Manual Handoff ready. Generates instant wa.me links so agents can send from their own WhatsApp Desktop/App.',
        }


class MetaCloudWhatsAppProvider(BaseChannelProvider):
    """Official Meta WhatsApp Business Cloud API (v21.0) supporting templates, sync, submit, images, videos, docs & buttons."""
    name = 'meta_cloud'

    def _api_version(self) -> str:
        return self.config.get_credential('api_version', 'WHATSAPP_API_VERSION', 'v21.0')

    def _phone_number_id(self) -> str:
        return (
            self.config.whatsapp_phone_number_id
            or self.config.get_credential('phone_number_id', 'WHATSAPP_PHONE_NUMBER_ID')
        )

    def _waba_id(self) -> str:
        return (
            self.config.whatsapp_business_account_id
            or self.config.get_credential('waba_id', 'WHATSAPP_BUSINESS_ACCOUNT_ID')
        )

    def _access_token(self) -> str:
        return self.config.get_credential('access_token', 'WHATSAPP_ACCESS_TOKEN')

    def _upload_local_media(self, media_asset, phone_number_id: str, token: str) -> str:
        """Uploads a local Django MediaAsset file to Meta's Media API so private/local files still send!"""
        if not media_asset or not media_asset.file:
            return ''
        # Reuse cached Meta media ID if uploaded within last 25 days (Meta retains media for 30 days)
        if media_asset.meta_media_id and media_asset.meta_media_uploaded_at:
            age_days = (timezone.now() - media_asset.meta_media_uploaded_at).total_seconds() / 86400
            if age_days < 25:
                return media_asset.meta_media_id

        url = f'https://graph.facebook.com/{self._api_version()}/{phone_number_id}/media'
        mime = media_asset.mime_type or mimetypes.guess_type(media_asset.file.name)[0] or 'application/octet-stream'
        with media_asset.file.open('rb') as fh:
            resp = requests.post(
                url,
                headers={'Authorization': f'Bearer {token}'},
                data={'messaging_product': 'whatsapp', 'type': mime},
                files={'file': (os.path.basename(media_asset.file.name), fh, mime)},
                timeout=30,
            )
        if resp.status_code >= 400:
            raise RuntimeError(f'Meta media upload failed ({resp.status_code}): {resp.text[:300]}')
        media_id = (resp.json() or {}).get('id', '')
        if media_id:
            media_asset.meta_media_id = media_id
            media_asset.meta_media_uploaded_at = timezone.now()
            media_asset.save(update_fields=['meta_media_id', 'meta_media_uploaded_at'])
        return media_id

    def _build_payload(self, message_log, to_phone: str, phone_number_id: str, token: str) -> dict:
        base = {'messaging_product': 'whatsapp', 'recipient_type': 'individual', 'to': to_phone}

        # Compose full text including optional video/CTA links
        caption_parts = [(message_log.body_text or '').strip()]
        if message_log.video_url and message_log.video_url not in (message_log.body_text or ''):
            caption_parts.append(f'Watch Video: {message_log.video_url}')
        if message_log.cta_url and message_log.cta_url not in (message_log.body_text or ''):
            caption_parts.append(f'{message_log.cta_label or "Open Link"}: {message_log.cta_url}')
        full_text = '\n\n'.join(p for p in caption_parts if p)

        # 1. Official Meta Pre-Approved Template Message (required for bulk & cold outreach outside 24h window)
        if message_log.wa_meta_template_name:
            components = []
            tpl = message_log.template if getattr(message_log, 'template_id', None) else None
            header_media_obj = None
            if message_log.media_type in {'IMAGE', 'VIDEO', 'DOCUMENT'}:
                media_id = ''
                if message_log.media_asset_id and message_log.media_asset and message_log.media_asset.file:
                    media_id = self._upload_local_media(message_log.media_asset, phone_number_id, token)
                if media_id:
                    header_media_obj = {'id': media_id}
                elif message_log.media_url and message_log.media_url.startswith('https://'):
                    header_media_obj = {'link': message_log.media_url}

                if header_media_obj:
                    m_key = message_log.media_type.lower()
                    if m_key == 'document' and message_log.media_asset_id and message_log.media_asset:
                        fname = (
                            os.path.basename(message_log.media_asset.file.name)
                            if message_log.media_asset.file
                            else (message_log.media_asset.title or 'document.pdf')
                        )
                        header_media_obj['filename'] = fname
                    components.append({
                        'type': 'header',
                        'parameters': [{'type': m_key, m_key: header_media_obj}],
                    })
            elif tpl and tpl.wa_meta_header_type == 'TEXT' and tpl.header_text and '{{' in tpl.header_text:
                header_val = (message_log.metadata or {}).get('rendered_header_text') or tpl.header_text
                components.append({
                    'type': 'header',
                    'parameters': [{'type': 'text', 'text': sanitize_meta_param(header_val)[:60]}],
                })

            if message_log.wa_meta_params:
                components.append({
                    'type': 'body',
                    'parameters': [{'type': 'text', 'text': sanitize_meta_param(p)} for p in message_log.wa_meta_params],
                })

            # Support dynamic URL button parameter if template defines a dynamic URL button containing {{1}}
            if tpl and isinstance(tpl.buttons, list):
                for idx, btn in enumerate(tpl.buttons):
                    if isinstance(btn, dict) and str(btn.get('type', '')).upper() == 'URL':
                        btn_url = str(btn.get('url') or '')
                        if '{{1}}' in btn_url and message_log.cta_url:
                            components.append({
                                'type': 'button',
                                'sub_type': 'url',
                                'index': str(idx),
                                'parameters': [{'type': 'text', 'text': sanitize_meta_param(message_log.cta_url)}],
                            })

            template_obj = {
                'name': message_log.wa_meta_template_name,
                'language': {'code': message_log.wa_meta_language or 'en'},
            }
            if components:
                template_obj['components'] = components
            return {**base, 'type': 'template', 'template': template_obj}

        # 2. Native Image / Video / Document message (inside 24h window or test numbers)
        if message_log.media_type in {'IMAGE', 'VIDEO', 'DOCUMENT'}:
            media_id = ''
            if message_log.media_asset_id and message_log.media_asset and message_log.media_asset.file:
                media_id = self._upload_local_media(message_log.media_asset, phone_number_id, token)
            media_payload = {}
            if media_id:
                media_payload['id'] = media_id
            elif message_log.media_url and message_log.media_url.startswith(('http://', 'https://')):
                media_payload['link'] = message_log.media_url
            if media_payload:
                if full_text:
                    media_payload['caption'] = full_text[:1024]
                m_type = message_log.media_type.lower()
                if m_type == 'document':
                    filename = (
                        os.path.basename(message_log.media_asset.file.name)
                        if (message_log.media_asset_id and message_log.media_asset and message_log.media_asset.file)
                        else 'document.pdf'
                    )
                    media_payload['filename'] = filename
                return {**base, 'type': m_type, m_type: media_payload}

        # 3. Text message (auto-enables rich link preview when video_url or URL is present!)
        has_url = bool(message_log.video_url or message_log.cta_url or 'http://' in full_text or 'https://' in full_text)
        return {
            **base,
            'type': 'text',
            'text': {
                'preview_url': has_url,
                'body': full_text[:4096],
            },
        }

    def verify_connection(self) -> dict:
        phone_number_id = self._phone_number_id()
        token = self._access_token()
        if not phone_number_id or not token:
            return {
                'ok': False,
                'provider': self.name,
                'message': 'Missing Phone Number ID or Permanent System User Access Token.',
            }
        endpoint = f'https://graph.facebook.com/{self._api_version()}/{phone_number_id}'
        try:
            resp = requests.get(
                endpoint,
                headers={'Authorization': f'Bearer {token}'},
                params={'fields': 'verified_name,display_phone_number,quality_rating,messaging_limit_tier,name_status'},
                timeout=15,
            )
            data = resp.json() if 'application/json' in resp.headers.get('content-type', '').lower() else {'raw': resp.text[:300]}
            if resp.status_code >= 400:
                err = data.get('error', {}) if isinstance(data, dict) else {}
                return {
                    'ok': False,
                    'provider': self.name,
                    'error_code': str(err.get('code') or resp.status_code),
                    'message': str(err.get('message') or resp.text[:260]),
                }
            return {
                'ok': True,
                'provider': self.name,
                'verified_name': data.get('verified_name') or '',
                'display_phone_number': data.get('display_phone_number') or '',
                'quality_rating': data.get('quality_rating') or 'UNKNOWN',
                'messaging_limit_tier': data.get('messaging_limit_tier') or 'STANDARD',
                'name_status': data.get('name_status') or '',
                'message': f"Connected to {data.get('verified_name') or 'Meta WABA'} ({data.get('display_phone_number') or phone_number_id}) · Quality: {data.get('quality_rating') or 'OK'}",
            }
        except Exception as exc:
            return {'ok': False, 'provider': self.name, 'message': f'Connection error: {exc}'}

    def fetch_templates(self) -> tuple[bool, list[dict], str]:
        """Fetches official WhatsApp message templates and approval statuses from Meta WABA."""
        waba_id = self._waba_id()
        token = self._access_token()
        if not waba_id or not token:
            return False, [], 'WhatsApp Business Account ID (WABA ID) and Access Token are required to sync templates from Meta.'
        endpoint = f'https://graph.facebook.com/{self._api_version()}/{waba_id}/message_templates'
        try:
            resp = requests.get(
                endpoint,
                headers={'Authorization': f'Bearer {token}'},
                params={'limit': 200, 'fields': 'id,name,language,status,category,components,rejected_reason'},
                timeout=20,
            )
            data = resp.json() if resp.content else {}
            if resp.status_code >= 400:
                err = data.get('error', {}) if isinstance(data, dict) else {}
                return False, [], str(err.get('message') or f'Meta API returned {resp.status_code}')
            return True, list(data.get('data') or []), ''
        except Exception as exc:
            return False, [], f'Meta template sync failed: {exc}'

    def submit_template(self, template) -> tuple[bool, dict, str]:
        """Submits a Vaani MessageTemplate directly to Meta WhatsApp Business Manager for approval."""
        waba_id = self._waba_id()
        token = self._access_token()
        if not waba_id or not token:
            return False, {}, 'WhatsApp Business Account ID (WABA ID) and Access Token are required to submit templates to Meta.'

        raw_name = (template.wa_meta_template_name or template.slug or template.name or 'vaani_template').lower()
        meta_name = re.sub(r'[^a-z0-9_]+', '_', raw_name).strip('_')[:120] or 'vaani_template'

        # Convert named {{student_name}} placeholders to positional {{1}}, {{2}} for Meta approval
        ordered_vars = list(template.wa_meta_body_vars or [])
        sample_defaults = {
            'student_name': 'Aarav Kumar',
            'name': 'Aarav Kumar',
            'course': 'MBBS Abroad',
            'service': 'MBBS Abroad',
            'caller_name': 'Riya Sharma',
            'city': 'Kolkata',
            'phone': '9876543210',
            'email': 'aarav@example.com',
            'intake': 'September 2026',
            'ai_score': '88',
            'status': 'Interested',
            'company_name': self.config.from_name or 'Vaani Admissions',
        }

        def _replace_var(match):
            var_key = (match.group(1) or '').strip()
            if var_key.isdigit():
                return f'{{{{{var_key}}}}}'
            if var_key not in ordered_vars:
                ordered_vars.append(var_key)
            idx = ordered_vars.index(var_key) + 1
            return f'{{{{{idx}}}}}'

        meta_body = re.sub(r'\{\{\s*([a-zA-Z0-9_]+)\s*\}\}', _replace_var, template.body_text or '').strip()
        components = []

        # Header component
        if template.wa_meta_header_type == 'TEXT' and template.header_text:
            components.append({
                'type': 'HEADER',
                'format': 'TEXT',
                'text': template.header_text[:60],
            })
        elif template.wa_meta_header_type in {'IMAGE', 'VIDEO', 'DOCUMENT'}:
            components.append({
                'type': 'HEADER',
                'format': template.wa_meta_header_type,
            })

        # Body component
        body_comp = {'type': 'BODY', 'text': meta_body[:1024]}
        if ordered_vars:
            examples = [sample_defaults.get(v.split('|')[0].strip(), 'Sample Value') for v in ordered_vars]
            body_comp['example'] = {'body_text': [examples]}
        components.append(body_comp)

        # Footer component
        if template.footer_text:
            components.append({'type': 'FOOTER', 'text': template.footer_text[:60]})

        # Buttons component
        meta_buttons = []
        for btn in (template.buttons or [])[:3]:
            if not isinstance(btn, dict):
                continue
            b_type = str(btn.get('type') or 'QUICK_REPLY').upper()
            b_text = str(btn.get('text') or '').strip()[:25]
            if not b_text:
                continue
            if b_type == 'URL' and btn.get('url'):
                meta_buttons.append({'type': 'URL', 'text': b_text, 'url': str(btn['url']).strip()})
            elif b_type == 'PHONE_NUMBER' and btn.get('phone'):
                meta_buttons.append({'type': 'PHONE_NUMBER', 'text': b_text, 'phone_number': str(btn['phone']).strip()})
            else:
                meta_buttons.append({'type': 'QUICK_REPLY', 'text': b_text})
        if meta_buttons:
            components.append({'type': 'BUTTONS', 'buttons': meta_buttons})

        cat_map = {
            'MARKETING': 'MARKETING',
            'UTILITY': 'UTILITY',
            'AUTHENTICATION': 'AUTHENTICATION',
            'FOLLOWUP': 'MARKETING',
            'ONBOARDING': 'UTILITY',
            'COUNSELLING': 'UTILITY',
        }
        meta_category = (template.wa_meta_category or cat_map.get(template.category, 'UTILITY')).upper()
        if meta_category not in {'MARKETING', 'UTILITY', 'AUTHENTICATION'}:
            meta_category = 'UTILITY'

        payload = {
            'name': meta_name,
            'language': template.wa_meta_language or 'en',
            'category': meta_category,
            'components': components,
        }
        endpoint = f'https://graph.facebook.com/{self._api_version()}/{waba_id}/message_templates'
        try:
            resp = requests.post(
                endpoint,
                headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'},
                json=payload,
                timeout=25,
            )
            data = resp.json() if resp.content else {}
            if resp.status_code >= 400:
                err = data.get('error', {}) if isinstance(data, dict) else {}
                detail = err.get('error_user_msg') or err.get('message') or resp.text[:300]
                return False, data, str(detail)
            return True, {
                'id': str(data.get('id') or ''),
                'status': str(data.get('status') or 'PENDING').upper(),
                'category': str(data.get('category') or meta_category).upper(),
                'meta_name': meta_name,
                'ordered_vars': ordered_vars,
            }, ''
        except Exception as exc:
            return False, {}, f'Meta template submission failed: {exc}'

    def send(self, message_log) -> ProviderSendResult:
        phone_number_id = self._phone_number_id()
        token = self._access_token()
        if not phone_number_id or not token:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='MISSING_CREDENTIALS',
                error_message='Meta WhatsApp Cloud API requires Phone Number ID and Permanent System User Access Token.',
                retryable=False,
            )

        try:
            to_phone = normalize_phone_for_whatsapp(message_log.recipient_phone)
        except Exception as exc:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='INVALID_PHONE',
                error_message=str(exc),
                retryable=False,
            )

        try:
            payload = self._build_payload(message_log, to_phone, phone_number_id, token)
            endpoint = f'https://graph.facebook.com/{self._api_version()}/{phone_number_id}/messages'
            resp = requests.post(
                endpoint,
                headers={
                    'Authorization': f'Bearer {token}',
                    'Content-Type': 'application/json',
                },
                json=payload,
                timeout=25,
            )
            data = {}
            try:
                data = resp.json()
            except Exception:
                data = {'raw': resp.text[:500]}

            if resp.status_code >= 400:
                err = data.get('error', {}) if isinstance(data, dict) else {}
                retryable = resp.status_code in {429, 500, 502, 503, 504}
                return ProviderSendResult(
                    ok=False,
                    provider_name=self.name,
                    status='FAILED',
                    error_code=str(err.get('code') or resp.status_code),
                    error_message=str(err.get('message') or resp.text[:300]),
                    retryable=retryable,
                    raw_response=data,
                )

            messages = data.get('messages') or []
            wamid = messages[0].get('id', '') if messages and isinstance(messages[0], dict) else ''
            return ProviderSendResult(
                ok=True,
                provider_name=self.name,
                status='SENT',
                provider_message_id=wamid,
                raw_response=data,
            )
        except requests.Timeout:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='TIMEOUT',
                error_message='Meta WhatsApp Cloud API request timed out.',
                retryable=True,
            )
        except Exception as exc:
            logger.exception('MetaCloudWhatsAppProvider send error')
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='PROVIDER_EXCEPTION',
                error_message=str(exc)[:400],
                retryable=True,
            )


class AiSensyWhatsAppProvider(BaseChannelProvider):
    """Official AiSensy Campaign API (v2) native adapter — drop in your AiSensy API Key and go live."""
    name = 'aisensy'

    def _api_key(self) -> str:
        return self.config.get_credential('aisensy_api_key', 'AISENSY_API_KEY')

    def _api_url(self) -> str:
        return self.config.get_credential('aisensy_api_url', 'AISENSY_API_URL', AISENSY_DEFAULT_API_URL)

    def _default_campaign_name(self) -> str:
        return self.config.get_credential('aisensy_default_campaign', 'AISENSY_DEFAULT_CAMPAIGN')

    def verify_connection(self) -> dict:
        key = self._api_key()
        if not key:
            return {
                'ok': False,
                'provider': self.name,
                'message': 'AiSensy API Key is required. Copy it from AiSensy -> Manage -> API Key.',
            }
        default_camp = self._default_campaign_name()
        return {
            'ok': True,
            'provider': self.name,
            'verified_name': self.config.from_name or 'AiSensy Official API',
            'display_phone_number': self.config.whatsapp_display_phone or 'Connected AiSensy Project',
            'quality_rating': 'AISENSY_READY',
            'messaging_limit_tier': default_camp or 'Per-Template Campaign Name',
            'message': f'AiSensy API Key configured ({self.config.masked_secret("aisensy_api_key", "AISENSY_API_KEY")}). Endpoint: {self._api_url()}',
        }

    def send(self, message_log) -> ProviderSendResult:
        api_key = self._api_key()
        if not api_key:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='MISSING_AISENSY_API_KEY',
                error_message='AiSensy API Key is not configured in Connect & Test settings.',
                retryable=False,
            )

        campaign_name = (
            (message_log.wa_meta_template_name or '').strip()
            or self._default_campaign_name()
        )
        if not campaign_name:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='MISSING_CAMPAIGN_NAME',
                error_message='AiSensy requires an API Campaign Name (set on the template "Meta / AiSensy Campaign Name" or Default AiSensy Campaign).',
                retryable=False,
            )

        try:
            to_phone = normalize_phone_for_whatsapp(message_log.recipient_phone)
        except Exception as exc:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='INVALID_PHONE',
                error_message=str(exc),
                retryable=False,
            )

        params = [sanitize_meta_param(p) for p in (message_log.wa_meta_params or [])]
        payload = {
            'apiKey': api_key,
            'campaignName': campaign_name,
            'destination': to_phone,
            'userName': (message_log.recipient_name or 'Student')[:120],
            'source': 'Vaani CRM',
            'templateParams': params,
        }
        if message_log.media_type in {'IMAGE', 'VIDEO', 'DOCUMENT'} and message_log.media_url:
            fname = 'attachment'
            if message_log.media_asset_id and message_log.media_asset:
                fname = (
                    os.path.basename(message_log.media_asset.file.name)
                    if message_log.media_asset.file
                    else (message_log.media_asset.title or 'attachment')
                )
            payload['media'] = {
                'url': message_log.media_url,
                'filename': fname,
            }
        if message_log.cta_url and getattr(message_log, 'template_id', None) and message_log.template:
            url_btns = [
                b for b in (message_log.template.buttons or [])
                if isinstance(b, dict) and str(b.get('type', '')).upper() == 'URL' and '{{1}}' in str(b.get('url', ''))
            ]
            if url_btns:
                payload['buttons'] = [{
                    'type': 'button',
                    'sub_type': 'url',
                    'index': 0,
                    'parameters': [{'type': 'text', 'text': sanitize_meta_param(message_log.cta_url)}],
                }]

        try:
            resp = requests.post(
                self._api_url(),
                headers={'Content-Type': 'application/json'},
                json=payload,
                timeout=25,
            )
            try:
                data = resp.json()
            except Exception:
                data = {'raw': resp.text[:400]}

            if resp.status_code >= 400 or (isinstance(data, dict) and data.get('success') is False):
                err_msg = (
                    (data.get('errorMessage') or data.get('message') or data.get('error'))
                    if isinstance(data, dict)
                    else resp.text[:300]
                )
                return ProviderSendResult(
                    ok=False,
                    provider_name=self.name,
                    status='FAILED',
                    error_code=str(resp.status_code),
                    error_message=str(err_msg or resp.text[:300]),
                    retryable=resp.status_code in {429, 500, 502, 503, 504},
                    raw_response=data if isinstance(data, dict) else {'raw': data},
                )

            ext_id = ''
            if isinstance(data, dict):
                ext_id = str(data.get('submitted_message_id') or data.get('id') or data.get('message_id') or '')
            return ProviderSendResult(
                ok=True,
                provider_name=self.name,
                status='SENT',
                provider_message_id=ext_id or f'aisensy.{uuid.uuid4().hex[:14]}',
                raw_response=data if isinstance(data, dict) else {'raw': data},
            )
        except requests.Timeout:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='TIMEOUT',
                error_message='AiSensy API request timed out.',
                retryable=True,
            )
        except Exception as exc:
            logger.exception('AiSensyWhatsAppProvider send error')
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='AISENSY_EXCEPTION',
                error_message=str(exc)[:400],
                retryable=True,
            )


class WebhookBridgeWhatsAppProvider(BaseChannelProvider):
    """Universal BSP bridge for Interakt, Gupshup, WATI, Twilio, or n8n automation webhooks."""
    name = 'webhook_bsp'

    def verify_connection(self) -> dict:
        webhook_url = self.config.get_credential('bsp_webhook_url', 'WHATSAPP_BSP_WEBHOOK_URL')
        if not webhook_url:
            return {'ok': False, 'provider': self.name, 'message': 'BSP Webhook URL is not configured.'}
        return {
            'ok': True,
            'provider': self.name,
            'verified_name': self.config.from_name or 'Custom BSP Webhook',
            'display_phone_number': webhook_url[:48],
            'quality_rating': 'WEBHOOK_CONFIGURED',
            'messaging_limit_tier': 'CUSTOM_BSP',
            'message': f'Custom BSP Webhook endpoint configured: {webhook_url}',
        }

    def send(self, message_log) -> ProviderSendResult:
        webhook_url = self.config.get_credential('bsp_webhook_url', 'WHATSAPP_BSP_WEBHOOK_URL')
        api_key = self.config.get_credential('bsp_api_key', 'WHATSAPP_BSP_API_KEY')
        if not webhook_url:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='MISSING_WEBHOOK_URL',
                error_message='BSP Webhook URL is not configured.',
                retryable=False,
            )
        try:
            to_phone = normalize_phone_for_whatsapp(message_log.recipient_phone)
        except Exception as exc:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='INVALID_PHONE',
                error_message=str(exc),
                retryable=False,
            )

        headers = {'Content-Type': 'application/json'}
        if api_key:
            headers['Authorization'] = f'Bearer {api_key}'
            headers['X-API-Key'] = api_key

        payload = {
            'tracking_token': str(message_log.tracking_token),
            'to': to_phone,
            'recipient_name': message_log.recipient_name,
            'message': message_log.body_text,
            'media_type': message_log.media_type,
            'media_url': message_log.media_url,
            'video_url': message_log.video_url,
            'cta_label': message_log.cta_label,
            'cta_url': message_log.cta_url,
            'template_name': message_log.wa_meta_template_name,
            'template_language': message_log.wa_meta_language,
            'template_params': message_log.wa_meta_params,
        }
        try:
            resp = requests.post(webhook_url, headers=headers, json=payload, timeout=20)
            try:
                data = resp.json()
            except Exception:
                data = {'raw': resp.text[:400]}
            if resp.status_code >= 400:
                return ProviderSendResult(
                    ok=False,
                    provider_name=self.name,
                    status='FAILED',
                    error_code=str(resp.status_code),
                    error_message=str(resp.text[:300]),
                    retryable=resp.status_code in {429, 500, 502, 503, 504},
                    raw_response=data if isinstance(data, dict) else {'raw': data},
                )
            ext_id = ''
            if isinstance(data, dict):
                ext_id = str(data.get('id') or data.get('message_id') or data.get('wamid') or '')
            return ProviderSendResult(
                ok=True,
                provider_name=self.name,
                status='SENT',
                provider_message_id=ext_id or f'bsp.{uuid.uuid4().hex[:14]}',
                raw_response=data if isinstance(data, dict) else {'raw': data},
            )
        except Exception as exc:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='BSP_EXCEPTION',
                error_message=str(exc)[:400],
                retryable=True,
            )


def get_whatsapp_provider(config) -> BaseChannelProvider:
    slug = (config.provider or 'sandbox').strip().lower()
    if slug == 'meta_cloud':
        return MetaCloudWhatsAppProvider(config)
    if slug == 'aisensy':
        return AiSensyWhatsAppProvider(config)
    if slug == 'webhook_bsp':
        return WebhookBridgeWhatsAppProvider(config)
    if slug == 'manual_handoff':
        return ManualHandoffWhatsAppProvider(config)
    return SandboxWhatsAppProvider(config)
