"""Tenant scoping helpers, auto-assignment mixin, and PostgreSQL RLS session binding."""
from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.db import connection, models

from .context import get_current_organization, get_default_organization

# Ordered list of parent attribute names to inspect when auto-resolving organization_id on save()
_PARENT_ORG_ATTRS = (
    'lead',
    'call',
    'caller',
    'employee',
    'user',
    'assigned_caller',
    'created_by',
    'recorded_by',
    'submitted_by',
    'sender',
    'recipient',
    'campaign',
    'channel',
    'quiz',
    'project',
    'customer',
    'invoice',
    'device',
    'work_session',
    'actor',
)


def extract_organization(org_or_request):
    """Accept an Organization, HttpRequest, User, or None and return the Organization."""
    if org_or_request is None:
        return get_current_organization() or get_default_organization(create=False)
    from .models import Organization

    if isinstance(org_or_request, Organization):
        return org_or_request
    # HttpRequest
    org = getattr(org_or_request, 'organization', None)
    if org is not None:
        return org
    user = getattr(org_or_request, 'user', None)
    if user is not None and getattr(user, 'organization', None) is not None:
        return user.organization
    return get_current_organization() or get_default_organization(create=False)


def resolve_org_id_for_instance(instance):
    """Resolve organization_id from parent FKs, current request context, or default org."""
    if getattr(instance, 'organization_id', None):
        return instance.organization_id

    for attr in _PARENT_ORG_ATTRS:
        fk_id_name = f'{attr}_id'
        if getattr(instance, fk_id_name, None) is not None:
            try:
                parent = getattr(instance, attr, None)
                parent_org_id = getattr(parent, 'organization_id', None)
                if parent_org_id:
                    return parent_org_id
            except Exception:
                continue

    ctx_org = get_current_organization()
    if ctx_org is not None:
        return ctx_org.pk

    default_org = get_default_organization(create=True)
    return default_org.pk if default_org is not None else None


class TenantScopedManager(models.Manager):
    """Automatic organization-scoped default manager when a tenant request context is active."""

    def get_queryset(self):
        qs = super().get_queryset()
        org = get_current_organization()
        if org is not None:
            return qs.filter(organization_id=org.pk)
        return qs


class TenantScopedModelMixin(models.Model):
    """Abstract mixin providing automatic tenant-scoped `.objects`, unscoped `.all_objects`,
    and transparent `organization` assignment on `save()`.
    """

    objects = TenantScopedManager()
    all_objects = models.Manager()

    class Meta:
        abstract = True
        base_manager_name = 'all_objects'
        default_manager_name = 'objects'

    def ensure_organization(self):
        if getattr(self, 'organization_id', None) is None:
            org_id = resolve_org_id_for_instance(self)
            if org_id is not None:
                self.organization_id = org_id

    def save(self, *args, **kwargs):
        self.ensure_organization()
        super().save(*args, **kwargs)


def org_qs(queryset, org_or_request):
    """Strictly scope any Django QuerySet to the target organization."""
    org = extract_organization(org_or_request)
    if org is None:
        return queryset.none()

    model = queryset.model
    field_names = {f.name for f in model._meta.concrete_fields}
    if 'organization' in field_names:
        return queryset.filter(organization_id=org.pk)

    # Indirect ownership via parent FK for child tables (CallRecording, QuizAttempt, ChatMessage, etc.)
    for rel in ('lead', 'call', 'quiz', 'channel', 'project', 'employee', 'caller', 'user', 'invoice', 'campaign'):
        if rel in field_names:
            rel_field = model._meta.get_field(rel)
            rel_model = getattr(rel_field, 'related_model', None)
            if rel_model and any(f.name == 'organization' for f in rel_model._meta.concrete_fields):
                return queryset.filter(**{f'{rel}__organization_id': org.pk})

    return queryset


def assert_same_org(obj, org_or_request, *, message: str = 'Resource does not belong to your workspace.'):
    """Raise PermissionDenied if `obj` belongs to a different organization."""
    org = extract_organization(org_or_request)
    if org is None:
        raise PermissionDenied(message)
    obj_org_id = getattr(obj, 'organization_id', None)
    if obj_org_id is None:
        for rel in ('lead', 'call', 'quiz', 'channel', 'project', 'employee', 'caller', 'user'):
            parent = getattr(obj, rel, None)
            if parent is not None and getattr(parent, 'organization_id', None) is not None:
                obj_org_id = parent.organization_id
                break
    if obj_org_id is not None and str(obj_org_id) != str(org.pk):
        raise PermissionDenied(message)


def apply_postgres_rls_context(org, *, force: bool = False) -> None:
    """Bind PostgreSQL session variable `app.current_org_id` for RLS defense-in-depth."""
    from django.conf import settings

    if not force and not getattr(settings, 'TENANT_POSTGRES_RLS_ENABLED', False):
        return
    if connection.vendor != 'postgresql':
        return
    org_val = str(org.pk) if org is not None else ''
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('app.current_org_id', %s, false)", [org_val])
    except Exception:
        # Safe no-op during pre-migration startup or broken aborted transactions
        pass
