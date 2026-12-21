"""
WebView SSO Bridge for mobile app embedding.
Exchanges either a short-lived single-use SSO ticket (preferred) or a verified
DRF Token (deprecated fallback) for an active Django session cookie, then
redirects the user to the requested relative workspace page.
"""
import logging
import secrets

from django.contrib.auth import login
from django.core.cache import cache
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, HttpResponseRedirect
from django.middleware.csrf import get_token
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET
from rest_framework.authtoken.models import Token
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.api.authentication import VerifiedSessionAuthentication
from apps.accounts.capabilities import is_face_verification_exempt
from apps.accounts.models import CallerSession, User
from apps.web.rate_limit import check_rate_limit, trusted_client_ip

logger = logging.getLogger(__name__)

SSO_TICKET_TTL_SECONDS = 45


def _has_active_verified_session(user) -> bool:
    """Mirror VerifiedSessionAuthentication rules so expired callers cannot mint web sessions."""
    from django.utils import timezone
    if not user or not user.is_active or getattr(user, 'registration_pending', False):
        return False
    session = CallerSession.objects.filter(caller=user, logged_out_at__isnull=True).order_by('-logged_in_at').first()
    if session and session.verified_at and session.expires_at and session.expires_at > timezone.now():
        return True
    return False


class WebViewSSOTicketView(APIView):
    """POST /api/v1/auth/webview-ticket/ — mints a 45s single-use WebView SSO ticket."""
    authentication_classes = [VerifiedSessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        ticket = secrets.token_urlsafe(32)
        cache.set(f'webview_sso_ticket:{ticket}', request.user.pk, timeout=SSO_TICKET_TTL_SECONDS)
        return Response({'ticket': ticket, 'expires_in': SSO_TICKET_TTL_SECONDS})


@require_GET
def webview_sso_bridge(request):
    """
    Exchanges a single-use SSO ticket (?ticket=...) or verified API token for a Django session.
    """
    allowed, retry_after = check_rate_limit(
        'webview_sso_bridge', trusted_client_ip(request), limit=20, window_seconds=60
    )
    if not allowed:
        resp = HttpResponse('Too many SSO attempts. Please wait a moment.', status=429)
        resp['Retry-After'] = str(retry_after)
        return resp

    user = None
    ticket = (request.GET.get('ticket') or '').strip()
    if ticket:
        cache_key = f'webview_sso_ticket:{ticket}'
        if hasattr(cache, 'get_and_delete'):
            user_id = cache.get_and_delete(cache_key)
        else:
            user_id = cache.get(cache_key)
            if user_id is not None:
                cache.delete(cache_key)
        if not user_id:
            return HttpResponseForbidden("Invalid or expired SSO ticket.")
        user = User.objects.filter(pk=user_id).first()
    else:
        auth_header = request.headers.get('Authorization', '')
        token_key = auth_header[6:].strip() if auth_header.startswith('Token ') else (request.GET.get('token') or '').strip()
        if not token_key:
            return HttpResponseBadRequest("Missing authentication ticket or token.")
        if request.GET.get('token'):
            logger.warning("WebView SSO bridge: deprecated ?token= query parameter used; migrate client to ?ticket=.")
        token_obj = Token.objects.select_related('user').filter(key=token_key).first()
        if not token_obj:
            logger.warning("WebView SSO bridge failed: invalid token provided.")
            return HttpResponseForbidden("Invalid or expired authentication token.")
        user = token_obj.user

    if not user or not _has_active_verified_session(user):
        return HttpResponseForbidden("User account is inactive, pending approval, or has no active verified session.")

    login(request, user, backend='django.contrib.auth.backends.ModelBackend')
    get_token(request)

    next_url = (request.GET.get('next') or '/analytics/overview/').strip()
    allowed_hosts = {request.get_host()}
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts=allowed_hosts, require_https=False):
        logger.warning("WebView SSO bridge: untrusted next url '%s', defaulting to overview.", next_url)
        next_url = '/analytics/overview/'

    return HttpResponseRedirect(next_url)
