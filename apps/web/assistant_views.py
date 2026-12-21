"""HTTP views for the Vaani CRM Floating AI Search Bot & Voice Assistant."""
from __future__ import annotations

import json
import logging

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST

from .assistant_service import (
    _get_configured_llm_provider,
    _user_display_name,
    build_assistant_export_response,
    get_starter_suggestions,
    handle_assistant_query,
)
from .forms import ACCESS

logger = logging.getLogger(__name__)

MAX_MESSAGE_LENGTH = 600


def _ensure_crm_access(user):
    if not user or not user.is_authenticated or getattr(user, "role", None) not in ACCESS:
        raise PermissionDenied("Workspace access required.")


@require_GET
@login_required
def assistant_bootstrap(request):
    """Returns role-tailored starter suggestions and assistant capabilities for the signed-in user."""
    _ensure_crm_access(request.user)
    provider, _ = _get_configured_llm_provider()
    return JsonResponse({
        "user_name": _user_display_name(request.user),
        "user_id": request.user.pk,
        "role": request.user.get_role_display(),
        "ai_mode": provider or "smart_nlu",
        "starters": get_starter_suggestions(request.user),
    })


@require_POST
@login_required
def assistant_query(request):
    """Handles a text or voice-transcribed command from the floating CRM AI bot."""
    _ensure_crm_access(request.user)

    from .rate_limit import check_rate_limit
    allowed, retry_after = check_rate_limit(
        'assistant_query', f'user:{request.user.pk}', limit=25, window_seconds=60
    )
    if not allowed:
        resp = JsonResponse(
            {"error": "Too many AI queries. Please wait a few seconds before trying again."},
            status=429,
        )
        resp["Retry-After"] = str(retry_after)
        return resp

    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "Invalid JSON request body."}, status=400)

    if not isinstance(body, dict):
        return JsonResponse({"error": "Request body must be a JSON object."}, status=400)

    message = str(body.get("message") or "").strip()
    if len(message) > MAX_MESSAGE_LENGTH:
        message = message[:MAX_MESSAGE_LENGTH]

    context = body.get("context") if isinstance(body.get("context"), dict) else {}
    current_path = str(body.get("current_path") or "")[:200]

    try:
        result = handle_assistant_query(
            user=request.user,
            message=message,
            context=context,
            current_path=current_path,
        )
        return JsonResponse(result, status=200)
    except PermissionDenied as exc:
        return JsonResponse({"error": str(exc) or "Permission denied."}, status=403)
    except Exception:
        logger.exception("Vaani AI Assistant query failed for user=%s", request.user.pk)
        return JsonResponse(
            {
                "reply": "Something went wrong while running that lookup. Please try rephrasing or picking a quick option below.",
                "intent": "error",
                "needs_clarification": False,
                "summary_pills": [],
                "table": None,
                "items": [],
                "downloads": [],
                "actions": [],
                "auto_navigate": None,
                "suggestions": get_starter_suggestions(request.user)[:4],
                "pending_context": {},
                "ai_mode": "smart_nlu",
            },
            status=200,
        )


@require_GET
@login_required
def assistant_export(request):
    """Serves a signed, user-bound, live-RBAC-verified Excel (.xlsx) export from Vaani AI."""
    _ensure_crm_access(request.user)
    token = (request.GET.get("token") or "").strip()
    return build_assistant_export_response(request.user, token)
