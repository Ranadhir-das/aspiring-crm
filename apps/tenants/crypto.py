"""Authenticated symmetric encryption (Fernet / AES-128-CBC + HMAC-SHA256) for tenant secrets at rest."""
from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

ENC_PREFIX = 'enc:v1:'

SENSITIVE_CREDENTIAL_KEYS = frozenset({
    'access_token',
    'app_secret',
    'api_key',
    'smtp_password',
    'webhook_secret',
    'auth_token',
    'password',
    'token',
    'secret',
    'secret_key',
    'private_key',
    'razorpay_key_secret',
    'webhook_signing_secret',
})


def _get_fernet() -> Fernet:
    raw_key = getattr(settings, 'VAANI_CREDENTIAL_KEY', '') or ''
    if raw_key:
        try:
            return Fernet(raw_key.encode('utf-8'))
        except Exception:
            derived = base64.urlsafe_b64encode(hashlib.sha256(raw_key.encode('utf-8')).digest())
            return Fernet(derived)
    # Deterministic fallback derived from SECRET_KEY so dev/demo/tests work seamlessly
    secret = (getattr(settings, 'SECRET_KEY', '') or 'vaani-dev-fallback-key').encode('utf-8')
    derived = base64.urlsafe_b64encode(hashlib.sha256(b'vaani-cred-v1:' + secret).digest())
    return Fernet(derived)


def is_encrypted(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def encrypt_secret(plaintext: str) -> str:
    if not plaintext:
        return ''
    if is_encrypted(plaintext):
        return plaintext
    token = _get_fernet().encrypt(str(plaintext).encode('utf-8')).decode('ascii')
    return f'{ENC_PREFIX}{token}'


def decrypt_secret(value: str) -> str:
    if not value:
        return ''
    if not is_encrypted(value):
        return str(value)
    payload = value[len(ENC_PREFIX):].encode('ascii')
    try:
        return _get_fernet().decrypt(payload).decode('utf-8')
    except InvalidToken:
        return ''


def _is_sensitive_key(key: str) -> bool:
    low = str(key or '').lower()
    if low in SENSITIVE_CREDENTIAL_KEYS:
        return True
    return any(tok in low for tok in ('secret', 'token', 'password', 'api_key', 'private_key'))


def encrypt_dict_secrets(data: dict) -> dict:
    """Return a shallow copy with sensitive string values encrypted at rest."""
    if not isinstance(data, dict):
        return {}
    out = {}
    for k, v in data.items():
        if isinstance(v, str) and v.strip() and _is_sensitive_key(k):
            out[k] = encrypt_secret(v.strip())
        else:
            out[k] = v
    return out


def decrypt_dict_secrets(data: dict) -> dict:
    """Return a shallow copy with encrypted string values decrypted."""
    if not isinstance(data, dict):
        return {}
    out = {}
    for k, v in data.items():
        if is_encrypted(v):
            out[k] = decrypt_secret(v)
        else:
            out[k] = v
    return out


def encrypt_json_blob(payload: dict) -> str:
    if not payload:
        return ''
    return encrypt_secret(json.dumps(payload, separators=(',', ':'), sort_keys=True))


def decrypt_json_blob(blob: str) -> dict:
    if not blob:
        return {}
    raw = decrypt_secret(blob)
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}
