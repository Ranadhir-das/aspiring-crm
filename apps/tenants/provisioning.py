"""Self-serve & admin workspace provisioning with industry presets."""
from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .context import organization_scope
from .models import Organization, RESERVED_PUBLIC_SLUGS, TenantMembership, TenantSettings, normalize_workspace_slug

INDUSTRY_PRESET_SERVICES = {
    Organization.IndustryPreset.EDUCATION: [
        ('MBBS_ABROAD', 'MBBS Abroad', 'International medical admissions & university counseling.'),
        ('STUDY_ABROAD', 'Study Abroad', 'Global UG/PG study abroad applications & visas.'),
        ('DOMESTIC_ADMISSIONS', 'Domestic Admissions', 'Indian college counseling & direct admissions.'),
    ],
    Organization.IndustryPreset.B2B_SERVICES: [
        ('APOSTILLE', 'MEA Apostille & Attestation', 'Corporate & visa document apostille workflows.'),
        ('B2B_PARTNER', 'B2B Agency Partnerships', 'Corporate partner onboarding & SLA management.'),
        ('CONSULTING', 'Business Consulting', 'Enterprise advisory & compliance services.'),
    ],
    Organization.IndustryPreset.REAL_ESTATE: [
        ('RESIDENTIAL', 'Residential Sales', 'Apartments, villas & builder inventory.'),
        ('COMMERCIAL', 'Commercial Leasing', 'Office spaces, retail & investments.'),
        ('SITE_VISITS', 'Site Visit Desk', 'Scheduled property tours & channel partners.'),
    ],
    Organization.IndustryPreset.HEALTHCARE: [
        ('APPOINTMENTS', 'Clinic Appointments', 'OPD consultations & diagnostic bookings.'),
        ('SURGERY_CARE', 'Specialty Care', 'High-intent treatment & insurance counseling.'),
    ],
    Organization.IndustryPreset.CUSTOM: [
        ('SALES', 'Core Sales Pipeline', 'Primary inbound and outbound sales leads.'),
        ('SUPPORT', 'Customer Inquiries', 'Incoming inquiries & account renewals.'),
    ],
}


@transaction.atomic
def provision_organization(
    *,
    name: str,
    slug: str,
    owner_email: str,
    owner_password: str,
    owner_first_name: str = '',
    owner_last_name: str = '',
    owner_username: str = '',
    phone: str = '',
    industry_preset: str = Organization.IndustryPreset.EDUCATION,
    plan_code: str = 'starter',
    trial_days: int = 14,
    allow_system_slug: bool = False,
    is_demo: bool = False,
):
    """Atomically provision a complete multi-tenant SaaS workspace, owner user, trial subscription & presets."""
    User = get_user_model()

    clean_name = str(name or '').strip()
    clean_slug = normalize_workspace_slug(slug)
    clean_email = str(owner_email or '').strip().lower()

    if not clean_name:
        raise ValidationError({'name': 'Company / organization name is required.'})
    if len(clean_slug) < 3:
        raise ValidationError({'slug': 'Workspace slug must be at least 3 characters (letters, numbers, hyphens).'})
    if not allow_system_slug and clean_slug in RESERVED_PUBLIC_SLUGS:
        raise ValidationError({'slug': f"Subdomain '{clean_slug}' is reserved. Please choose another."})
    if Organization.objects.filter(slug=clean_slug).exists():
        raise ValidationError({'slug': f"Workspace '{clean_slug}' is already taken."})
    if not clean_email or '@' not in clean_email:
        raise ValidationError({'owner_email': 'Please enter a valid work email address.'})
    if not owner_password or len(owner_password) < 8:
        raise ValidationError({'owner_password': 'Password must be at least 8 characters long.'})

    if industry_preset not in dict(Organization.IndustryPreset.choices):
        industry_preset = Organization.IndustryPreset.CUSTOM

    now = timezone.now()
    org = Organization(
        name=clean_name,
        slug=clean_slug,
        industry_preset=industry_preset,
        status=Organization.Status.ACTIVE if is_demo else Organization.Status.TRIAL,
        is_demo=is_demo,
        is_active=True,
        owner_email=clean_email,
        phone=str(phone or '').strip()[:30],
        trial_ends_at=None if is_demo else (now + timedelta(days=max(1, int(trial_days)))),
    )
    if not allow_system_slug:
        org.full_clean()
    org.save()

    # Resolve globally unique owner username outside any tenant RLS filter
    base_username = (owner_username or clean_email.split('@')[0] or f'{clean_slug}_admin').strip().lower()
    base_username = ''.join(ch for ch in base_username if ch.isalnum() or ch in {'_', '.', '-'})[:40] or f'{clean_slug}_admin'
    final_username = base_username
    suffix = 1
    with organization_scope(None):
        while User.objects.filter(username__iexact=final_username).exists():
            final_username = f'{base_username[:32]}_{clean_slug[:8]}_{suffix}'
            suffix += 1

    # Provision settings, owner, membership, subscription & starter defaults inside the new org scope
    with organization_scope(org):
        TenantSettings.objects.create(
            organization=org,
            company_display_name=clean_name,
            support_email=clean_email,
            geofence_enabled=False if is_demo else True,
            enabled_modules={
                'leads': True,
                'calls': True,
                'recordings': True,
                'enquiry_calls': True,
                'attendance': True,
                'messaging': True,
                'quizzes': plan_code in {'growth', 'business', 'enterprise'} or is_demo,
                'desktop_tracker': True,
                'location_tracking': True,
                'vaani_ai': True,
            },
        )

        owner = User.objects.create_user(
            username=final_username,
            email=clean_email,
            password=owner_password,
            first_name=(owner_first_name or clean_name.split()[0])[:150],
            last_name=(owner_last_name or '')[:150],
            phone=str(phone or '').strip()[:20],
            role=User.Role.ADMIN,
            designation='Workspace Owner',
            organization=org,
            is_active=True,
            registration_pending=False,
            can_contact_via_message=True,
            shift_workflow_enabled=False,
            shift_geofence_enforced=False,
        )

        TenantMembership.objects.create(
            organization=org,
            user=owner,
            role=TenantMembership.Role.ORG_OWNER,
            is_default=True,
            is_active=True,
        )

        from apps.billing.entitlements import ensure_subscription

        subscription = ensure_subscription(org, plan_code=plan_code, trial_days=trial_days)
        _seed_workspace_starter_defaults(org, owner)

    return org, owner, subscription


def _seed_workspace_starter_defaults(org: Organization, owner) -> None:
    """Seed minimal clean operational defaults so a freshly signed-up workspace is ready immediately."""
    from apps.activity.models import ActivityCategory, BreakReasonConfig
    from apps.chat.models import ChatChannel
    from apps.leads.models import Service
    from apps.messaging.models import ChannelConfig

    for code, name, desc in INDUSTRY_PRESET_SERVICES.get(org.industry_preset, INDUSTRY_PRESET_SERVICES[Organization.IndustryPreset.CUSTOM]):
        Service.objects.get_or_create(
            organization=org,
            code=code,
            defaults={'name': name, 'description': desc, 'is_active': True},
        )

    ActivityCategory.objects.get_or_create(
        organization=org,
        slug='calling',
        defaults={
            'name': 'Calling & Lead Follow-up',
            'icon_key': 'phone',
            'color_hex': '#2563EB',
            'is_active': True,
            'sort_order': 1,
            'is_default_for_caller': True,
        },
    )
    ActivityCategory.objects.get_or_create(
        organization=org,
        slug='general-work',
        defaults={
            'name': 'General Operations',
            'icon_key': 'briefcase',
            'color_hex': '#0F766E',
            'is_active': True,
            'sort_order': 2,
            'is_default_general': True,
        },
    )
    BreakReasonConfig.objects.get_or_create(
        organization=org,
        code='LUNCH',
        defaults={'name': 'Lunch Break', 'warning_threshold_minutes': 45, 'is_active': True, 'sort_order': 1},
    )
    BreakReasonConfig.objects.get_or_create(
        organization=org,
        code='TEA',
        defaults={'name': 'Tea / Short Break', 'warning_threshold_minutes': 15, 'is_active': True, 'sort_order': 2},
    )
    ChatChannel.objects.get_or_create(
        organization=org,
        name='General',
        defaults={
            'kind': ChatChannel.Kind.GENERAL,
            'description': f'Team announcement & coordination channel for {org.name}.',
            'created_by': owner,
        },
    )
    ChannelConfig.objects.get_or_create(
        organization=org,
        channel=ChannelConfig.Channel.WHATSAPP,
        defaults={
            'provider': ChannelConfig.Provider.WA_SANDBOX,
            'is_enabled': True,
            'from_name': org.name[:120],
            'public_base_url': org.workspace_url,
            'updated_by': owner,
        },
    )
    ChannelConfig.objects.get_or_create(
        organization=org,
        channel=ChannelConfig.Channel.EMAIL,
        defaults={
            'provider': ChannelConfig.Provider.WA_SANDBOX,
            'is_enabled': True,
            'from_name': org.name[:120],
            'from_email': org.owner_email or '',
            'public_base_url': org.workspace_url,
            'updated_by': owner,
        },
    )
