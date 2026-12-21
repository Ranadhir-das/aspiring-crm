"""Thread- and async-safe tenant context management, cache prefixing, and WebSocket scoping."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Optional

from django.conf import settings

if TYPE_CHECKING:
    from .models import Organization

_current_org: ContextVar[Optional['Organization']] = ContextVar('vaani_current_org', default=None)


def get_current_organization() -> Optional['Organization']:
    return _current_org.get()


def set_current_organization(org: Optional['Organization']):
    return _current_org.set(org)


def reset_current_organization(token) -> None:
    _current_org.reset(token)


@contextmanager
def organization_scope(org: Optional['Organization']):
    from .scoping import apply_postgres_rls_context

    prev_org = _current_org.get()
    token = _current_org.set(org)
    apply_postgres_rls_context(org)
    try:
        yield org
    finally:
        _current_org.reset(token)
        apply_postgres_rls_context(prev_org)


def get_default_organization(create: bool = True) -> Optional['Organization']:
    """Return the active deployment's default organization (creating it lazily if needed)."""
    from .models import Organization

    slug = 'demo' if getattr(settings, 'DEMO_MODE', False) else 'default'
    org = Organization.objects.filter(slug=slug).first()
    if org or not create:
        return org

    name = 'Vaani Demo Organization' if slug == 'demo' else 'Vaani Default Workspace'
    org, _ = Organization.objects.get_or_create(
        slug=slug,
        defaults={
            'name': name,
            'is_demo': slug == 'demo',
            'status': Organization.Status.ACTIVE,
            'is_active': True,
        },
    )
    return org


def resolve_organization_for_user(user) -> Optional['Organization']:
    """Resolve the effective organization for an authenticated user."""
    if not user or not getattr(user, 'is_authenticated', False):
        return None
    org = getattr(user, 'organization', None)
    if org is not None:
        return org
    from .models import TenantMembership

    membership = (
        TenantMembership.objects.select_related('organization')
        .filter(user=user, is_active=True, organization__is_active=True)
        .order_by('-is_default', 'joined_at')
        .first()
    )
    if membership:
        return membership.organization
    return get_default_organization(create=True)


def tenant_cache_key(key: str, org=None) -> str:
    """Prefix a Redis/cache key with the active organization ID to prevent cross-tenant leaks."""
    target = org or get_current_organization()
    org_part = str(target.pk) if target is not None else 'global'
    return f'org:{org_part}:{key}'


def tenant_ws_group(group_name: str, org=None) -> str:
    """Prefix a Django Channels WebSocket group name with the active organization ID."""
    target = org or get_current_organization()
    if target is None:
        return group_name
    short_id = str(target.pk).replace('-', '')[:16]
    return f'org_{short_id}_{group_name}'
