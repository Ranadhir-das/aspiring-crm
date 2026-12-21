import re

from .models import Lead


def normalize_phone(phone: str) -> str:
    """
    Normalize a phone number for duplicate detection.

    Keeps digits only and removes spaces, brackets,
    hyphens, and other formatting characters.
    """
    if not phone:
        return ""

    phone = str(phone).strip()
    return re.sub(r"\D", "", phone)


def mask_phone(phone: str) -> str:
    """
    Mask a phone number for privacy-safe logging and public displays.

    Preserves first 3 and last 2 characters (e.g. 9876543210 -> 987*****10).
    """
    if not phone:
        return ""
    p = str(phone).strip()
    if len(p) <= 4:
        return "*" * len(p)
    return p[:3] + "*" * (len(p) - 5) + p[-2:]


def find_duplicate_lead(phone: str, organization=None):
    """
    Find existing Lead by indexed `phone_identity` and equivalent normalized variants
    (supporting India, landlines, and Bangladesh numbers) scoped to the active organization.
    Eliminates full-table `.iterator()` scans for SaaS scalability.
    """
    if not phone:
        return None

    from apps.calls.phone import phone_identity as _compute_phone_identity
    from apps.tenants.context import get_current_organization
    from .phone_normalization import get_phone_lookup_variants

    org = organization or get_current_organization()
    qs = Lead.objects.filter(organization=org) if org is not None else Lead.objects.all()

    ident = _compute_phone_identity(phone)
    if ident:
        hit = qs.filter(phone_identity=ident).order_by('pk').first()
        if hit:
            return hit

    variants = get_phone_lookup_variants(phone)
    if variants:
        direct = qs.filter(phone__in=variants).order_by('pk').first()
        if direct:
            return direct

    normalized = normalize_phone(phone)
    if not normalized:
        return None

    return qs.filter(phone=normalized).order_by('pk').first()
