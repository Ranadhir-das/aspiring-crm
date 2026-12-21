"""Idempotent data migration: create default Organization & Plans, backfill organization_id & phone_identity."""
import re
from decimal import Decimal

from django.conf import settings
from django.db import migrations


def _compute_phone_identity(value: str) -> str:
    digits = re.sub(r'[^0-9]', '', str(value or ''))
    if digits.startswith('00'):
        digits = digits[2:]
    if len(digits) == 12 and digits.startswith('91'):
        return digits[2:]
    if len(digits) == 11 and digits.startswith('0'):
        return digits[1:]
    return digits[:24]


def backfill_tenants_and_phone_identity(apps, schema_editor):
    Organization = apps.get_model('tenants', 'Organization')
    TenantSettings = apps.get_model('tenants', 'TenantSettings')
    Plan = apps.get_model('billing', 'Plan')
    Subscription = apps.get_model('billing', 'Subscription')

    is_demo = bool(getattr(settings, 'DEMO_MODE', False))
    slug = 'demo' if is_demo else 'default'
    name = 'Vaani Demo Organization' if is_demo else 'Vaani Default Workspace'

    default_org, _ = Organization.objects.get_or_create(
        slug=slug,
        defaults={
            'name': name,
            'industry_preset': 'EDUCATION',
            'status': 'ACTIVE',
            'is_demo': is_demo,
            'is_active': True,
        },
    )
    TenantSettings.objects.get_or_create(
        organization=default_org,
        defaults={'company_display_name': name, 'geofence_enabled': not is_demo},
    )

    # Seed commercial plans idempotently
    plan_specs = (
        ('starter', 'Starter', 'Essential telecalling CRM, recordings & attendance.', Decimal('2499.00'), Decimal('24990.00'), 10, 15000, 100, 10, False, 10,
         {'messaging': False, 'quizzes': False, 'ai_transcription': True, 'desktop_tracker': True, 'location_tracking': True, 'vaani_ai_bot': False, 'api_webhooks': True, 'custom_branding': False}),
        ('growth', 'Growth', 'Full WhatsApp campaigns, AI briefs, proctored quizzes & PC tracking.', Decimal('5999.00'), Decimal('59990.00'), 50, 100000, 1000, 100, True, 20,
         {'messaging': True, 'quizzes': True, 'ai_transcription': True, 'desktop_tracker': True, 'location_tracking': True, 'vaani_ai_bot': True, 'api_webhooks': True, 'custom_branding': True}),
        ('business', 'Business', 'High-volume multi-branch teams with custom quotas & priority AI.', Decimal('14999.00'), Decimal('149990.00'), 250, 0, 5000, 500, False, 30,
         {'messaging': True, 'quizzes': True, 'ai_transcription': True, 'desktop_tracker': True, 'location_tracking': True, 'vaani_ai_bot': True, 'api_webhooks': True, 'custom_branding': True}),
    )
    plans = {}
    for code, pname, tag, mo, yr, seats, max_l, ai_m, st_gb, pop, order, feats in plan_specs:
        p, _ = Plan.objects.get_or_create(
            code=code,
            defaults={
                'name': pname, 'tagline': tag,
                'monthly_price_inr': mo, 'annual_price_inr': yr,
                'max_active_users': seats, 'max_leads': max_l,
                'monthly_ai_minutes': ai_m, 'max_storage_gb': st_gb,
                'is_public': True, 'is_active': True, 'is_popular': pop,
                'sort_order': order, 'features': feats,
            },
        )
        plans[code] = p

    Subscription.objects.get_or_create(
        organization=default_org,
        defaults={
            'plan': plans['business' if is_demo else 'growth'],
            'status': 'ACTIVE',
            'billing_cycle': 'MONTHLY',
            'payment_mode': 'MANUAL',
        },
    )

    # Backfill organization_id on every existing tenant-owned record where NULL
    User = apps.get_model('accounts', 'User')
    User.objects.filter(organization__isnull=True, is_superuser=False).update(organization=default_org)

    tenant_models = [
        ('leads', 'Service'),
        ('leads', 'WebsiteSource'),
        ('leads', 'Lead'),
        ('leads', 'LeadImportBatch'),
        ('leads', 'Admission'),
        ('leads', 'Counselling'),
        ('leads', 'WhatsAppTemplate'),
        ('calls', 'Call'),
        ('calls', 'IncomingEnquiryCall'),
        ('followups', 'FollowUp'),
        ('activity', 'ActivityLog'),
        ('activity', 'ActivityCategory'),
        ('activity', 'BreakReasonConfig'),
        ('activity', 'OfficeLocation'),
        ('activity', 'WorkSession'),
        ('activity', 'DesktopDevice'),
        ('activity', 'DesktopDailySummary'),
        ('web', 'LeaveRequest'),
        ('web', 'Attendance'),
        ('web', 'Holiday'),
        ('web', 'WorkReport'),
        ('web', 'Project'),
        ('web', 'Expense'),
        ('web', 'Payroll'),
        ('web', 'AuditEvent'),
        ('web', 'Customer'),
        ('web', 'Invoice'),
        ('web', 'Notice'),
        ('chat', 'ChatChannel'),
        ('performance', 'PointsEntry'),
        ('messaging', 'ChannelConfig'),
        ('messaging', 'MediaAsset'),
        ('messaging', 'MessageTemplate'),
        ('messaging', 'Campaign'),
        ('messaging', 'AutomationRule'),
        ('messaging', 'MessageLog'),
        ('quizzes', 'Quiz'),
        ('notifications', 'Notification'),
    ]
    for app_label, model_name in tenant_models:
        model_cls = apps.get_model(app_label, model_name)
        model_cls.objects.filter(organization__isnull=True).update(organization=default_org)

    # Backfill indexed phone_identity on existing Leads and Calls
    Lead = apps.get_model('leads', 'Lead')
    leads_to_update = []
    for lead in Lead.objects.filter(phone_identity='').only('id', 'phone', 'phone_identity').iterator():
        ident = _compute_phone_identity(lead.phone)
        if ident:
            lead.phone_identity = ident
            leads_to_update.append(lead)
            if len(leads_to_update) >= 500:
                Lead.objects.bulk_update(leads_to_update, ['phone_identity'])
                leads_to_update.clear()
    if leads_to_update:
        Lead.objects.bulk_update(leads_to_update, ['phone_identity'])

    Call = apps.get_model('calls', 'Call')
    calls_to_update = []
    for call in Call.objects.filter(phone_identity='').only('id', 'phone_number', 'phone_identity').iterator():
        ident = _compute_phone_identity(call.phone_number)
        if ident:
            call.phone_identity = ident
            calls_to_update.append(call)
            if len(calls_to_update) >= 500:
                Call.objects.bulk_update(calls_to_update, ['phone_identity'])
                calls_to_update.clear()
    if calls_to_update:
        Call.objects.bulk_update(calls_to_update, ['phone_identity'])


class Migration(migrations.Migration):
    dependencies = [
        ('tenants', '0001_initial'),
        ('billing', '0001_initial'),
        ('accounts', '0022_user_organization'),
        ('activity', '0011_alter_activitycategory_managers_and_more'),
        ('calls', '0017_alter_call_managers_and_more'),
        ('chat', '0004_alter_chatchannel_managers_chatchannel_organization_and_more'),
        ('followups', '0007_alter_followup_managers_followup_organization_and_more'),
        ('leads', '0032_alter_leadimportbatch_options_and_more'),
        ('messaging', '0003_alter_automationrule_managers_and_more'),
        ('notifications', '0012_alter_notification_managers_and_more'),
        ('performance', '0005_alter_pointsentry_managers_pointsentry_organization_and_more'),
        ('quizzes', '0003_alter_quiz_managers_quiz_organization_and_more'),
        ('web', '0016_alter_auditevent_options_alter_customer_options_and_more'),
    ]

    operations = [
        migrations.RunPython(backfill_tenants_and_phone_identity, migrations.RunPython.noop),
    ]
