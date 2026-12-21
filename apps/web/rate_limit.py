"""
Shared Redis/cache-backed rate limiter & trusted proxy IP extraction for Django web & webhook views.
"""
import hashlib
import time

from django.conf import settings
from django.core.cache import cache


def trusted_client_ip(request) -> str:
    """
    Resolve the real client IP safely behind a fixed number of trusted reverse proxies
    (settings.REST_FRAMEWORK['NUM_PROXIES'], default 1 for Nginx).
    Prevents spoofing by picking the right-most untrusted hop instead of X-Forwarded-For[0].
    """
    num_proxies = int((getattr(settings, 'REST_FRAMEWORK', {}) or {}).get('NUM_PROXIES', 1) or 0)
    xff = (request.META.get('HTTP_X_FORWARDED_FOR') or '').strip()
    remote = (request.META.get('REMOTE_ADDR') or '').strip()
    if xff and num_proxies > 0:
        parts = [p.strip() for p in xff.split(',') if p.strip()]
        if parts:
            idx = max(0, len(parts) - num_proxies)
            return parts[idx]
    return remote or 'unknown'


def check_rate_limit(scope: str, ident: str, *, limit: int, window_seconds: int) -> tuple[bool, int]:
    """
    Fixed-window counter in Django's shared cache (Redis in prod, LocMem in dev/test).
    Returns (allowed: bool, retry_after_seconds: int).
    """
    if limit <= 0 or window_seconds <= 0:
        return True, 0
    now = int(time.time())
    bucket = now // window_seconds
    ident_hash = hashlib.sha256(str(ident or 'anon').encode('utf-8')).hexdigest()[:24]
    key = f"rl:{scope}:{bucket}:{ident_hash}"
    try:
        added = cache.add(key, 1, timeout=window_seconds + 5)
        if added:
            count = 1
        else:
            count = cache.incr(key)
    except Exception:
        # Never take down legitimate requests if cache backend is restarting
        return True, 0

    if count > limit:
        retry_after = max(1, (bucket + 1) * window_seconds - now)
        return False, retry_after
    return True, 0
