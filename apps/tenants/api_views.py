"""Public Workspace Discovery API for single-binary Android APK & Windows Desktop Tracker."""
from __future__ import annotations

from django.conf import settings
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.web.rate_limit import check_rate_limit, trusted_client_ip
from .models import Organization, normalize_workspace_slug


class WorkspaceResolveAPIView(APIView):
    """Resolve a workspace slug or work-email domain to its API base URL & branding.

    Intentionally exposes ONLY non-sensitive public workspace metadata (never user emails,
    counts, or private settings) and is strictly rate-limited per IP.
    """

    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        return self._resolve(request, request.query_params.get('slug') or request.query_params.get('workspace') or '')

    def post(self, request):
        raw = request.data.get('slug') or request.data.get('workspace') or ''
        return self._resolve(request, raw)

    def _resolve(self, request, raw_slug: str):
        ip = trusted_client_ip(request)
        allowed, retry_after = check_rate_limit('ws_resolve', ip, limit=30, window_seconds=60)
        if not allowed:
            return Response(
                {'detail': 'Too many workspace lookup requests. Please wait a moment.'},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={'Retry-After': str(retry_after)},
            )

        slug = normalize_workspace_slug(raw_slug)
        if not slug:
            return Response(
                {'detail': 'Provide a workspace code (e.g. "demo" or your company subdomain).'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        org = Organization.objects.select_related('settings').filter(slug=slug, is_active=True).first()
        if org is None:
            return Response(
                {'detail': f"Workspace '{slug}' not found.", 'code': 'WORKSPACE_NOT_FOUND'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if org.is_suspended:
            return Response(
                {'detail': 'This workspace is currently paused. Contact your workspace administrator.', 'code': 'WORKSPACE_SUSPENDED'},
                status=status.HTTP_403_FORBIDDEN,
            )

        org_settings = getattr(org, 'settings', None)
        base_url = org.workspace_url
        if getattr(settings, 'DEBUG', False) and request.get_host().startswith(('127.0.0.1', 'localhost')):
            base_url = f'{request.scheme}://{request.get_host()}'

        return Response({
            'workspace_slug': org.slug,
            'company_name': (org_settings.company_display_name if org_settings and org_settings.company_display_name else org.name),
            'api_base_url': base_url,
            'web_base_url': base_url,
            'is_demo': org.is_demo,
            'status': org.status,
            'primary_color': org_settings.primary_color if org_settings else '#2563EB',
            'timezone': org.timezone,
        })
