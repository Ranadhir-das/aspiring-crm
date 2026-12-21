"""Core multi-tenant models: Organization, TenantSettings, and TenantMembership."""
from __future__ import annotations

import re
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.utils import timezone

from .crypto import decrypt_json_blob, encrypt_json_blob

SLUG_REGEX = RegexValidator(
    regex=r'^[a-z0-9][a-z0-9-]{1,48}[a-z0-9]$',
    message='Workspace slug must be 3–50 lowercase letters, numbers, or hyphens (no leading/trailing hyphen).',
)

# Publicly blocked subdomain slugs (system 'demo' and 'default' are permitted only for internal creation)
RESERVED_PUBLIC_SLUGS = frozenset({
    'www', 'app', 'api', 'admin', 'platform-admin', 'platform', 'static', 'media',
    'releases', 'cdn', 'mail', 'smtp', 'imap', 'ws', 'wss', 'support', 'help',
    'status', 'billing', 'signup', 'register', 'login', 'logout', 'pricing',
    'auth', 'oauth', 'webhooks', 'webhook', 'vaani', 'root', 'system', 'demo', 'default',
    'staging', 'prod', 'production', 'internal', 'docs', 'blog', 'assets',
})


def normalize_workspace_slug(raw: str) -> str:
    slug = re.sub(r'[^a-z0-9-]+', '-', str(raw or '').strip().lower())
    slug = re.sub(r'-{2,}', '-', slug).strip('-')
    return slug[:50]


class Organization(models.Model):
    class IndustryPreset(models.TextChoices):
        EDUCATION = 'EDUCATION', 'Education & Admissions'
        B2B_SERVICES = 'B2B_SERVICES', 'B2B Services & Apostille / Agencies'
        REAL_ESTATE = 'REAL_ESTATE', 'Real Estate & Property'
        HEALTHCARE = 'HEALTHCARE', 'Healthcare & Clinics'
        CUSTOM = 'CUSTOM', 'General Sales & Operations'

    class Status(models.TextChoices):
        TRIAL = 'TRIAL', 'Free Trial'
        ACTIVE = 'ACTIVE', 'Active'
        PAST_DUE = 'PAST_DUE', 'Past Due (Grace Period)'
        SUSPENDED = 'SUSPENDED', 'Suspended'
        CANCELLED = 'CANCELLED', 'Cancelled'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=160)
    slug = models.SlugField(max_length=50, unique=True, db_index=True)
    industry_preset = models.CharField(
        max_length=24,
        choices=IndustryPreset.choices,
        default=IndustryPreset.EDUCATION,
    )
    timezone = models.CharField(max_length=64, default='Asia/Kolkata')
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.TRIAL,
        db_index=True,
    )
    is_demo = models.BooleanField(default=False, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)

    # Commercial & GST billing metadata
    owner_email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    gstin = models.CharField(max_length=20, blank=True, help_text='Optional 15-character Indian GSTIN')
    billing_address = models.TextField(blank=True)
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspension_reason = models.CharField(max_length=255, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        indexes = [
            models.Index(fields=['status', 'is_active'], name='idx_org_status_active'),
        ]

    def clean(self):
        super().clean()
        if self.slug:
            self.slug = self.slug.strip().lower()
        if self.slug not in {'demo', 'default'}:
            SLUG_REGEX(self.slug)
            if self.slug in RESERVED_PUBLIC_SLUGS:
                raise ValidationError({'slug': f"Workspace slug '{self.slug}' is reserved. Choose another subdomain."})

    def save(self, *args, **kwargs):
        if self.slug:
            self.slug = self.slug.strip().lower()
        super().save(*args, **kwargs)

    @property
    def subdomain_host(self) -> str:
        base_domain = getattr(settings, 'SAAS_BASE_DOMAIN', 'vaaniapp.co.in')
        if self.is_demo or self.slug == 'demo':
            return f'demo.{base_domain}'
        if self.slug == 'default':
            return f'app.{base_domain}'
        return f'{self.slug}.{base_domain}'

    @property
    def workspace_url(self) -> str:
        return f'https://{self.subdomain_host}'

    @property
    def is_suspended(self) -> bool:
        return self.status in {self.Status.SUSPENDED, self.Status.CANCELLED} or not self.is_active

    @property
    def trial_days_remaining(self) -> int:
        if not self.trial_ends_at:
            return 0
        delta = self.trial_ends_at - timezone.now()
        return max(0, delta.days + (1 if delta.seconds > 0 else 0))

    def __str__(self):
        return f'{self.name} ({self.slug})'


class TenantSettings(models.Model):
    """Per-organization branding, policy thresholds, module toggles, and encrypted secrets."""

    organization = models.OneToOneField(
        Organization,
        on_delete=models.CASCADE,
        related_name='settings',
    )
    company_display_name = models.CharField(max_length=160, blank=True)
    support_email = models.EmailField(blank=True)
    primary_color = models.CharField(max_length=16, default='#2563EB')

    # Operational policies
    geofence_enabled = models.BooleanField(default=True)
    geofence_radius_meters = models.PositiveIntegerField(
        default=50,
        validators=[MinValueValidator(20), MaxValueValidator(5000)],
    )
    face_match_threshold = models.FloatField(
        default=0.363,
        validators=[MinValueValidator(0.1), MaxValueValidator(0.95)],
    )
    caller_workload_target = models.PositiveIntegerField(
        default=30,
        validators=[MinValueValidator(5), MaxValueValidator(500)],
    )

    # Extensible module switches & custom lead field definitions
    enabled_modules = models.JSONField(default=dict, blank=True)
    custom_lead_fields_schema = models.JSONField(default=list, blank=True)

    # Fernet-encrypted JSON blob for tenant-specific API secrets
    encrypted_secrets = models.TextField(blank=True, default='')

    updated_at = models.DateTimeField(auto_now=True)

    def get_secrets_dict(self) -> dict:
        return decrypt_json_blob(self.encrypted_secrets)

    def get_secret(self, key: str, default: str = '') -> str:
        return str(self.get_secrets_dict().get(key) or default)

    def set_secret(self, key: str, value: str, *, save: bool = True) -> None:
        data = self.get_secrets_dict()
        if value:
            data[key] = value
        else:
            data.pop(key, None)
        self.encrypted_secrets = encrypt_json_blob(data)
        if save and self.pk:
            self.save(update_fields=['encrypted_secrets', 'updated_at'])

    def __str__(self):
        return f'Settings for {self.organization.slug}'


class TenantMembership(models.Model):
    """Explicit organization membership linking a User to one or more SaaS Workspaces."""

    class Role(models.TextChoices):
        ORG_OWNER = 'ORG_OWNER', 'Organization Owner'
        ADMIN = 'ADMIN', 'Admin'
        MANAGER = 'MANAGER', 'Manager'
        IT_LEAD = 'IT_LEAD', 'IT Team Lead'
        CALLER = 'CALLER', 'Caller'
        COUNSELOR = 'COUNSELOR', 'Counselor'
        EMPLOYEE = 'EMPLOYEE', 'Employee'
        IT = 'IT', 'IT Member'
        ACCOUNTANT = 'ACCOUNTANT', 'Accountant'

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name='memberships',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='tenant_memberships',
    )
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.EMPLOYEE)
    is_default = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True, db_index=True)
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'user'],
                name='unique_org_user_membership',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'is_active'], name='idx_tmem_user_active'),
            models.Index(fields=['organization', 'role', 'is_active'], name='idx_tmem_org_role'),
        ]

    def __str__(self):
        return f'{self.user} @ {self.organization.slug} ({self.role})'
