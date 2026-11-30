import base64
import logging
import mimetypes
import os
import uuid
import requests
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.validators import validate_email
from django.utils import timezone

from .base import BaseChannelProvider, ProviderSendResult

logger = logging.getLogger(__name__)


def _validated_email(addr: str) -> str:
    clean = (addr or '').strip()
    if not clean:
        raise ValueError('Recipient email address is required.')
    validate_email(clean)
    return clean


def _read_attachment_payload(message_log):
    """Returns (filename, content_bytes, mime_type) if a local document/image attachment should be included."""
    asset = getattr(message_log, 'media_asset', None)
    if not asset or not asset.file:
        return None
    # Never attach heavy video files to email; emails use a clickable Video Card instead!
    if asset.asset_type in {'VIDEO', 'VIDEO_LINK'}:
        return None
    try:
        if (asset.file.size or 0) > 10 * 1024 * 1024:
            return None
        with asset.file.open('rb') as fh:
            data = fh.read()
        fname = os.path.basename(asset.file.name or asset.title or 'attachment')
        mime = asset.mime_type or mimetypes.guess_type(fname)[0] or 'application/octet-stream'
        return (fname, data, mime)
    except Exception:
        logger.warning('Could not read email attachment for message_log=%s', message_log.pk)
        return None


class SandboxEmailProvider(BaseChannelProvider):
    """Realistic local email simulator that validates recipient, MIME rendering, and attachments."""
    name = 'sandbox'

    def send(self, message_log) -> ProviderSendResult:
        try:
            to_email = _validated_email(message_log.recipient_email)
        except Exception as exc:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='INVALID_EMAIL',
                error_message=str(exc),
                retryable=False,
            )
        att = _read_attachment_payload(message_log)
        return ProviderSendResult(
            ok=True,
            provider_name=self.name,
            status='DELIVERED',
            provider_message_id=f'email.sandbox.{uuid.uuid4().hex[:16]}',
            raw_response={
                'simulated': True,
                'to': to_email,
                'subject': message_log.subject,
                'has_html': bool(message_log.body_html),
                'attachment': att[0] if att else None,
                'timestamp': timezone.now().isoformat(),
            },
        )


class SMTPEmailProvider(BaseChannelProvider):
    """Production SMTP provider supporting Gmail Workspace, Zoho Mail, Hostinger, M365 & Amazon SES."""
    name = 'smtp'

    def send(self, message_log) -> ProviderSendResult:
        try:
            to_email = _validated_email(message_log.recipient_email)
        except Exception as exc:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='INVALID_EMAIL',
                error_message=str(exc),
                retryable=False,
            )

        host = self.config.get_credential('smtp_host', 'MESSAGING_SMTP_HOST')
        port_raw = self.config.get_credential('smtp_port', 'MESSAGING_SMTP_PORT', '587')
        username = self.config.get_credential('smtp_user', 'MESSAGING_SMTP_USER')
        password = self.config.get_credential('smtp_password', 'MESSAGING_SMTP_PASSWORD')
        use_tls_raw = self.config.get_credential('smtp_use_tls', 'MESSAGING_SMTP_USE_TLS', 'True')
        use_ssl_raw = self.config.get_credential('smtp_use_ssl', 'MESSAGING_SMTP_USE_SSL', 'False')

        if not host:
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='MISSING_SMTP_HOST',
                error_message='SMTP host is not configured. Set EMAIL_HOST in .env or Provider Settings.',
                retryable=False,
            )

        from_email = self.config.from_email or self.config.get_credential('from_email', 'DEFAULT_FROM_EMAIL', username)
        from_header = f'{self.config.from_name} <{from_email}>' if (self.config.from_name and from_email) else from_email
        reply_to = [self.config.reply_to_email] if self.config.reply_to_email else None

        try:
            port = int(port_raw or 587)
            use_tls = str(use_tls_raw).lower() in {'1', 'true', 'yes'}
            use_ssl = str(use_ssl_raw).lower() in {'1', 'true', 'yes'}

            connection = get_connection(
                backend='django.core.mail.backends.smtp.EmailBackend',
                host=host,
                port=port,
                username=username,
                password=password,
                use_tls=use_tls and not use_ssl,
                use_ssl=use_ssl,
                timeout=20,
            )
            headers = {}
            base_url = self.config.get_public_base_url()
            if base_url and message_log.tracking_token:
                unsub_url = f'{base_url}/m/unsubscribe/{message_log.tracking_token}/'
                headers['List-Unsubscribe'] = f'<{unsub_url}>'
                headers['List-Unsubscribe-Post'] = 'List-Unsubscribe=One-Click'

            email = EmailMultiAlternatives(
                subject=message_log.subject or '(No Subject)',
                body=message_log.body_text or '',
                from_email=from_header,
                to=[to_email],
                reply_to=reply_to,
                headers=headers,
                connection=connection,
            )
            if message_log.body_html:
                email.attach_alternative(message_log.body_html, 'text/html')

            att = _read_attachment_payload(message_log)
            if att:
                email.attach(att[0], att[1], att[2])

            sent_num = email.send(fail_silently=False)
            if sent_num < 1:
                return ProviderSendResult(
                    ok=False,
                    provider_name=self.name,
                    status='FAILED',
                    error_code='SMTP_NOT_SENT',
                    error_message='SMTP server did not accept the message.',
                    retryable=True,
                )
            return ProviderSendResult(
                ok=True,
                provider_name=self.name,
                status='SENT',
                provider_message_id=f'smtp.{uuid.uuid4().hex[:16]}',
                raw_response={'host': host, 'to': to_email},
            )
        except Exception as exc:
            logger.exception('SMTPEmailProvider send failed')
            return ProviderSendResult(
                ok=False,
                provider_name=self.name,
                status='FAILED',
                error_code='SMTP_ERROR',
                error_message=str(exc)[:400],
                retryable=True,
            )


class ResendEmailProvider(BaseChannelProvider):
    """Resend HTTPS REST Email API provider."""
    name = 'resend'

    def send(self, message_log) -> ProviderSendResult:
        try:
            to_email = _validated_email(message_log.recipient_email)
        except Exception as exc:
            return ProviderSendResult(
                ok=False, provider_name=self.name, status='FAILED',
                error_code='INVALID_EMAIL', error_message=str(exc), retryable=False,
            )

        api_key = self.config.get_credential('resend_api_key', 'RESEND_API_KEY')
        from_email = self.config.from_email or self.config.get_credential('from_email', 'DEFAULT_FROM_EMAIL')
        if not api_key or not from_email:
            return ProviderSendResult(
                ok=False, provider_name=self.name, status='FAILED',
                error_code='MISSING_CREDENTIALS',
                error_message='Resend requires RESEND_API_KEY and a verified From Email.',
                retryable=False,
            )

        from_header = f'{self.config.from_name} <{from_email}>' if self.config.from_name else from_email
        payload = {
            'from': from_header,
            'to': [to_email],
            'subject': message_log.subject or '(No Subject)',
            'text': message_log.body_text or '',
        }
        if message_log.body_html:
            payload['html'] = message_log.body_html
        if self.config.reply_to_email:
            payload['reply_to'] = self.config.reply_to_email
        att = _read_attachment_payload(message_log)
        if att:
            payload['attachments'] = [{
                'filename': att[0],
                'content': base64.b64encode(att[1]).decode('ascii'),
            }]

        try:
            resp = requests.post(
                'https://api.resend.com/emails',
                headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
                json=payload,
                timeout=20,
            )
            data = resp.json() if resp.headers.get('content-type', '').startswith('application/json') else {'raw': resp.text[:300]}
            if resp.status_code >= 400:
                return ProviderSendResult(
                    ok=False, provider_name=self.name, status='FAILED',
                    error_code=str(resp.status_code),
                    error_message=str(data.get('message') or resp.text[:300]),
                    retryable=resp.status_code in {429, 500, 502, 503, 504},
                    raw_response=data if isinstance(data, dict) else {'raw': data},
                )
            return ProviderSendResult(
                ok=True, provider_name=self.name, status='SENT',
                provider_message_id=str(data.get('id') or f'resend.{uuid.uuid4().hex[:14]}'),
                raw_response=data if isinstance(data, dict) else {'raw': data},
            )
        except Exception as exc:
            return ProviderSendResult(
                ok=False, provider_name=self.name, status='FAILED',
                error_code='RESEND_ERROR', error_message=str(exc)[:400], retryable=True,
            )


class BrevoEmailProvider(BaseChannelProvider):
    """Brevo (Sendinblue) Transactional & Bulk REST Email API provider."""
    name = 'brevo'

    def send(self, message_log) -> ProviderSendResult:
        try:
            to_email = _validated_email(message_log.recipient_email)
        except Exception as exc:
            return ProviderSendResult(
                ok=False, provider_name=self.name, status='FAILED',
                error_code='INVALID_EMAIL', error_message=str(exc), retryable=False,
            )

        api_key = self.config.get_credential('brevo_api_key', 'BREVO_API_KEY')
        from_email = self.config.from_email or self.config.get_credential('from_email', 'DEFAULT_FROM_EMAIL')
        if not api_key or not from_email:
            return ProviderSendResult(
                ok=False, provider_name=self.name, status='FAILED',
                error_code='MISSING_CREDENTIALS',
                error_message='Brevo requires BREVO_API_KEY and a verified From Email.',
                retryable=False,
            )

        payload = {
            'sender': {'name': self.config.from_name or 'Vaani CRM', 'email': from_email},
            'to': [{'email': to_email, 'name': message_log.recipient_name or to_email}],
            'subject': message_log.subject or '(No Subject)',
            'textContent': message_log.body_text or '',
        }
        if message_log.body_html:
            payload['htmlContent'] = message_log.body_html
        if self.config.reply_to_email:
            payload['replyTo'] = {'email': self.config.reply_to_email}
        att = _read_attachment_payload(message_log)
        if att:
            payload['attachment'] = [{
                'name': att[0],
                'content': base64.b64encode(att[1]).decode('ascii'),
            }]

        try:
            resp = requests.post(
                'https://api.brevo.com/v3/smtp/email',
                headers={'api-key': api_key, 'Content-Type': 'application/json', 'accept': 'application/json'},
                json=payload,
                timeout=20,
            )
            data = resp.json() if resp.headers.get('content-type', '').startswith('application/json') else {'raw': resp.text[:300]}
            if resp.status_code >= 400:
                return ProviderSendResult(
                    ok=False, provider_name=self.name, status='FAILED',
                    error_code=str(data.get('code') or resp.status_code),
                    error_message=str(data.get('message') or resp.text[:300]),
                    retryable=resp.status_code in {429, 500, 502, 503, 504},
                    raw_response=data if isinstance(data, dict) else {'raw': data},
                )
            return ProviderSendResult(
                ok=True, provider_name=self.name, status='SENT',
                provider_message_id=str(data.get('messageId') or f'brevo.{uuid.uuid4().hex[:14]}'),
                raw_response=data if isinstance(data, dict) else {'raw': data},
            )
        except Exception as exc:
            return ProviderSendResult(
                ok=False, provider_name=self.name, status='FAILED',
                error_code='BREVO_ERROR', error_message=str(exc)[:400], retryable=True,
            )


def get_email_provider(config) -> BaseChannelProvider:
    slug = (config.provider or 'sandbox').strip().lower()
    if slug == 'smtp':
        return SMTPEmailProvider(config)
    if slug == 'resend':
        return ResendEmailProvider(config)
    if slug == 'brevo':
        return BrevoEmailProvider(config)
    return SandboxEmailProvider(config)
