"""SaaS Subscription Plans, Manual/Gateway Subscriptions, GST Invoices, Upgrade Requests & Usage Metering."""
from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone


class Plan(models.Model):
    """Commercial SaaS plan tier (Starter, Growth, Business, Enterprise)."""

    code = models.SlugField(max_length=32, unique=True)
    name = models.CharField(max_length=80)
    tagline = models.CharField(max_length=180, blank=True)
    monthly_price_inr = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal('0.00'), validators=[MinValueValidator(0)],
    )
    annual_price_inr = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal('0.00'), validators=[MinValueValidator(0)],
    )
    max_active_users = models.PositiveIntegerField(default=10)
    max_leads = models.PositiveIntegerField(default=10000, help_text='0 = unlimited')
    monthly_ai_minutes = models.PositiveIntegerField(default=100)
    max_storage_gb = models.PositiveIntegerField(default=10)

    # Feature entitlements JSON (e.g. messaging, quizzes, ai_transcription, desktop_tracker, location_tracking, vaani_ai_bot)
    features = models.JSONField(default=dict, blank=True)
    is_public = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    is_popular = models.BooleanField(default=False)
    sort_order = models.PositiveSmallIntegerField(default=10)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['sort_order', 'monthly_price_inr']

    def has_feature(self, code: str) -> bool:
        if not isinstance(self.features, dict):
            return False
        return bool(self.features.get(code, False))

    def __str__(self):
        return f'{self.name} (₹{self.monthly_price_inr}/mo)'


class Subscription(models.Model):
    """Active commercial subscription bound 1:1 to a tenant Organization."""

    class Status(models.TextChoices):
        TRIAL = 'TRIAL', 'Free Trial'
        ACTIVE = 'ACTIVE', 'Active'
        PAST_DUE = 'PAST_DUE', 'Past Due'
        SUSPENDED = 'SUSPENDED', 'Suspended'
        CANCELLED = 'CANCELLED', 'Cancelled'

    class BillingCycle(models.TextChoices):
        MONTHLY = 'MONTHLY', 'Monthly'
        ANNUAL = 'ANNUAL', 'Annual'
        CUSTOM = 'CUSTOM', 'Custom'

    class PaymentMode(models.TextChoices):
        MANUAL = 'MANUAL', 'Manual / Bank / UPI Activation'
        RAZORPAY = 'RAZORPAY', 'Razorpay Subscription'
        STRIPE = 'STRIPE', 'Stripe Subscription'

    organization = models.OneToOneField(
        'tenants.Organization',
        on_delete=models.CASCADE,
        related_name='subscription',
    )
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name='subscriptions')
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.TRIAL, db_index=True)
    billing_cycle = models.CharField(max_length=16, choices=BillingCycle.choices, default=BillingCycle.MONTHLY)
    payment_mode = models.CharField(max_length=16, choices=PaymentMode.choices, default=PaymentMode.MANUAL)

    # Custom per-tenant overrides granted by Platform Super-Admin
    seat_limit_override = models.PositiveIntegerField(null=True, blank=True)
    ai_minutes_override = models.PositiveIntegerField(null=True, blank=True)
    storage_gb_override = models.PositiveIntegerField(null=True, blank=True)
    feature_overrides = models.JSONField(default=dict, blank=True)

    # Lifecycle timestamps
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    current_period_start = models.DateTimeField(null=True, blank=True)
    current_period_end = models.DateTimeField(null=True, blank=True)
    grace_ends_at = models.DateTimeField(null=True, blank=True)

    # Ready for Razorpay / Stripe automated checkout in a later phase
    external_customer_id = models.CharField(max_length=120, blank=True)
    external_subscription_id = models.CharField(max_length=120, blank=True)

    activated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def effective_seat_limit(self) -> int:
        return int(self.seat_limit_override or self.plan.max_active_users)

    @property
    def effective_ai_minutes(self) -> int:
        return int(self.ai_minutes_override if self.ai_minutes_override is not None else self.plan.monthly_ai_minutes)

    @property
    def effective_storage_gb(self) -> int:
        return int(self.storage_gb_override if self.storage_gb_override is not None else self.plan.max_storage_gb)

    @property
    def effective_mrr_inr(self) -> Decimal:
        if self.status != self.Status.ACTIVE:
            return Decimal('0.00')
        if self.billing_cycle == self.BillingCycle.ANNUAL and self.plan.annual_price_inr > 0:
            return (self.plan.annual_price_inr / Decimal('12')).quantize(Decimal('0.01'))
        return self.plan.monthly_price_inr

    def has_feature(self, code: str) -> bool:
        if self.organization.is_demo:
            return True
        if isinstance(self.feature_overrides, dict) and code in self.feature_overrides:
            return bool(self.feature_overrides[code])
        return self.plan.has_feature(code)

    def __str__(self):
        return f'{self.organization.slug} — {self.plan.name} ({self.status})'


class SubscriptionInvoice(models.Model):
    """GST-compliant SaaS subscription tax invoice (SAC 998314)."""

    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        ISSUED = 'ISSUED', 'Issued (Unpaid)'
        PAID = 'PAID', 'Paid'
        VOID = 'VOID', 'Void'

    invoice_number = models.CharField(max_length=40, unique=True, db_index=True)
    organization = models.ForeignKey(
        'tenants.Organization', on_delete=models.PROTECT, related_name='subscription_invoices',
    )
    subscription = models.ForeignKey(
        Subscription, on_delete=models.SET_NULL, null=True, blank=True, related_name='invoices',
    )
    plan_name_snapshot = models.CharField(max_length=80)
    billing_cycle = models.CharField(max_length=16, default='MONTHLY')
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)

    subtotal_inr = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(0)])
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('18.00'))
    gst_amount_inr = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    total_inr = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(0)])
    sac_code = models.CharField(max_length=16, default='998314')
    buyer_gstin = models.CharField(max_length=20, blank=True)

    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PAID, db_index=True)
    payment_mode = models.CharField(max_length=24, default='MANUAL_UPI_BANK')
    payment_reference = models.CharField(max_length=120, blank=True, help_text='UPI / NEFT / IMPS UTR or Razorpay Payment ID')
    paid_at = models.DateTimeField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)

    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'{self.invoice_number} ({self.organization.slug} — ₹{self.total_inr})'


class PlanUpgradeRequest(models.Model):
    """Manual plan activation / upgrade / renewal request submitted by a tenant owner."""

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending Verification'
        APPROVED = 'APPROVED', 'Approved & Activated'
        REJECTED = 'REJECTED', 'Rejected'

    organization = models.ForeignKey(
        'tenants.Organization', on_delete=models.CASCADE, related_name='upgrade_requests',
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    requested_plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name='+')
    billing_cycle = models.CharField(
        max_length=16, choices=Subscription.BillingCycle.choices, default=Subscription.BillingCycle.MONTHLY,
    )
    requested_seats = models.PositiveIntegerField(null=True, blank=True)
    payment_reference = models.CharField(max_length=120, blank=True, help_text='Optional UPI/NEFT UTR reference')
    note = models.TextField(blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.organization.slug} -> {self.requested_plan.code} ({self.status})'


class UsageCounter(models.Model):
    """Monthly metered usage per organization for AI minutes, WhatsApp messages & storage."""

    organization = models.ForeignKey(
        'tenants.Organization', on_delete=models.CASCADE, related_name='usage_counters',
    )
    month = models.DateField(help_text='First day of the calendar month (YYYY-MM-01)')
    ai_minutes_used = models.PositiveIntegerField(default=0)
    whatsapp_messages_sent = models.PositiveIntegerField(default=0)
    storage_bytes_used = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['organization', 'month'], name='unique_org_usage_month'),
        ]
        ordering = ['-month']

    def __str__(self):
        return f'{self.organization.slug} {self.month:%Y-%m}: {self.ai_minutes_used} AI mins'


class BillingAuditLog(models.Model):
    """Immutable audit log of commercial plan changes, activations, suspensions & invoices."""

    organization = models.ForeignKey(
        'tenants.Organization', on_delete=models.CASCADE, related_name='billing_audit_logs',
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    action = models.CharField(max_length=40, db_index=True)
    summary = models.CharField(max_length=300)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'[{self.action}] {self.organization.slug}: {self.summary}'
