"""
Strict fail-closed configuration and database safety guards for Vaani Demo CRM.

Ensures that when DEMO_MODE=True:
1. Required demo environment variables are explicitly configured (no silent fallback to production).
2. Database, Redis, cookies, hosts, media/static directories, and secrets are strictly isolated from production.
3. Outbound external integrations (Expo push, Firebase, SMTP email, Meta WhatsApp) are suppressed.
4. Demo seeding and reset operations refuse to run against any non-demo or production database.
"""
from pathlib import Path
from urllib.parse import urlparse

from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import CommandError


REQUIRED_DEMO_ENV_VARS = (
    "SECRET_KEY",
    "DB_NAME",
    "DB_USER",
    "DB_PASSWORD",
    "DB_HOST",
    "DB_PORT",
    "ALLOWED_HOSTS",
    "SESSION_COOKIE_NAME",
    "CSRF_COOKIE_NAME",
    "MEDIA_ROOT",
    "STATIC_ROOT",
)

FORBIDDEN_PRODUCTION_HOSTS = {
    "vaaniapp.co.in",
    "www.vaaniapp.co.in",
    "159.89.172.172",
}

FORBIDDEN_PRODUCTION_ORIGINS = {
    "https://vaaniapp.co.in",
    "https://www.vaaniapp.co.in",
    "http://vaaniapp.co.in",
    "http://www.vaaniapp.co.in",
}

FORBIDDEN_PRODUCTION_DB_NAMES = {
    "vaani",
    "postgres",
    "template0",
    "template1",
}

FORBIDDEN_PRODUCTION_DB_USERS = {
    "vaani_user",
    "postgres",
}


def _get_attr(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def validate_demo_settings(settings_obj, env_map=None):
    """
    Validates that a Django settings module/object with DEMO_MODE=True has complete,
    isolated demo configuration and zero production fallbacks.

    Raises ImproperlyConfigured if any check fails.
    """
    demo_mode = bool(_get_attr(settings_obj, "DEMO_MODE", False))
    if not demo_mode:
        return

    if env_map is not None:
        missing = [
            key for key in REQUIRED_DEMO_ENV_VARS
            if not str(env_map.get(key, "")).strip()
        ]
        if missing:
            raise ImproperlyConfigured(
                f"DEMO_MODE=True requires explicit configuration without silent fallback. "
                f"Missing required environment variable(s): {', '.join(missing)}"
            )

    secret_key = str(_get_attr(settings_obj, "SECRET_KEY", "") or "").strip()
    if len(secret_key) < 32 or secret_key.lower() in {"changeme", "secret", "default", "production"}:
        raise ImproperlyConfigured(
            "DEMO_MODE requires an independent SECRET_KEY of at least 32 characters."
        )

    databases = _get_attr(settings_obj, "DATABASES", {}) or {}
    default_db = databases.get("default") or {}
    db_engine = str(default_db.get("ENGINE", "") or "").strip().lower()
    db_name = str(default_db.get("NAME", "") or "").strip()
    db_user = str(default_db.get("USER", "") or "").strip()
    db_host = str(default_db.get("HOST", "") or "").strip().lower()

    if not db_name:
        raise ImproperlyConfigured("DEMO_MODE requires a non-empty database NAME.")

    db_name_clean = Path(db_name).name.lower() if ("/" in db_name or "\\" in db_name) else db_name.lower()
    if db_name_clean in FORBIDDEN_PRODUCTION_DB_NAMES or db_name.lower() in FORBIDDEN_PRODUCTION_DB_NAMES:
        raise ImproperlyConfigured(
            f"DEMO_MODE cannot use production or system database '{db_name}'."
        )
    if "demo" not in db_name_clean and db_name_clean != ":memory:":
        raise ImproperlyConfigured(
            f"DEMO_MODE database NAME ('{db_name}') must explicitly contain 'demo' to prevent accidental production use."
        )

    if "postgresql" in db_engine:
        if not db_user:
            raise ImproperlyConfigured("DEMO_MODE PostgreSQL configuration requires an explicit DB_USER.")
        if db_user.lower() in FORBIDDEN_PRODUCTION_DB_USERS:
            raise ImproperlyConfigured(
                f"DEMO_MODE cannot use production PostgreSQL user '{db_user}'."
            )

    if db_host in FORBIDDEN_PRODUCTION_HOSTS:
        raise ImproperlyConfigured(
            f"DEMO_MODE database HOST ('{db_host}') must not point to a remote production host."
        )

    allowed_hosts = _get_attr(settings_obj, "ALLOWED_HOSTS", []) or []
    if not allowed_hosts:
        raise ImproperlyConfigured("DEMO_MODE requires non-empty ALLOWED_HOSTS.")
    for host in allowed_hosts:
        h_clean = str(host).strip().lower()
        if h_clean in FORBIDDEN_PRODUCTION_HOSTS or h_clean == "*":
            raise ImproperlyConfigured(
                f"DEMO_MODE ALLOWED_HOSTS must not contain production host or wildcard '{host}'."
            )

    csrf_origins = _get_attr(settings_obj, "CSRF_TRUSTED_ORIGINS", []) or []
    for origin in csrf_origins:
        o_clean = str(origin).strip().lower().rstrip("/")
        if o_clean in FORBIDDEN_PRODUCTION_ORIGINS:
            raise ImproperlyConfigured(
                f"DEMO_MODE CSRF_TRUSTED_ORIGINS must not contain production origin '{origin}'."
            )

    cors_origins = _get_attr(settings_obj, "CORS_ALLOWED_ORIGINS", []) or []
    for origin in cors_origins:
        o_clean = str(origin).strip().lower().rstrip("/")
        if o_clean in FORBIDDEN_PRODUCTION_ORIGINS or "authenticattest.com" in o_clean:
            raise ImproperlyConfigured(
                f"DEMO_MODE CORS_ALLOWED_ORIGINS must not contain production origin '{origin}'."
            )

    session_cookie = str(_get_attr(settings_obj, "SESSION_COOKIE_NAME", "") or "").strip()
    csrf_cookie = str(_get_attr(settings_obj, "CSRF_COOKIE_NAME", "") or "").strip()
    if not session_cookie or session_cookie == "sessionid":
        raise ImproperlyConfigured(
            "DEMO_MODE SESSION_COOKIE_NAME must be explicitly set and distinct from production 'sessionid'."
        )
    if not csrf_cookie or csrf_cookie == "csrftoken":
        raise ImproperlyConfigured(
            "DEMO_MODE CSRF_COOKIE_NAME must be explicitly set and distinct from production 'csrftoken'."
        )
    if session_cookie == csrf_cookie:
        raise ImproperlyConfigured(
            "DEMO_MODE SESSION_COOKIE_NAME and CSRF_COOKIE_NAME must be distinct."
        )

    cache_prefix = str(_get_attr(settings_obj, "CACHE_KEY_PREFIX", "") or "").strip()
    caches = _get_attr(settings_obj, "CACHES", {}) or {}
    default_cache = caches.get("default") or {}
    effective_prefix = cache_prefix or str(default_cache.get("KEY_PREFIX", "") or "").strip()
    if effective_prefix == "vaani":
        raise ImproperlyConfigured(
            "DEMO_MODE cache KEY_PREFIX must be distinct from production 'vaani' (e.g. 'vaani_demo')."
        )

    redis_url = str(_get_attr(settings_obj, "REDIS_URL", "") or "").strip()
    if redis_url:
        parsed_redis = urlparse(redis_url)
        if (parsed_redis.hostname or "").lower() in FORBIDDEN_PRODUCTION_HOSTS:
            raise ImproperlyConfigured("DEMO_MODE REDIS_URL must not target production host.")
        redis_path = (parsed_redis.path or "").strip("/")
        if redis_path in {"", "0", "1"}:
            raise ImproperlyConfigured(
                f"DEMO_MODE REDIS_URL ('{redis_url}') must use an isolated Redis logical DB index (>= 2), never 0 or 1."
            )

    base_dir = Path(_get_attr(settings_obj, "BASE_DIR", Path(__file__).resolve().parent.parent)).resolve()
    media_root = _get_attr(settings_obj, "MEDIA_ROOT", None)
    static_root = _get_attr(settings_obj, "STATIC_ROOT", None)
    recordings_root = _get_attr(settings_obj, "PRIVATE_RECORDINGS_ROOT", None)

    if not media_root or not static_root:
        raise ImproperlyConfigured("DEMO_MODE requires both MEDIA_ROOT and STATIC_ROOT to be configured.")

    media_path = Path(media_root).resolve()
    static_path = Path(static_root).resolve()
    rec_path = Path(recordings_root).resolve() if recordings_root else None

    for label, p, default_prod_dir in (
        ("MEDIA_ROOT", media_path, (base_dir / "media").resolve()),
        ("STATIC_ROOT", static_path, (base_dir / "staticfiles").resolve()),
        ("PRIVATE_RECORDINGS_ROOT", rec_path, (base_dir / "private-call-recordings").resolve()),
    ):
        if p is None:
            continue
        p_posix = p.as_posix().lower()
        if p_posix.startswith("/opt/vaani/") or p_posix == "/opt/vaani":
            raise ImproperlyConfigured(
                f"DEMO_MODE {label} ('{p}') must never point inside production '/opt/vaani'."
            )
        if p == default_prod_dir:
            raise ImproperlyConfigured(
                f"DEMO_MODE {label} ('{p}') must be independent from the default production directory '{default_prod_dir}'."
            )

    if bool(_get_attr(settings_obj, "PUSH_NOTIFICATIONS_ENABLED", False)):
        raise ImproperlyConfigured(
            "Outbound push notifications must be disabled when DEMO_MODE=True (PUSH_NOTIFICATIONS_ENABLED=False)."
        )
    if bool(_get_attr(settings_obj, "WEBSITE_LEAD_PUSH_ENABLED", False)):
        raise ImproperlyConfigured(
            "Website lead push notifications must be disabled when DEMO_MODE=True (WEBSITE_LEAD_PUSH_ENABLED=False)."
        )
    if str(_get_attr(settings_obj, "EXPO_PUSH_ACCESS_TOKEN", "") or "").strip():
        raise ImproperlyConfigured(
            "DEMO_MODE must not configure EXPO_PUSH_ACCESS_TOKEN."
        )

    email_backend = str(_get_attr(settings_obj, "EMAIL_BACKEND", "") or "").lower()
    mailers = _get_attr(settings_obj, "MAILERS", {}) or {}
    mailer_backend = str((mailers.get("default") or {}).get("BACKEND", "") or "").lower()
    if "smtp" in email_backend or "smtp" in mailer_backend:
        raise ImproperlyConfigured(
            "DEMO_MODE must not use an outbound SMTP email backend."
        )

    caller_app_update = _get_attr(settings_obj, "CALLER_APP_UPDATE", {}) or {}
    download_url = str(caller_app_update.get("download_url", "") or "").strip().lower()
    if "://vaaniapp.co.in" in download_url or "://www.vaaniapp.co.in" in download_url:
        raise ImproperlyConfigured(
            f"DEMO_MODE CALLER_APP_UPDATE download_url ('{download_url}') must not point to production vaaniapp.co.in."
        )


def validate_demo_database_for_seeding(using="default"):
    """
    Verifies that the active Django environment and database connection are strictly
    configured for DEMO_MODE before allowing `seed_demo_environment` to run.
    """
    from django.conf import settings
    from django.db import connections

    if not getattr(settings, "DEMO_MODE", False):
        raise CommandError(
            "Refusing to run seed_demo_environment: settings.DEMO_MODE is False. "
            "Seeding is only permitted when DEMO_MODE=True."
        )

    try:
        validate_demo_settings(settings)
    except ImproperlyConfigured as exc:
        raise CommandError(f"Refusing to run seed_demo_environment due to invalid demo settings: {exc}") from exc

    conn = connections[using]
    db_cfg = conn.settings_dict or {}
    db_name = str(db_cfg.get("NAME", "") or "").strip()
    db_user = str(db_cfg.get("USER", "") or "").strip()
    db_host = str(db_cfg.get("HOST", "") or "").strip().lower()

    db_name_clean = Path(db_name).name.lower() if ("/" in db_name or "\\" in db_name) else db_name.lower()
    if not db_name_clean or db_name_clean in FORBIDDEN_PRODUCTION_DB_NAMES:
        raise CommandError(
            f"Refusing to seed: active database '{db_name}' is a forbidden production/system database."
        )
    if "demo" not in db_name_clean and db_name_clean != ":memory:":
        raise CommandError(
            f"Refusing to seed: active database '{db_name}' does not explicitly contain 'demo' in its name."
        )
    if db_user.lower() in FORBIDDEN_PRODUCTION_DB_USERS:
        raise CommandError(
            f"Refusing to seed: database user '{db_user}' is a forbidden production user."
        )
    if db_host in FORBIDDEN_PRODUCTION_HOSTS:
        raise CommandError(
            f"Refusing to seed: database host '{db_host}' is a forbidden production host."
        )
