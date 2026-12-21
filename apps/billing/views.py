"""SaaS Public Pricing, Self-Serve 14-Day Trial Signup, Tenant Billing & Platform Super-Admin Console."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Q
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.accounts.capabilities import is_management_user
from apps.accounts.models import User
from apps.tenants.context import resolve_organization_for_user
from apps.tenants.models import Organization, TenantMembership, normalize_workspace_slug
from apps.tenants.provisioning import provision_organization
from apps.web.rate_limit import check_rate_limit, trusted_client_ip

from .entitlements import (
    FEATURE_LABELS,
    activate_subscription_manually,
    ensure_subscription,
    extend_trial,
    get_org_subscription_summary,
    reactivate_organization,
    seed_default_plans,
    suspend_organization,
)
from .models import BillingAuditLog, Plan, PlanUpgradeRequest, Subscription, SubscriptionInvoice


def _require_platform_superuser(request):
    if not request.user.is_authenticated or not request.user.is_superuser:
        raise PermissionDenied('Platform Super-Admin access is restricted to Vaani platform operators.')


def _require_workspace_billing_access(request):
    if not request.user.is_authenticated:
        raise PermissionDenied('Sign in required.')
    if request.user.is_superuser:
        return True
    if is_management_user(request.user):
        return True
    org = getattr(request, 'organization', None) or resolve_organization_for_user(request.user)
    if org and TenantMembership.objects.filter(
        organization=org,
        user=request.user,
        role__in=[TenantMembership.Role.ORG_OWNER, TenantMembership.Role.ADMIN],
        is_active=True,
    ).exists():
        return True
    raise PermissionDenied('Only workspace administrators can manage subscription and billing.')


# ---------------------------------------------------------------------------
# 1. Public Commercial Pricing & Self-Serve 14-Day Free Trial Signup
# ---------------------------------------------------------------------------

def pricing_page(request):
    seed_default_plans()
    plans = list(Plan.objects.filter(is_public=True, is_active=True).order_by('sort_order', 'monthly_price_inr'))
    return render(request, 'billing/pricing.html', {
        'plans': plans,
        'feature_labels': FEATURE_LABELS,
        'saas_base_domain': getattr(settings, 'SAAS_BASE_DOMAIN', 'vaaniapp.co.in'),
        'page_title': 'Pricing & Plans — Vaani Commercial CRM SaaS',
    })


def workspace_signup_page(request):
    seed_default_plans()
    plans = list(Plan.objects.filter(is_public=True, is_active=True).order_by('sort_order', 'monthly_price_inr'))
    selected_plan = (request.GET.get('plan') or request.POST.get('plan_code') or 'growth').strip().lower()
    form_data = {
        'company_name': '',
        'slug': '',
        'industry_preset': Organization.IndustryPreset.EDUCATION,
        'plan_code': selected_plan,
        'owner_first_name': '',
        'owner_last_name': '',
        'owner_email': '',
        'phone': '',
    }
    errors = []

    if request.method == 'POST':
        # Honeypot & rate-limit protection against bot signups
        if (request.POST.get('website_url') or '').strip():
            return redirect('billing:pricing')

        ip = trusted_client_ip(request)
        allowed, retry_after = check_rate_limit('saas_signup', ip, limit=5, window_seconds=900)
        if not allowed:
            errors.append(f'Too many workspace signup attempts from your network. Please retry in {retry_after}s.')
        else:
            for k in form_data:
                form_data[k] = (request.POST.get(k) or '').strip()
            password = request.POST.get('password') or ''
            confirm_password = request.POST.get('confirm_password')
            if confirm_password is not None and password != confirm_password:
                errors.append('Passwords do not match.')
            elif len(password) < 8:
                errors.append('Password must be at least 8 characters long.')

            if not errors:
                try:
                    org, owner, _sub = provision_organization(
                        name=form_data['company_name'],
                        slug=form_data['slug'] or normalize_workspace_slug(form_data['company_name']),
                        owner_email=form_data['owner_email'],
                        owner_password=password,
                        owner_first_name=form_data['owner_first_name'],
                        owner_last_name=form_data['owner_last_name'],
                        phone=form_data['phone'],
                        industry_preset=form_data['industry_preset'],
                        plan_code=form_data['plan_code'] or 'growth',
                        trial_days=14,
                    )
                    login(request, owner, backend='django.contrib.auth.backends.ModelBackend')
                    messages.success(
                        request,
                        f"Welcome to Vaani! Your 14-day free trial workspace '{org.name}' ({org.subdomain_host}) is live.",
                    )
                    return redirect('/dashboard/')
                except ValidationError as exc:
                    if hasattr(exc, 'message_dict'):
                        for fld, msgs in exc.message_dict.items():
                            for m in msgs:
                                errors.append(f'{fld.replace("_", " ").title()}: {m}')
                    else:
                        errors.extend(exc.messages)

    return render(request, 'billing/signup.html', {
        'plans': plans,
        'industries': Organization.IndustryPreset.choices,
        'form_data': form_data,
        'errors': errors,
        'saas_base_domain': getattr(settings, 'SAAS_BASE_DOMAIN', 'vaaniapp.co.in'),
        'page_title': 'Start 14-Day Free Trial — Vaani CRM',
    })


# ---------------------------------------------------------------------------
# 2. Tenant Workspace Billing, Quotas, Manual Upgrade Request & GST Invoices
# ---------------------------------------------------------------------------

@login_required
def workspace_billing_dashboard(request):
    _require_workspace_billing_access(request)
    org = getattr(request, 'organization', None) or resolve_organization_for_user(request.user)
    summary = get_org_subscription_summary(org)
    plans = list(Plan.objects.filter(is_public=True, is_active=True).order_by('sort_order', 'monthly_price_inr'))
    invoices = list(SubscriptionInvoice.objects.filter(organization=org).order_by('-created_at')[:30])
    upgrade_requests = list(PlanUpgradeRequest.objects.filter(organization=org).select_related('requested_plan')[:15])
    audit_logs = list(BillingAuditLog.objects.filter(organization=org)[:15])

    return render(request, 'billing/workspace_billing.html', {
        'summary': summary,
        'org': org,
        'plans': plans,
        'invoices': invoices,
        'upgrade_requests': upgrade_requests,
        'audit_logs': audit_logs,
        'manual_payment_upi': getattr(settings, 'VAANI_BILLING_UPI', 'vaani.billing@upi'),
        'manual_payment_support_email': getattr(settings, 'VAANI_BILLING_SUPPORT_EMAIL', 'billing@vaaniapp.co.in'),
        'page_title': f'Subscription & Billing — {org.name}',
    })


@login_required
@require_POST
def submit_upgrade_request(request):
    _require_workspace_billing_access(request)
    org = getattr(request, 'organization', None) or resolve_organization_for_user(request.user)
    plan_code = (request.POST.get('plan_code') or '').strip().lower()
    billing_cycle = (request.POST.get('billing_cycle') or Subscription.BillingCycle.MONTHLY).strip().upper()
    if billing_cycle not in dict(Subscription.BillingCycle.choices):
        billing_cycle = Subscription.BillingCycle.MONTHLY

    plan = get_object_or_404(Plan, code=plan_code, is_active=True)
    raw_seats = (request.POST.get('requested_seats') or '').strip()
    requested_seats = int(raw_seats) if raw_seats.isdigit() and int(raw_seats) > 0 else None
    payment_ref = (request.POST.get('payment_reference') or '').strip()[:120]
    note = (request.POST.get('note') or '').strip()[:600]

    PlanUpgradeRequest.objects.create(
        organization=org,
        requested_by=request.user,
        requested_plan=plan,
        billing_cycle=billing_cycle,
        requested_seats=requested_seats,
        payment_reference=payment_ref,
        note=note,
    )
    BillingAuditLog.objects.create(
        organization=org,
        actor=request.user,
        action='UPGRADE_REQUESTED',
        summary=f'Requested manual activation for {plan.name} ({billing_cycle})' + (f' [Ref: {payment_ref}]' if payment_ref else ''),
    )
    messages.success(
        request,
        f'Upgrade request for {plan.name} ({billing_cycle}) submitted! Our team will verify and activate your plan shortly.',
    )
    return redirect('billing:workspace-billing')


@login_required
def invoice_detail_view(request, pk: int):
    _require_workspace_billing_access(request)
    org = getattr(request, 'organization', None) or resolve_organization_for_user(request.user)
    qs = SubscriptionInvoice.objects.select_related('organization', 'subscription')
    if not request.user.is_superuser:
        qs = qs.filter(organization=org)
    invoice = get_object_or_404(qs, pk=pk)
    cgst = (invoice.gst_amount_inr / Decimal('2')).quantize(Decimal('0.01'))
    sgst = (invoice.gst_amount_inr - cgst).quantize(Decimal('0.01'))
    return render(request, 'billing/gst_invoice.html', {
        'invoice': invoice,
        'cgst_inr': cgst,
        'sgst_inr': sgst,
        'seller_name': getattr(settings, 'VAANI_SELLER_NAME', 'Vaani Cloud CRM Technologies'),
        'seller_gstin': getattr(settings, 'VAANI_SELLER_GSTIN', '19AABCV0000A1Z5'),
        'seller_address': getattr(settings, 'VAANI_SELLER_ADDRESS', 'Salt Lake Sector V, Kolkata, West Bengal 700091, India'),
    })


# ---------------------------------------------------------------------------
# 3. Platform Super-Admin Console (/platform-admin/) — Strict is_superuser only
# ---------------------------------------------------------------------------

@login_required
def platform_admin_dashboard(request):
    _require_platform_superuser(request)
    seed_default_plans()

    q = (request.GET.get('q') or '').strip()
    status_filter = (request.GET.get('status') or '').strip().upper()

    orgs_qs = (
        Organization.objects.select_related('subscription__plan')
        .annotate(
            active_users_count=Count('users', filter=Q(users__is_active=True, users__is_superuser=False), distinct=True),
            leads_count=Count('leads', distinct=True),
        )
        .order_by('-created_at')
    )
    if q:
        orgs_qs = orgs_qs.filter(Q(name__icontains=q) | Q(slug__icontains=q) | Q(owner_email__icontains=q))
    if status_filter and status_filter in dict(Organization.Status.choices):
        orgs_qs = orgs_qs.filter(status=status_filter)

    all_orgs = list(orgs_qs)
    for org in all_orgs:
        if not hasattr(org, 'subscription'):
            ensure_subscription(org)

    all_subs = list(Subscription.objects.select_related('plan', 'organization'))
    mrr_inr = sum((s.effective_mrr_inr for s in all_subs if not s.organization.is_demo), Decimal('0.00'))

    kpis = {
        'total_orgs': Organization.objects.count(),
        'active_paying': Organization.objects.filter(status=Organization.Status.ACTIVE, is_demo=False).count(),
        'active_trials': Organization.objects.filter(status=Organization.Status.TRIAL).count(),
        'suspended': Organization.objects.filter(status=Organization.Status.SUSPENDED).count(),
        'total_seats': User.objects.filter(is_active=True, is_superuser=False).count(),
        'mrr_inr': mrr_inr,
        'pending_requests': PlanUpgradeRequest.objects.filter(status=PlanUpgradeRequest.Status.PENDING).count(),
    }

    pending_requests = list(
        PlanUpgradeRequest.objects.filter(status=PlanUpgradeRequest.Status.PENDING)
        .select_related('organization', 'requested_plan', 'requested_by')
        .order_by('created_at')[:25]
    )
    recent_audits = list(BillingAuditLog.objects.select_related('organization', 'actor')[:20])
    plans = list(Plan.objects.filter(is_active=True).order_by('sort_order', 'monthly_price_inr'))

    return render(request, 'billing/platform_admin.html', {
        'kpis': kpis,
        'orgs': all_orgs,
        'pending_requests': pending_requests,
        'recent_audits': recent_audits,
        'plans': plans,
        'industries': Organization.IndustryPreset.choices,
        'status_choices': Organization.Status.choices,
        'q': q,
        'status_filter': status_filter,
        'saas_base_domain': getattr(settings, 'SAAS_BASE_DOMAIN', 'vaaniapp.co.in'),
        'page_title': 'Vaani SaaS Platform Admin',
    })


@login_required
@require_POST
def platform_admin_create_org(request):
    _require_platform_superuser(request)
    try:
        org, owner, _sub = provision_organization(
            name=request.POST.get('company_name') or '',
            slug=request.POST.get('slug') or '',
            owner_email=request.POST.get('owner_email') or '',
            owner_password=request.POST.get('owner_password') or '',
            owner_first_name=request.POST.get('owner_first_name') or '',
            owner_last_name=request.POST.get('owner_last_name') or '',
            phone=request.POST.get('phone') or '',
            industry_preset=request.POST.get('industry_preset') or Organization.IndustryPreset.EDUCATION,
            plan_code=request.POST.get('plan_code') or 'growth',
            trial_days=int(request.POST.get('trial_days') or 14),
        )
        messages.success(
            request,
            f"Provisioned tenant '{org.name}' ({org.subdomain_host}) with owner username '{owner.username}'.",
        )
        return redirect('billing:platform-org-detail', org_id=org.pk)
    except (ValidationError, ValueError) as exc:
        messages.error(request, f'Could not create tenant: {exc}')
        return redirect('billing:platform-admin')


@login_required
def platform_admin_org_detail(request, org_id):
    _require_platform_superuser(request)
    org = get_object_or_404(Organization, pk=org_id)
    summary = get_org_subscription_summary(org)
    plans = list(Plan.objects.filter(is_active=True).order_by('sort_order', 'monthly_price_inr'))
    invoices = list(SubscriptionInvoice.objects.filter(organization=org).order_by('-created_at')[:30])
    upgrade_requests = list(PlanUpgradeRequest.objects.filter(organization=org).select_related('requested_plan')[:20])
    audit_logs = list(BillingAuditLog.objects.filter(organization=org).select_related('actor')[:30])
    org_users = list(User.objects.filter(organization=org).order_by('-is_active', 'role', 'username')[:100])

    return render(request, 'billing/platform_org_detail.html', {
        'org': org,
        'summary': summary,
        'plans': plans,
        'invoices': invoices,
        'upgrade_requests': upgrade_requests,
        'audit_logs': audit_logs,
        'org_users': org_users,
        'page_title': f'Tenant Inspector — {org.name}',
    })


@login_required
@require_POST
def platform_admin_activate_plan(request, org_id):
    _require_platform_superuser(request)
    org = get_object_or_404(Organization, pk=org_id)
    plan = get_object_or_404(Plan, code=(request.POST.get('plan_code') or '').strip())
    cycle = (request.POST.get('billing_cycle') or Subscription.BillingCycle.MONTHLY).strip().upper()
    duration_raw = (request.POST.get('duration_days') or '').strip()
    duration_days = int(duration_raw) if duration_raw.isdigit() and int(duration_raw) > 0 else None

    seat_raw = (request.POST.get('seat_limit_override') or '').strip()
    seat_override = int(seat_raw) if seat_raw.isdigit() and int(seat_raw) > 0 else None
    ai_raw = (request.POST.get('ai_minutes_override') or '').strip()
    ai_override = int(ai_raw) if ai_raw.isdigit() else None

    subtotal_raw = (request.POST.get('subtotal_inr') or '').strip()
    subtotal_inr = None
    if subtotal_raw:
        try:
            subtotal_inr = Decimal(subtotal_raw)
        except InvalidOperation:
            subtotal_inr = None

    payment_ref = (request.POST.get('payment_reference') or '').strip()
    note = (request.POST.get('note') or '').strip()
    issue_inv = request.POST.get('issue_invoice', 'on') in {'on', 'true', '1', 'yes'}

    _sub, inv = activate_subscription_manually(
        org=org,
        plan=plan,
        actor=request.user,
        billing_cycle=cycle,
        duration_days=duration_days,
        payment_reference=payment_ref,
        subtotal_inr=subtotal_inr,
        seat_limit_override=seat_override,
        ai_minutes_override=ai_override,
        note=note,
        issue_invoice=issue_inv,
    )
    inv_msg = f' & issued GST invoice {inv.invoice_number} (₹{inv.total_inr})' if inv else ''
    messages.success(request, f"Activated {plan.name} ({cycle}) for '{org.name}'{inv_msg}.")
    return redirect('billing:platform-org-detail', org_id=org.pk)


@login_required
@require_POST
def platform_admin_extend_trial(request, org_id):
    _require_platform_superuser(request)
    org = get_object_or_404(Organization, pk=org_id)
    days = int(request.POST.get('days') or 14)
    note = (request.POST.get('note') or '').strip()
    extend_trial(org, max(1, min(days, 365)), request.user, note=note)
    messages.success(request, f"Extended trial for '{org.name}' by +{days} days.")
    return redirect('billing:platform-org-detail', org_id=org.pk)


@login_required
@require_POST
def platform_admin_toggle_status(request, org_id):
    _require_platform_superuser(request)
    org = get_object_or_404(Organization, pk=org_id)
    action = (request.POST.get('action') or '').strip().lower()
    reason = (request.POST.get('reason') or '').strip()
    if action == 'suspend':
        suspend_organization(org, request.user, reason=reason or 'Suspended by Platform Admin')
        messages.warning(request, f"Suspended workspace '{org.name}'.")
    elif action == 'reactivate':
        reactivate_organization(org, request.user, note=reason)
        messages.success(request, f"Reactivated workspace '{org.name}'.")
    return redirect('billing:platform-org-detail', org_id=org.pk)


@login_required
@require_POST
def platform_admin_review_upgrade_request(request, req_id: int):
    _require_platform_superuser(request)
    req = get_object_or_404(PlanUpgradeRequest.objects.select_related('organization', 'requested_plan'), pk=req_id)
    decision = (request.POST.get('decision') or '').strip().lower()
    note = (request.POST.get('review_note') or '').strip()

    from django.utils import timezone

    if decision == 'approve':
        _sub, inv = activate_subscription_manually(
            org=req.organization,
            plan=req.requested_plan,
            actor=request.user,
            billing_cycle=req.billing_cycle,
            payment_reference=req.payment_reference,
            seat_limit_override=req.requested_seats,
            note=note or f'Approved upgrade request #{req.pk}',
        )
        req.status = PlanUpgradeRequest.Status.APPROVED
        req.reviewed_by = request.user
        req.reviewed_at = timezone.now()
        req.review_note = note
        req.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'review_note'])
        messages.success(
            request,
            f"Approved upgrade for '{req.organization.name}' -> {req.requested_plan.name}"
            + (f' (Invoice {inv.invoice_number})' if inv else ''),
        )
    elif decision == 'reject':
        req.status = PlanUpgradeRequest.Status.REJECTED
        req.reviewed_by = request.user
        req.reviewed_at = timezone.now()
        req.review_note = note
        req.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'review_note'])
        BillingAuditLog.objects.create(
            organization=req.organization,
            actor=request.user,
            action='UPGRADE_REJECTED',
            summary=f'Rejected upgrade request #{req.pk} ({req.requested_plan.name})',
            metadata={'note': note},
        )
        messages.info(request, f"Rejected upgrade request for '{req.organization.name}'.")

    return redirect('billing:platform-admin')
