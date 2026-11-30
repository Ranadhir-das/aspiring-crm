import logging
import mimetypes
import os
import uuid
import requests
from django.conf import settings
from django.utils import timezone

from apps.leads.whatsapp_service import build_whatsapp_urls, normalize_phone_for_whatsapp
from .base import BaseChannelProvider, ProviderSendResult

logger = logging.getLogger(__name__)


class SandboxWhatsAppProvider(BaseChannelProvider):
    """Realistic local simulator for testing 1:1, bulk campaigns, images, videos & auto-messages."""
    name = 'sandbox'

    def send(self, message_log) -> ProviderSendResult:
        try:
            phone = normalize_phone_for_whatsapp(message_log.recipient_phone)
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
                'timestamp': timezone.now().isoformat(),
            },
        )


class ManualHandoffWhatsAppProvider(BaseChannelProvider):
    """Zero-API fallback generating official wa.me deep link including media/video URLs."""
    name = 'manual_handoff'

    def send(self, message_log) -> ProviderSendResult:
        try:
            body_parts = [message_log.body_text.strip()] if message_log.body_text else []
            if message_log.video_url and message_log.video_url not in (message_log.body_text or ''):
                body_parts.append(f'Watch Video: {message_log.video_url}')
            if message_log.media_url and message_log.media_type != 'VIDEO_LINK' and message_log.media_url not in (message_log.body_text or ''):
                body_parts.append(f'Media: {message_log.media_url}')
            if message_log.cta_url and message_log.cta_url not in (message_log.body_text or ''):
                body_parts.append(f'{message_log.cta_label or "Link"}: {message_log.cta_url}')
            urls = build_whatsapp_urls(message_log.recipient_phone, '\n\n'.join(body_parts))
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


class MetaCloudWhatsAppProvider(BaseChannelProvider):
    """Official Meta WhatsApp Business Cloud API (v21.0) supporting templates, images, videos, docs & video links."""
    name = 'meta_cloud'

    def _api_version(self) -> str:
        return self.config.get_credential('api_version', 'WHATSAPP_API_VERSION', 'v21.0')

    def _phone_number_id(self) -> str:
        return (
            self.config.whatsapp_phone_number_id
            or self.config.get_credential('phone_number_id', 'WHATSAPP_PHONE_NUMBER_ID')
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
                        header_media_obj['filename'] = os.path.basename(message_log.media_asset.file.name or message_log.media_asset.title)
                    components.append({
                        'type': 'header',
                        'parameters': [{'type': m_key, m_key: header_media_obj}],
                    })

            if message_log.wa_meta_params:
                components.append({
                    'type': 'body',
                    'parameters': [{'type': 'text', 'text': str(p)} for p in message_log.wa_meta_params],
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


class WebhookBridgeWhatsAppProvider(BaseChannelProvider):
    """Universal BSP bridge for AiSensy, Interakt, Gupshup, WATI, Twilio, or n8n automation webhooks."""
    name = 'webhook_bsp'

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
    if slug == 'webhook_bsp':
        return WebhookBridgeWhatsAppProvider(config)
    if slug == 'manual_handoff':
        return ManualHandoffWhatsAppProvider(config)
    return SandboxWhatsAppProvider(config)
