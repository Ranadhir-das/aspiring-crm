"""Multi-tenant request resolution, anti-spoofing validation, and workspace suspension guard."""
from __future__ import annotations

from django.conf import settings
from django.http import HttpResponse, JsonResponse

from .context import (
    get_default_organization,
    reset_current_organization,
    resolve_organization_for_user,
    set_current_organization,
)
from .models import Organization, TenantMembership
from .scoping import apply_postgres_rls_context

# Paths always reachable even when an organization is SUSPENDED (so owners can pay, log out, or use public routes)
SUSPENSION_EXEMPT_PREFIXES = (
    '/billing/',
    '/platform-admin/',
    '/pricing/',
    '/signup/',
    '/login/',
    '/logout/',
    '/static/',
    '/media/',
    '/errors/',
    '/api/v1/public/',
    '/admin/',
)

# Hosts that represent the central SaaS portal / local dev rather than a customer subdomain
CENTRAL_SUBDOMAINS = frozenset({'', 'www', 'app', 'localhost', '127'})


def _extract_subdomain_slug(host: str) -> str:
    clean = (host or '').split(':', 1)[0].strip().lower()
    if not clean or clean in {'localhost', 'testserver'} or clean.replace('.', '').isdigit():
        return ''
    base_domain = (getattr(settings, 'SAAS_BASE_DOMAIN', 'vaaniapp.co.in') or 'vaaniapp.co.in').lower()
    if clean == base_domain or clean == f'www.{base_domain}':
        return ''
    suffix = f'.{base_domain}'
    if clean.endswith(suffix):
        sub = clean[:-len(suffix)]
        if '.' not in sub and sub not in CENTRAL_SUBDOMAINS:
            return sub
    return ''


def _user_belongs_to_org(user, org: Organization) -> bool:
    if not user or not getattr(user, 'is_authenticated', False):
        return True
    if getattr(user, 'is_superuser', False):
        return True
    if getattr(user, 'organization_id', None) == org.pk:
        return True
    return TenantMembership.objects.filter(
        user=user, organization=org, is_active=True
    ).exists()


def _is_api_path(path: str) -> bool:
    return path.startswith('/api/')


class OrganizationMiddleware:
    """Resolve `request.organization` per request with strict anti-spoofing & suspension guards."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path or '/'
        user = getattr(request, 'user', None)

        # Platform Super-Admin & Django Admin operate across all tenants without org scoping
        if path.startswith(('/platform-admin/', '/admin/')) and user is not None and getattr(user, 'is_superuser', False):
            request.organization = None
            token = set_current_organization(None)
            apply_postgres_rls_context(None)
            try:
                return self.get_response(request)
            finally:
                reset_current_organization(token)

        host = request.get_host() if hasattr(request, 'get_host') else ''
        header_slug = (
            request.META.get('HTTP_X_WORKSPACE_SLUG')
            or request.META.get('HTTP_X_ORGANIZATION_SLUG')
            or ''
        ).strip().lower()
        sub_slug = _extract_subdomain_slug(host)

        org = None
        explicit_slug = header_slug or sub_slug

        if explicit_slug:
            org = Organization.objects.filter(slug=explicit_slug).first()
            if org is None:
                if _is_api_path(path):
                    return JsonResponse(
                        {'detail': f"Workspace '{explicit_slug}' was not found.", 'code': 'WORKSPACE_NOT_FOUND'},
                        status=404,
                    )
                if not any(path.startswith(p) for p in ('/static/', '/media/', '/pricing/', '/signup/', '/platform-admin/')):
                    return HttpResponse(
                        f"<h1>Workspace Not Found</h1><p>No active Vaani workspace exists for <strong>{explicit_slug}</strong>.</p>"
                        f"<p><a href='/pricing/'>Start a 14-day free trial</a></p>",
                        status=404,
                    )
        elif getattr(settings, 'DEMO_MODE', False):
            org = get_default_organization(create=True)

        # Resolve authenticated user's organization if no subdomain/header was given
        user = getattr(request, 'user', None)
        if org is None and user is not None and getattr(user, 'is_authenticated', False):
            org = resolve_organization_for_user(user)
        if org is None:
            org = get_default_organization(create=True)

        # Anti-spoofing guard: authenticated non-superusers cannot access another tenant's subdomain/header
        if (
            org is not None
            and explicit_slug
            and user is not None
            and getattr(user, 'is_authenticated', False)
            and not _user_belongs_to_org(user, org)
        ):
            if _is_api_path(path):
                return JsonResponse(
                    {'detail': 'You do not have access to this workspace.', 'code': 'CROSS_TENANT_FORBIDDEN'},
                    status=403,
                )
            if not any(path.startswith(p) for p in ('/logout/', '/login/', '/pricing/', '/signup/', '/platform-admin/')):
                return HttpResponse(
                    '<h1>403 — Workspace Access Denied</h1><p>Your account does not belong to this workspace.</p>',
                    status=403,
                )

        # Workspace suspension guard (allow billing, login/logout, platform admin & public pages)
        if (
            org is not None
            and org.is_suspended
            and not any(path.startswith(p) for p in SUSPENSION_EXEMPT_PREFIXES)
            and not (user is not None and getattr(user, 'is_superuser', False))
        ):
            if _is_api_path(path):
                return JsonResponse(
                    {
                        'detail': 'This workspace is currently suspended. Please contact your administrator or complete billing renewal.',
                        'code': 'WORKSPACE_SUSPENDED',
                        'workspace': org.slug,
                    },
                    status=402,
                )
            return HttpResponse(
                '<!doctype html><html><head><meta charset="utf-8"><title>Workspace Suspended · Vaani</title>'
                '<style>body{font-family:system-ui,sans-serif;background:#f8fafc;color:#0f172a;display:grid;place-items:center;min-height:100vh;margin:0;padding:1.5rem}'
                '.card{max-width:480px;background:#fff;border:1px solid #e2e8f0;border-radius:16px;padding:2rem;box-shadow:0 12px 30px rgba(15,23,42,.08)}'
                'a.btn{display:inline-block;margin-top:1rem;background:#2563eb;color:#fff;padding:.7rem 1.2rem;border-radius:10px;text-decoration:none;font-weight:600}</style>'
                f'</head><body><div class="card"><h1>Workspace Paused</h1>'
                f'<p><strong>{org.name}</strong> is currently suspended ({org.suspension_reason or "subscription inactive"}).</p>'
                f'<p>Your data is safe. Workspace administrators can review invoices and submit a renewal request to reactivate immediately.</p>'
                f'<a class="btn" href="/billing/">Go to Billing &amp; Renewal</a> &nbsp; <a href="/logout/">Sign out</a>'
                '</div></body></html>',
                status=402,
            )

        is_authenticated = bool(user is not None and getattr(user, 'is_authenticated', False))
        # On the central SaaS portal (no subdomain/header and not DEMO_MODE), anonymous requests
        # (pricing, self-serve signup, login, public API-key lead intake, webhooks) must not be
        # prematurely locked to the 'default' workspace before credentials or API keys resolve the tenant.
        scope_org = org if (explicit_slug or is_authenticated or getattr(settings, 'DEMO_MODE', False)) else None

        request.organization = org
        token = set_current_organization(scope_org)
        apply_postgres_rls_context(scope_org)
        try:
            response = self.get_response(request)
            if scope_org is not None:
                response['X-Vaani-Workspace'] = scope_org.slug
            return response
        finally:
            apply_postgres_rls_context(None)
            reset_current_organization(token)
