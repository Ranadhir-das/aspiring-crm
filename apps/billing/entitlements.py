"""Centralized SaaS plan catalog, entitlement checks, quota enforcement & manual activation services."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.tenants.models import Organization
from .models import BillingAuditLog, Plan, Subscription, SubscriptionInvoice, UsageCounter

FEATURE_LABELS = (
    ('messaging', 'Official WhatsApp Business & Email Campaigns'),
    ('quizzes', 'Employee Quizzes & Proctored Assessments'),
    ('ai_transcription', 'Call Recording Transcription & Lead Scoring'),
    ('desktop_tracker', 'Windows PC Work Tracker & Attendance'),
    ('location_tracking', 'Employee GPS Check-In & Route History'),
    ('vaani_ai_bot', 'Vaani Voice & Natural-Language Reporting'),
    ('api_webhooks', 'Website Lead API & Meta Webhooks'),
    ('custom_branding', 'Custom Subdomain & Branding'),
)

DEFAULT_PLANS = (
    {
        'code': 'starter',
        'name': 'Starter',
        'tagline': 'Essential telecalling CRM, call recordings & attendance for growing teams.',
        'monthly_price_inr': Decimal('2499.00'),
        'annual_price_inr': Decimal('24990.00'),
        'max_active_users': 10,
        'max_leads': 15000,
        'monthly_ai_minutes': 100,
        'max_storage_gb': 10,
        'is_public': True,
        'is_popular': False,
        'sort_order': 10,
        'features': {
            'messaging': False,
            'quizzes': False,
            'ai_transcription': True,
            'desktop_tracker': True,
            'location_tracking': True,
            'vaani_ai_bot': False,
            'api_webhooks': True,
            'custom_branding': False,
        },
    },
    {
        'code': 'growth',
        'name': 'Growth',
        'tagline': 'Full WhatsApp campaigns, AI call briefs, quizzes with AI proctoring & PC tracking.',
        'monthly_price_inr': Decimal('5999.00'),
        'annual_price_inr': Decimal('59990.00'),
        'max_active_users': 50,
        'max_leads': 100000,
        'monthly_ai_minutes': 1000,
        'max_storage_gb': 100,
        'is_public': True,
        'is_popular': True,
        'sort_order': 20,
        'features': {
            'messaging': True,
            'quizzes': True,
            'ai_transcription': True,
            'desktop_tracker': True,
            'location_tracking': True,
            'vaani_ai_bot': True,
            'api_webhooks': True,
            'custom_branding': True,
        },
    },
    {
        'code': 'business',
        'name': 'Business',
        'tagline': 'High-volume multi-branch teams with custom quotas, priority AI & dedicated support.',
        'monthly_price_inr': Decimal('14999.00'),
        'annual_price_inr': Decimal('149990.00'),
        'max_active_users': 250,
        'max_leads': 0,
        'monthly_ai_minutes': 5000,
        'max_storage_gb': 500,
        'is_public': True,
        'is_popular': False,
        'sort_order': 30,
        'features': {
            'messaging': True,
            'quizzes': True,
            'ai_transcription': True,
            'desktop_tracker': True,
            'location_tracking': True,
            'vaani_ai_bot': True,
            'api_webhooks': True,
            'custom_branding': True,
        },
    },
)


def seed_default_plans() -> dict[str, Plan]:
    """Idempotently ensure Starter, Growth & Business commercial plans exist."""
    plans = {}
    for spec in DEFAULT_PLANS:
        plan, _ = Plan.objects.get_or_create(
            code=spec['code'],
            defaults={k: v for k, v in spec.items() if k != 'code'},
        )
        plans[plan.code] = plan
    return plans


def ensure_subscription(org: Organization, *, plan_code: str = 'growth', trial_days: int = 14) -> Subscription:
    """Guarantee an Organization has an associated Subscription record."""
    existing = Subscription.objects.select_related('plan').filter(organization=org).first()
    if existing:
        return existing

    plans = seed_default_plans()
    target_code = 'business' if org.is_demo else (plan_code if plan_code in plans else 'starter')
    plan = plans[target_code]
    now = timezone.now()
    sub = Subscription.objects.create(
        organization=org,
        plan=plan,
        status=Subscription.Status.ACTIVE if org.is_demo else Subscription.Status.TRIAL,
        billing_cycle=Subscription.BillingCycle.MONTHLY,
        payment_mode=Subscription.PaymentMode.MANUAL,
        trial_ends_at=None if org.is_demo else (org.trial_ends_at or (now + timedelta(days=trial_days))),
        current_period_start=now,
        current_period_end=now + timedelta(days=365 if org.is_demo else trial_days),
    )
    return sub


def get_current_usage_counter(org: Organization) -> UsageCounter:
    month_start = timezone.localdate().replace(day=1)
    counter, _ = UsageCounter.objects.get_or_create(organization=org, month=month_start)
    return counter


def has_feature(org: Organization | None, feature_code: str) -> bool:
    if org is None:
        return True
    if org.is_demo:
        return True
    if org.is_suspended:
        return False
    sub = ensure_subscription(org)
    return sub.has_feature(feature_code)


def check_seat_limit(org: Organization | None, *, additional: int = 1) -> tuple[bool, int, int]:
    """Return `(allowed, current_active_seats, max_seats)` for an organization."""
    if org is None:
        return True, 0, 999999
    sub = ensure_subscription(org)
    User = get_user_model()
    current_active = User.objects.filter(organization=org, is_active=True, is_superuser=False).count()
    max_seats = sub.effective_seat_limit
    if org.is_demo:
        return True, current_active, max_seats
    return (current_active + additional) <= max_seats, current_active, max_seats


def check_ai_quota(org: Organization | None, *, minutes_needed: int = 1) -> tuple[bool, int, int]:
    if org is None:
        return True, 0, 999999
    sub = ensure_subscription(org)
    counter = get_current_usage_counter(org)
    limit = sub.effective_ai_minutes
    if org.is_demo:
        return True, counter.ai_minutes_used, limit
    return (counter.ai_minutes_used + minutes_needed) <= limit, counter.ai_minutes_used, limit


def record_ai_minutes(org: Organization | None, minutes: int) -> None:
    if org is None or minutes <= 0:
        return
    counter = get_current_usage_counter(org)
    UsageCounter.objects.filter(pk=counter.pk).update(ai_minutes_used=F('ai_minutes_used') + int(minutes))


def record_whatsapp_sent(org: Organization | None, count: int = 1) -> None:
    if org is None or count <= 0:
        return
    counter = get_current_usage_counter(org)
    UsageCounter.objects.filter(pk=counter.pk).update(whatsapp_messages_sent=F('whatsapp_messages_sent') + int(count))


def _next_invoice_number() -> str:
    year = timezone.localdate().year
    prefix = f'VN-{year}-'
    last = SubscriptionInvoice.objects.filter(invoice_number__startswith=prefix).order_by('-invoice_number').first()
    seq = 1
    if last:
        try:
            seq = int(last.invoice_number.split('-')[-1]) + 1
        except (ValueError, IndexError):
            seq = SubscriptionInvoice.objects.count() + 1
    return f'{prefix}{seq:04d}'


@transaction.atomic
def activate_subscription_manually(
    *,
    org: Organization,
    plan: Plan,
    actor,
    billing_cycle: str = Subscription.BillingCycle.MONTHLY,
    duration_days: int | None = None,
    payment_reference: str = '',
    subtotal_inr: Decimal | None = None,
    seat_limit_override: int | None = None,
    ai_minutes_override: int | None = None,
    note: str = '',
    issue_invoice: bool = True,
) -> tuple[Subscription, SubscriptionInvoice | None]:
    """Platform Super-Admin manual activation: activates plan, sets period, clears suspension & issues Paid GST Invoice."""
    now = timezone.now()
    sub = ensure_subscription(org)

    if duration_days is None:
        duration_days = 365 if billing_cycle == Subscription.BillingCycle.ANNUAL else 30

    if subtotal_inr is None:
        subtotal_inr = (
            plan.annual_price_inr
            if billing_cycle == Subscription.BillingCycle.ANNUAL
            else plan.monthly_price_inr
        )
    subtotal_inr = Decimal(str(subtotal_inr)).quantize(Decimal('0.01'))

    sub.plan = plan
    sub.status = Subscription.Status.ACTIVE
    sub.billing_cycle = billing_cycle
    sub.payment_mode = Subscription.PaymentMode.MANUAL
    sub.current_period_start = now
    sub.current_period_end = now + timedelta(days=int(duration_days))
    sub.grace_ends_at = sub.current_period_end + timedelta(days=7)
    sub.seat_limit_override = seat_limit_override or None
    sub.ai_minutes_override = ai_minutes_override if ai_minutes_override is not None else None
    sub.activated_by = actor
    if note:
        sub.notes = note
    sub.save()

    org.status = Organization.Status.ACTIVE
    org.is_active = True
    org.suspended_at = None
    org.suspension_reason = ''
    org.save(update_fields=['status', 'is_active', 'suspended_at', 'suspension_reason', 'updated_at'])

    invoice = None
    if issue_invoice and subtotal_inr > 0:
        gst_rate = Decimal('18.00')
        gst_amount = (subtotal_inr * gst_rate / Decimal('100')).quantize(Decimal('0.01'))
        total_inr = (subtotal_inr + gst_amount).quantize(Decimal('0.01'))
        invoice = SubscriptionInvoice.objects.create(
            invoice_number=_next_invoice_number(),
            organization=org,
            subscription=sub,
            plan_name_snapshot=plan.name,
            billing_cycle=billing_cycle,
            period_start=now.date(),
            period_end=sub.current_period_end.date(),
            subtotal_inr=subtotal_inr,
            gst_rate=gst_rate,
            gst_amount_inr=gst_amount,
            total_inr=total_inr,
            sac_code='998314',
            buyer_gstin=org.gstin or '',
            status=SubscriptionInvoice.Status.PAID,
            payment_mode='MANUAL_UPI_BANK',
            payment_reference=payment_reference[:120],
            paid_at=now,
            due_date=now.date(),
            notes=note,
            recorded_by=actor,
        )

    BillingAuditLog.objects.create(
        organization=org,
        actor=actor,
        action='PLAN_ACTIVATED',
        summary=f'Activated {plan.name} ({billing_cycle}, {duration_days}d)' + (f' — Ref: {payment_reference}' if payment_reference else ''),
        metadata={
            'plan': plan.code,
            'billing_cycle': billing_cycle,
            'duration_days': duration_days,
            'invoice_number': invoice.invoice_number if invoice else '',
            'total_inr': str(invoice.total_inr) if invoice else '0.00',
        },
    )
    return sub, invoice


@transaction.atomic
def extend_trial(org: Organization, days: int, actor, note: str = '') -> Subscription:
    now = timezone.now()
    sub = ensure_subscription(org)
    base = max(sub.trial_ends_at or now, now)
    new_end = base + timedelta(days=max(1, int(days)))
    sub.trial_ends_at = new_end
    sub.current_period_end = new_end
    if sub.status in {Subscription.Status.SUSPENDED, Subscription.Status.PAST_DUE}:
        sub.status = Subscription.Status.TRIAL
    sub.save(update_fields=['trial_ends_at', 'current_period_end', 'status', 'updated_at'])

    org.trial_ends_at = new_end
    if org.status in {Organization.Status.SUSPENDED, Organization.Status.PAST_DUE}:
        org.status = Organization.Status.TRIAL
        org.suspended_at = None
        org.suspension_reason = ''
    org.is_active = True
    org.save(update_fields=['trial_ends_at', 'status', 'suspended_at', 'suspension_reason', 'is_active', 'updated_at'])

    BillingAuditLog.objects.create(
        organization=org,
        actor=actor,
        action='TRIAL_EXTENDED',
        summary=f'Extended trial by +{days} days (until {new_end.date().isoformat()})',
        metadata={'days': days, 'note': note},
    )
    return sub


@transaction.atomic
def suspend_organization(org: Organization, actor, reason: str = 'Subscription expired / unpaid') -> Organization:
    now = timezone.now()
    sub = ensure_subscription(org)
    sub.status = Subscription.Status.SUSPENDED
    sub.save(update_fields=['status', 'updated_at'])

    org.status = Organization.Status.SUSPENDED
    org.suspended_at = now
    org.suspension_reason = (reason or 'Subscription inactive')[:255]
    org.save(update_fields=['status', 'suspended_at', 'suspension_reason', 'updated_at'])

    BillingAuditLog.objects.create(
        organization=org,
        actor=actor,
        action='ORG_SUSPENDED',
        summary=f'Suspended workspace: {org.suspension_reason}',
    )
    return org


@transaction.atomic
def reactivate_organization(org: Organization, actor, note: str = '') -> Organization:
    sub = ensure_subscription(org)
    target_status = Subscription.Status.ACTIVE if sub.current_period_end and sub.current_period_end > timezone.now() else Subscription.Status.TRIAL
    sub.status = target_status
    sub.save(update_fields=['status', 'updated_at'])

    org.status = Organization.Status.ACTIVE if target_status == Subscription.Status.ACTIVE else Organization.Status.TRIAL
    org.is_active = True
    org.suspended_at = None
    org.suspension_reason = ''
    org.save(update_fields=['status', 'is_active', 'suspended_at', 'suspension_reason', 'updated_at'])

    BillingAuditLog.objects.create(
        organization=org,
        actor=actor,
        action='ORG_REACTIVATED',
        summary=f'Reactivated workspace ({org.status})' + (f' — {note}' if note else ''),
    )
    return org


def get_org_subscription_summary(org: Organization) -> dict:
    sub = ensure_subscription(org)
    _, seats_used, seats_max = check_seat_limit(org, additional=0)
    _, ai_used, ai_max = check_ai_quota(org, minutes_needed=0)
    counter = get_current_usage_counter(org)
    features = [
        {'code': code, 'label': label, 'enabled': sub.has_feature(code)}
        for code, label in FEATURE_LABELS
    ]
    return {
        'organization': org,
        'subscription': sub,
        'plan': sub.plan,
        'seats_used': seats_used,
        'seats_max': seats_max,
        'seats_pct': min(100, int((seats_used / max(1, seats_max)) * 100)),
        'ai_used': ai_used,
        'ai_max': ai_max,
        'ai_pct': min(100, int((ai_used / max(1, ai_max)) * 100)),
        'whatsapp_sent': counter.whatsapp_messages_sent,
        'features': features,
    }
