import os
import re
import uuid
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from apps.tenants.crypto import decrypt_secret, encrypt_dict_secrets
from apps.tenants.scoping import TenantScopedModelMixin


ALLOWED_IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
ALLOWED_VIDEO_EXTS = {'.mp4', '.3gp', '.mov', '.webm'}
ALLOWED_DOC_EXTS = {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx'}
MAX_MEDIA_UPLOAD_BYTES = 16 * 1024 * 1024  # 16 MB (Meta WhatsApp Cloud API video cap)


def validate_media_upload(file_obj):
    if not file_obj:
        return
    if getattr(file_obj, 'size', 0) > MAX_MEDIA_UPLOAD_BYTES:
        raise ValidationError('Uploaded file exceeds maximum allowed size of 16 MB.')
    ext = os.path.splitext(file_obj.name or '')[1].lower()
    allowed = ALLOWED_IMAGE_EXTS | ALLOWED_VIDEO_EXTS | ALLOWED_DOC_EXTS
    if ext not in allowed:
        raise ValidationError(
            f'Unsupported file type "{ext}". Allowed: images (JPG/PNG/WEBP), videos (MP4/3GP), documents (PDF/DOCX/XLSX).'
        )


def extract_youtube_id(url: str) -> str:
    if not url:
        return ''
    patterns = [
        r'(?:youtube\.com/watch\?.*?v=)([A-Za-z0-9_-]{11})',
        r'(?:youtu\.be/)([A-Za-z0-9_-]{11})',
        r'(?:youtube\.com/shorts/)([A-Za-z0-9_-]{11})',
        r'(?:youtube\.com/embed/)([A-Za-z0-9_-]{11})',
    ]
    for pat in patterns:
        match = re.search(pat, url)
        if match:
            return match.group(1)
    return ''


class ChannelConfig(TenantScopedModelMixin):
    """Per-channel provider configuration, sender identity, rate limits & quiet hours."""

    organization = models.ForeignKey(
        'tenants.Organization', null=True, blank=True, on_delete=models.CASCADE,
        related_name='channel_configs', db_index=True,
    )

    class Channel(models.TextChoices):
        WHATSAPP = 'WHATSAPP', 'WhatsApp'
        EMAIL = 'EMAIL', 'Email'

    class Provider(models.TextChoices):
        # WhatsApp providers
        WA_SANDBOX = 'sandbox', 'Sandbox (Local Test Simulator)'
        WA_META_CLOUD = 'meta_cloud', 'Meta WhatsApp Cloud API (Official v21.0)'
        WA_AISENSY = 'aisensy', 'AiSensy Official Campaign API (v2)'
        WA_WEBHOOK_BSP = 'webhook_bsp', 'Custom BSP Webhook (Interakt / WATI / Gupshup / n8n)'
        WA_MANUAL = 'manual_handoff', 'Manual Handoff (wa.me Link Fallback)'
        # Email providers
        EMAIL_SMTP = 'smtp', 'SMTP (Gmail / Zoho / Hostinger / Amazon SES)'
        EMAIL_RESEND = 'resend', 'Resend REST API'
        EMAIL_BREVO = 'brevo', 'Brevo (Sendinblue) REST API'

    channel = models.CharField(max_length=20, choices=Channel.choices)
    provider = models.CharField(max_length=32, choices=Provider.choices, default=Provider.WA_SANDBOX)
    is_enabled = models.BooleanField(default=True)

    # Sender identity
    from_name = models.CharField(max_length=120, blank=True, default='Vaani CRM')
    from_email = models.EmailField(blank=True)
    reply_to_email = models.EmailField(blank=True)
    whatsapp_display_phone = models.CharField(max_length=30, blank=True)
    whatsapp_phone_number_id = models.CharField(max_length=80, blank=True)
    whatsapp_business_account_id = models.CharField(max_length=80, blank=True)
    webhook_verify_token = models.CharField(max_length=128, blank=True)
    public_base_url = models.URLField(blank=True, help_text='Public HTTPS origin, e.g. https://vaaniapp.co.in')

    # Guardrails: throttling & quiet hours
    rate_limit_per_minute = models.PositiveIntegerField(
        default=45, validators=[MinValueValidator(1), MaxValueValidator(600)],
    )
    daily_limit = models.PositiveIntegerField(
        default=1000, validators=[MinValueValidator(1), MaxValueValidator(100000)],
    )
    quiet_hours_enabled = models.BooleanField(default=False)
    quiet_hours_start = models.PositiveSmallIntegerField(
        default=21, validators=[MinValueValidator(0), MaxValueValidator(23)],
        help_text='24h local hour when quiet window begins (e.g. 21 = 9 PM).',
    )
    quiet_hours_end = models.PositiveSmallIntegerField(
        default=9, validators=[MinValueValidator(0), MaxValueValidator(23)],
        help_text='24h local hour when quiet window ends (e.g. 9 = 9 AM).',
    )

    # Provider-specific settings / optional overrides (env vars remain supported fallback)
    credentials = models.JSONField(default=dict, blank=True)

    # Health diagnostics
    last_tested_at = models.DateTimeField(null=True, blank=True)
    last_test_ok = models.BooleanField(default=False)
    last_test_message = models.CharField(max_length=300, blank=True)

    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['channel']
        constraints = [
            models.UniqueConstraint(fields=['organization', 'channel'], name='unique_org_channel_config'),
        ]

    def save(self, *args, **kwargs):
        if isinstance(self.credentials, dict) and self.credentials:
            self.credentials = encrypt_dict_secrets(self.credentials)
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.get_channel_display()} ({self.provider})'

    def get_credential(self, key: str, setting_name: str = '', default: str = '') -> str:
        creds = self.credentials if isinstance(self.credentials, dict) else {}
        raw_val = str(creds.get(key) or '').strip()
        val = decrypt_secret(raw_val).strip() if raw_val else ''
        if val:
            return val
        if setting_name:
            env_val = str(getattr(settings, setting_name, '') or '').strip()
            if env_val:
                return env_val
        return default

    def get_public_base_url(self) -> str:
        raw = (self.public_base_url or getattr(settings, 'PUBLIC_BASE_URL', '') or 'http://localhost:8000').strip()
        return raw.rstrip('/')

    def masked_secret(self, key: str, setting_name: str = '') -> str:
        val = self.get_credential(key, setting_name)
        if not val:
            return ''
        if len(val) <= 8:
            return '••••••••'
        return f'{val[:4]}••••••{val[-4:]}'

    def is_live_provider(self) -> bool:
        return self.provider not in {self.Provider.WA_SANDBOX, self.Provider.WA_MANUAL}

    @property
    def health_meta(self) -> dict:
        creds = self.credentials if isinstance(self.credentials, dict) else {}
        info = creds.get('_health_meta')
        return info if isinstance(info, dict) else {}


class MediaAsset(TenantScopedModelMixin):
    """Reusable images, videos, PDF brochures, and video links for WhatsApp & Email."""

    organization = models.ForeignKey(
        'tenants.Organization', null=True, blank=True, on_delete=models.CASCADE,
        related_name='media_assets', db_index=True,
    )

    class AssetType(models.TextChoices):
        IMAGE = 'IMAGE', 'Image (JPG/PNG/WEBP)'
        VIDEO = 'VIDEO', 'Video File (MP4)'
        DOCUMENT = 'DOCUMENT', 'Document / Brochure (PDF)'
        VIDEO_LINK = 'VIDEO_LINK', 'Video Link (YouTube / Vimeo / URL)'

    title = models.CharField(max_length=160)
    asset_type = models.CharField(max_length=20, choices=AssetType.choices, default=AssetType.IMAGE, db_index=True)
    file = models.FileField(
        upload_to='messaging/assets/%Y/%m/', blank=True, null=True, validators=[validate_media_upload],
    )
    external_url = models.URLField(max_length=500, blank=True)
    thumbnail_url = models.URLField(max_length=500, blank=True)
    mime_type = models.CharField(max_length=100, blank=True)
    file_size = models.PositiveIntegerField(default=0)
    caption_default = models.CharField(max_length=300, blank=True)
    meta_media_id = models.CharField(max_length=128, blank=True)
    meta_media_uploaded_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='messaging_assets',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.title} ({self.get_asset_type_display()})'

    def clean(self):
        super().clean()
        if not self.file and not (self.external_url or '').strip():
            raise ValidationError('Upload a file or provide an external image/video URL.')
        if self.external_url:
            if not self.external_url.lower().startswith(('http://', 'https://')):
                raise ValidationError({'external_url': 'URL must start with http:// or https://.'})

    def save(self, *args, **kwargs):
        if self.file and not self.file_size:
            try:
                self.file_size = self.file.size or 0
            except Exception:
                pass
        if self.external_url and not self.thumbnail_url:
            yt_id = extract_youtube_id(self.external_url)
            if yt_id:
                self.thumbnail_url = f'https://img.youtube.com/vi/{yt_id}/hqdefault.jpg'
                if self.asset_type == self.AssetType.IMAGE:
                    self.asset_type = self.AssetType.VIDEO_LINK
        super().save(*args, **kwargs)

    def resolved_url(self, base_url: str = '') -> str:
        if self.external_url:
            return self.external_url.strip()
        if self.file:
            rel = self.file.url
            if rel.startswith(('http://', 'https://')):
                return rel
            root = (base_url or getattr(settings, 'PUBLIC_BASE_URL', '') or '').rstrip('/')
            return f'{root}{rel}' if root else rel
        return ''

    @property
    def display_preview_url(self) -> str:
        if self.thumbnail_url:
            return self.thumbnail_url
        if self.asset_type == self.AssetType.IMAGE:
            return self.resolved_url('')
        return ''


class MessageTemplate(TenantScopedModelMixin):
    """Unified omnichannel template supporting WhatsApp (including Meta Templates) & Email."""

    organization = models.ForeignKey(
        'tenants.Organization', null=True, blank=True, on_delete=models.CASCADE,
        related_name='message_templates', db_index=True,
    )

    class Channel(models.TextChoices):
        WHATSAPP = 'WHATSAPP', 'WhatsApp Only'
        EMAIL = 'EMAIL', 'Email Only'
        BOTH = 'BOTH', 'WhatsApp + Email'

    class Category(models.TextChoices):
        UTILITY = 'UTILITY', 'Utility / Transactional'
        MARKETING = 'MARKETING', 'Marketing / Promo'
        FOLLOWUP = 'FOLLOWUP', 'Follow-up & Nurturing'
        ONBOARDING = 'ONBOARDING', 'Welcome / Onboarding'
        COUNSELLING = 'COUNSELLING', 'Counselling & Demo'

    class MetaHeaderType(models.TextChoices):
        NONE = 'NONE', 'None'
        TEXT = 'TEXT', 'Text Header'
        IMAGE = 'IMAGE', 'Image Header'
        VIDEO = 'VIDEO', 'Video Header'
        DOCUMENT = 'DOCUMENT', 'Document Header'

    class MetaStatus(models.TextChoices):
        LOCAL = 'LOCAL', 'Local / Draft'
        APPROVED = 'APPROVED', 'Approved (Meta)'
        PENDING = 'PENDING', 'Pending Review'
        REJECTED = 'REJECTED', 'Rejected'
        PAUSED = 'PAUSED', 'Paused'
        DISABLED = 'DISABLED', 'Disabled'

    name = models.CharField(max_length=150)
    slug = models.SlugField(max_length=160, db_index=True)
    channel = models.CharField(max_length=20, choices=Channel.choices, default=Channel.BOTH, db_index=True)
    category = models.CharField(max_length=20, choices=Category.choices, default=Category.FOLLOWUP, db_index=True)

    # Content
    subject = models.CharField(max_length=220, blank=True, help_text='Email subject line (supports {{student_name}}, {{course}}, etc.)')
    header_text = models.CharField(max_length=120, blank=True, help_text='Optional WhatsApp bold header line (for TEXT header templates).')
    body_text = models.TextField(max_length=4000, help_text='Plain text body used for WhatsApp and Email fallback.')
    body_html = models.TextField(blank=True, help_text='Optional custom HTML body for Email; leave blank for auto-branded layout.')
    footer_text = models.CharField(max_length=120, blank=True, help_text='Optional WhatsApp muted footer, e.g. Reply STOP to opt out.')
    buttons = models.JSONField(
        default=list, blank=True,
        help_text='Optional WhatsApp interactive buttons, e.g. [{"type":"QUICK_REPLY","text":"Yes, Interested"},{"type":"URL","text":"Fee Guide","url":"https://..."}]',
    )

    # Rich Media & CTA
    media_asset = models.ForeignKey(
        MediaAsset, null=True, blank=True, on_delete=models.SET_NULL, related_name='templates',
    )
    image_url = models.URLField(max_length=500, blank=True)
    video_url = models.URLField(max_length=500, blank=True)
    cta_label = models.CharField(max_length=80, blank=True)
    cta_url = models.URLField(max_length=500, blank=True)

    # Official Meta WhatsApp Cloud API approved template mapping
    wa_meta_template_name = models.CharField(
        max_length=120, blank=True,
        help_text='Exact Meta WhatsApp Manager / AiSensy campaign name (required for bulk / cold outreach outside 24h window).',
    )
    wa_meta_template_id = models.CharField(max_length=120, blank=True)
    wa_meta_language = models.CharField(max_length=20, blank=True, default='en')
    wa_meta_header_type = models.CharField(
        max_length=20, choices=MetaHeaderType.choices, default=MetaHeaderType.NONE,
    )
    wa_meta_body_vars = models.JSONField(
        default=list, blank=True,
        help_text='Ordered placeholder names mapped to Meta {{1}}, {{2}}... e.g. ["student_name", "course"]',
    )
    wa_meta_status = models.CharField(
        max_length=20, choices=MetaStatus.choices, default=MetaStatus.LOCAL, db_index=True,
    )
    wa_meta_category = models.CharField(max_length=32, blank=True, default='')
    wa_meta_rejection_reason = models.CharField(max_length=300, blank=True)
    wa_meta_synced_at = models.DateTimeField(null=True, blank=True)

    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['organization', 'slug'], name='unique_org_msg_template_slug'),
        ]

    def __str__(self):
        return f'{self.name} [{self.get_channel_display()}]'


class Campaign(TenantScopedModelMixin):
    """Bulk & scheduled WhatsApp / Email / Omnichannel campaign with live progress counters."""

    organization = models.ForeignKey(
        'tenants.Organization', null=True, blank=True, on_delete=models.CASCADE,
        related_name='messaging_campaigns', db_index=True,
    )

    class Channel(models.TextChoices):
        WHATSAPP = 'WHATSAPP', 'WhatsApp'
        EMAIL = 'EMAIL', 'Email'
        BOTH = 'BOTH', 'WhatsApp + Email'

    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        SCHEDULED = 'SCHEDULED', 'Scheduled'
        RUNNING = 'RUNNING', 'Running'
        PAUSED = 'PAUSED', 'Paused'
        COMPLETED = 'COMPLETED', 'Completed'
        CANCELLED = 'CANCELLED', 'Cancelled'
        FAILED = 'FAILED', 'Failed'

    name = models.CharField(max_length=180)
    description = models.TextField(blank=True)
    channel = models.CharField(max_length=20, choices=Channel.choices, default=Channel.WHATSAPP, db_index=True)
    template = models.ForeignKey(
        MessageTemplate, null=True, blank=True, on_delete=models.SET_NULL, related_name='campaigns',
    )

    # Resolved / inline content snapshot
    subject = models.CharField(max_length=220, blank=True)
    body_text = models.TextField(max_length=4000, blank=True)
    body_html = models.TextField(blank=True)
    media_asset = models.ForeignKey(
        MediaAsset, null=True, blank=True, on_delete=models.SET_NULL, related_name='campaigns',
    )
    image_url = models.URLField(max_length=500, blank=True)
    video_url = models.URLField(max_length=500, blank=True)
    cta_label = models.CharField(max_length=80, blank=True)
    cta_url = models.URLField(max_length=500, blank=True)
    wa_meta_template_name = models.CharField(max_length=120, blank=True)
    wa_meta_language = models.CharField(max_length=20, blank=True, default='en')
    wa_meta_body_vars = models.JSONField(default=list, blank=True)

    # Audience segment definition & AiSensy retargeting lineage
    audience_filters = models.JSONField(default=dict, blank=True)
    source_campaign = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='retarget_campaigns',
    )
    retarget_segment = models.CharField(max_length=32, blank=True)

    # Lifecycle & throttling
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True)
    scheduled_at = models.DateTimeField(null=True, blank=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    throttle_per_minute = models.PositiveIntegerField(
        default=45, validators=[MinValueValidator(1), MaxValueValidator(600)],
    )

    # Aggregated live metrics
    total_recipients = models.PositiveIntegerField(default=0)
    queued_count = models.PositiveIntegerField(default=0)
    sent_count = models.PositiveIntegerField(default=0)
    delivered_count = models.PositiveIntegerField(default=0)
    read_count = models.PositiveIntegerField(default=0)
    replied_count = models.PositiveIntegerField(default=0)
    opened_count = models.PositiveIntegerField(default=0)
    clicked_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(default=0)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='campaigns',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.name} ({self.get_status_display()})'

    @property
    def sent_total(self) -> int:
        """Cumulative count of messages successfully handed off to provider (sent + delivered + read + opened + clicked)."""
        return self.sent_count + self.delivered_count + self.read_count + self.opened_count + self.clicked_count

    @property
    def delivered_total(self) -> int:
        """Cumulative count of messages delivered or progressed beyond delivered (delivered + read + opened + clicked)."""
        return self.delivered_count + self.read_count + self.opened_count + self.clicked_count

    @property
    def progress_pct(self) -> int:
        if not self.total_recipients:
            return 0
        done = self.sent_total + self.failed_count + self.skipped_count
        return min(100, int(round((done / self.total_recipients) * 100)))


class AutomationRule(TenantScopedModelMixin):
    """Event-driven automatic WhatsApp / Email workflow rule."""

    organization = models.ForeignKey(
        'tenants.Organization', null=True, blank=True, on_delete=models.CASCADE,
        related_name='messaging_automations', db_index=True,
    )

    class Trigger(models.TextChoices):
        LEAD_CREATED = 'LEAD_CREATED', 'New Lead Created / Website Enquiry'
        LEAD_STATUS_CHANGED = 'LEAD_STATUS_CHANGED', 'Lead Status Changed'
        LEAD_TEMP_HOT = 'LEAD_TEMP_HOT', 'Lead AI Score Reaches Hot (80+)'
        LEAD_TEMP_WARM = 'LEAD_TEMP_WARM', 'Lead AI Score Reaches Warm (60+)'
        CALL_OUTCOME = 'CALL_OUTCOME', 'Call Logged With Specific Outcome'
        COUNSELLING_BOOKED = 'COUNSELLING_BOOKED', 'Counselling / Demo Scheduled'
        ADMISSION_CREATED = 'ADMISSION_CREATED', 'Admission Confirmed'
        FOLLOWUP_SCHEDULED = 'FOLLOWUP_SCHEDULED', 'Follow-up Scheduled'

    class Channel(models.TextChoices):
        WHATSAPP = 'WHATSAPP', 'WhatsApp'
        EMAIL = 'EMAIL', 'Email'
        BOTH = 'BOTH', 'WhatsApp + Email'

    name = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    trigger = models.CharField(max_length=32, choices=Trigger.choices, db_index=True)
    channel = models.CharField(max_length=20, choices=Channel.choices, default=Channel.WHATSAPP)
    template = models.ForeignKey(
        MessageTemplate, on_delete=models.PROTECT, related_name='automation_rules',
    )
    conditions = models.JSONField(
        default=dict, blank=True,
        help_text='Optional filter conditions, e.g. {"target_status": "INTERESTED", "target_outcome": "NO_ANSWER", "service_id": 1}',
    )
    delay_minutes = models.PositiveIntegerField(
        default=0, validators=[MaxValueValidator(43200)],
        help_text='Delay before dispatch (0 = immediate).',
    )
    cooldown_hours = models.PositiveIntegerField(
        default=24, validators=[MinValueValidator(0), MaxValueValidator(8760)],
        help_text='Minimum hours before this same rule can message the same lead again.',
    )
    respect_quiet_hours = models.BooleanField(default=True)
    is_active = models.BooleanField(default=False, db_index=True)

    triggered_count = models.PositiveIntegerField(default=0)
    sent_count = models.PositiveIntegerField(default=0)
    last_triggered_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_active', 'name']

    def __str__(self):
        return f'{self.name} ({self.get_trigger_display()})'


class ContactPreference(models.Model):
    """Per-lead / contact opt-out compliance & Meta 24-hour customer service window tracker."""

    lead = models.OneToOneField(
        'leads.Lead', null=True, blank=True, on_delete=models.CASCADE, related_name='messaging_preference',
    )
    phone_normalized = models.CharField(max_length=24, blank=True, db_index=True)
    email_normalized = models.EmailField(blank=True, db_index=True)
    whatsapp_opted_out = models.BooleanField(default=False, db_index=True)
    email_opted_out = models.BooleanField(default=False, db_index=True)
    opted_out_reason = models.CharField(max_length=250, blank=True)
    opted_out_at = models.DateTimeField(null=True, blank=True)
    last_inbound_whatsapp_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return f'ContactPreference({self.phone_normalized or self.email_normalized or self.lead_id})'

    @property
    def within_24h_whatsapp_window(self) -> bool:
        return self.window_24h_seconds_left > 0

    @property
    def window_24h_seconds_left(self) -> int:
        if not self.last_inbound_whatsapp_at:
            return 0
        elapsed = (timezone.now() - self.last_inbound_whatsapp_at).total_seconds()
        return max(0, int(86400 - elapsed))


class MessageLog(TenantScopedModelMixin):
    """Unified immutable ledger & dispatch queue for every WhatsApp & Email message."""

    organization = models.ForeignKey(
        'tenants.Organization', null=True, blank=True, on_delete=models.CASCADE,
        related_name='message_logs', db_index=True,
    )

    class Channel(models.TextChoices):
        WHATSAPP = 'WHATSAPP', 'WhatsApp'
        EMAIL = 'EMAIL', 'Email'

    class Direction(models.TextChoices):
        OUTBOUND = 'OUTBOUND', 'Outbound'
        INBOUND = 'INBOUND', 'Inbound'

    class Mode(models.TextChoices):
        DIRECT = 'DIRECT', 'Direct 1:1'
        CAMPAIGN = 'CAMPAIGN', 'Bulk Campaign'
        AUTOMATION = 'AUTOMATION', 'Auto-Message'
        TEST = 'TEST', 'Provider Test'

    class MediaType(models.TextChoices):
        NONE = 'NONE', 'Text Only'
        IMAGE = 'IMAGE', 'Image'
        VIDEO = 'VIDEO', 'Video File'
        DOCUMENT = 'DOCUMENT', 'Document / PDF'
        VIDEO_LINK = 'VIDEO_LINK', 'Video Link'

    class Status(models.TextChoices):
        QUEUED = 'QUEUED', 'Queued'
        SENDING = 'SENDING', 'Sending'
        SENT = 'SENT', 'Sent'
        DELIVERED = 'DELIVERED', 'Delivered'
        READ = 'READ', 'Read'
        OPENED = 'OPENED', 'Opened'
        CLICKED = 'CLICKED', 'Clicked'
        FAILED = 'FAILED', 'Failed'
        SKIPPED = 'SKIPPED', 'Skipped'
        RECEIVED = 'RECEIVED', 'Received (Inbound)'

    tracking_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    channel = models.CharField(max_length=20, choices=Channel.choices, db_index=True)
    direction = models.CharField(max_length=16, choices=Direction.choices, default=Direction.OUTBOUND, db_index=True)
    mode = models.CharField(max_length=20, choices=Mode.choices, default=Mode.DIRECT, db_index=True)

    lead = models.ForeignKey(
        'leads.Lead', null=True, blank=True, on_delete=models.SET_NULL, related_name='message_logs',
    )
    campaign = models.ForeignKey(
        Campaign, null=True, blank=True, on_delete=models.SET_NULL, related_name='messages',
    )
    automation_rule = models.ForeignKey(
        AutomationRule, null=True, blank=True, on_delete=models.SET_NULL, related_name='messages',
    )
    template = models.ForeignKey(
        MessageTemplate, null=True, blank=True, on_delete=models.SET_NULL, related_name='messages',
    )
    media_asset = models.ForeignKey(
        MediaAsset, null=True, blank=True, on_delete=models.SET_NULL, related_name='messages',
    )

    # Recipient snapshot
    recipient_name = models.CharField(max_length=200, blank=True)
    recipient_phone = models.CharField(max_length=32, blank=True, db_index=True)
    recipient_email = models.EmailField(blank=True, db_index=True)

    # Content snapshot
    subject = models.CharField(max_length=240, blank=True)
    body_text = models.TextField(blank=True)
    body_html = models.TextField(blank=True)
    media_type = models.CharField(max_length=20, choices=MediaType.choices, default=MediaType.NONE)
    media_url = models.URLField(max_length=500, blank=True)
    video_url = models.URLField(max_length=500, blank=True)
    cta_label = models.CharField(max_length=80, blank=True)
    cta_url = models.URLField(max_length=500, blank=True)
    wa_meta_template_name = models.CharField(max_length=120, blank=True)
    wa_meta_language = models.CharField(max_length=20, blank=True, default='en')
    wa_meta_params = models.JSONField(default=list, blank=True)

    # Delivery tracking & queue fields
    provider_name = models.CharField(max_length=40, blank=True)
    provider_message_id = models.CharField(max_length=180, blank=True, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED, db_index=True)
    scheduled_for = models.DateTimeField(default=timezone.now, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=3)
    next_retry_at = models.DateTimeField(null=True, blank=True, db_index=True)
    error_code = models.CharField(max_length=80, blank=True)
    error_message = models.TextField(blank=True)

    sent_at = models.DateTimeField(null=True, blank=True, db_index=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    opened_at = models.DateTimeField(null=True, blank=True)
    clicked_at = models.DateTimeField(null=True, blank=True)
    open_count = models.PositiveIntegerField(default=0)
    click_count = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)

    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='sent_messages',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status', 'scheduled_for'], name='msg_queue_sched_idx'),
            models.Index(fields=['campaign', 'status'], name='msg_camp_status_idx'),
            models.Index(fields=['automation_rule', 'lead', 'created_at'], name='msg_auto_cooldown_idx'),
        ]

    def __str__(self):
        dest = self.recipient_phone if self.channel == self.Channel.WHATSAPP else self.recipient_email
        return f'{self.channel} -> {dest} [{self.status}]'
