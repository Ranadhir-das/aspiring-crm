import json
import logging
import re
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from apps.leads.models import Lead
from .app_intro_views import _apk_info, _desktop_tracker_info

logger = logging.getLogger(__name__)

EMAIL_REGEX = re.compile(r'^[^\s@]+@[^\s@]+\.[^\s@]+$')
MOBILE_UA_REGEX = re.compile(
    r'android|iphone|ipad|ipod|windows phone|iemobile|blackberry|bb10|opera mini|mobile|webos',
    re.IGNORECASE,
)


def _detect_device_platform(request):
    """
    Determine whether to spotlight the Android Caller App ('mobile') or
    Windows Desktop Tracker ('desktop') first on /app/.

    Supports explicit ?platform=mobile|desktop query overrides while defaulting
    to Sec-CH-UA-Mobile / User-Agent detection so mobile visitors immediately
    see the Android app first and desktop visitors see the Desktop Tracker first.
    """
    raw_override = (request.GET.get('platform') or '').strip().lower()
    ua = request.META.get('HTTP_USER_AGENT', '') or ''
    ua_lower = ua.lower()
    ch_mobile = (request.META.get('HTTP_SEC_CH_UA_MOBILE') or '').strip()

    is_ios = any(tok in ua_lower for tok in ('iphone', 'ipad', 'ipod'))
    is_android = 'android' in ua_lower
    is_mobile_ua = ch_mobile == '?1' or bool(MOBILE_UA_REGEX.search(ua))

    if raw_override in ('mobile', 'android', 'phone'):
        platform = 'mobile'
        override_active = True
    elif raw_override in ('desktop', 'windows', 'pc'):
        platform = 'desktop'
        override_active = True
    else:
        platform = 'mobile' if is_mobile_ua else 'desktop'
        override_active = False

    if is_android:
        os_label = 'Android Phone'
    elif is_ios:
        os_label = 'iPhone / iPad'
    elif is_mobile_ua:
        os_label = 'Mobile Device'
    elif 'windows' in ua_lower:
        os_label = 'Windows PC'
    elif 'mac os' in ua_lower or 'macintosh' in ua_lower:
        os_label = 'macOS Desktop'
    elif 'linux' in ua_lower or 'cros' in ua_lower:
        os_label = 'Desktop Computer'
    else:
        os_label = 'Mobile Device' if platform == 'mobile' else 'Desktop Computer'

    return {
        'recommended_platform': platform,
        'platform_override_active': override_active,
        'detected_os_label': os_label,
        'is_ios_visitor': is_ios,
    }


def _canonical_base(request):
    """Returns clean canonical scheme + host URL without query parameters."""
    scheme = 'https' if request.is_secure() else request.scheme
    return f"{scheme}://{request.get_host()}"


@ensure_csrf_cookie
def landing_page(request):
    """
    Public SaaS Marketing Landing Page for Vaani CRM at '/'.
    When visited by an anonymous user (or with '?landing=1'), serves the SEO-optimized
    commercial marketing home page showcasing Web CRM, Android Caller App, Windows Desktop
    Tracker, AI Call Recordings, 100-Point AI Lead Scoring, Floating Voice AI Assistant,
    and 3-Sheet Monthly Payment Attendance Excel.
    """
    if request.user.is_authenticated and not request.GET.get('landing'):
        from . import analytics_views
        return analytics_views.dashboard_view(request)

    base = _canonical_base(request)
    context = {
        'page_title': 'Vaani CRM | AI Telecalling CRM, Call Recordings & Workforce Suite',
        'meta_description': (
            'Vaani is India\'s AI-powered Telecalling & Workforce CRM: Android SIM dialer, incoming & outgoing '
            'AI call recordings, floating voice AI Excel bot, Windows Desktop Tracker & 3-sheet payroll attendance.'
        ),
        'meta_keywords': (
            'telecalling CRM India, AI call recording CRM, Android SIM dialer app, admission CRM, '
            'education counselling CRM, employee desktop tracker Windows, payroll attendance Excel report, '
            'AI lead scoring CRM, WhatsApp telecalling software, Vaani CRM'
        ),
        'canonical_url': f'{base}/',
        'og_image_url': f'{base}/static/web/images/product-showcase/crm-dashboard.png',
        'og_image_width': '1595',
        'og_image_height': '981',
        'og_image_type': 'image/png',
        'og_image_alt': 'Vaani AI Telecalling CRM Dashboard with real-time calls, lead scoring, and team analytics',
        'current_section': 'landing',
        'is_public_marketing': True,
        'user_is_authenticated': request.user.is_authenticated,
        'apk': _apk_info(),
        'desktop_tracker': _desktop_tracker_info(),
    }
    return render(request, 'web/landing.html', context)


@ensure_csrf_cookie
def product_app_page(request):
    """
    Unified Vaani Official Employee Apps & Product Page at '/app/'.
    Auto-detects mobile vs desktop visitors so Android Caller App appears first on mobile
    and Windows Desktop Tracker appears first on desktop, with live release metadata,
    SHA-256 checksums, installation guides, and all 12 deep-dive CRM modules.
    """
    base = _canonical_base(request)
    device_ctx = _detect_device_platform(request)
    apk_info = _apk_info()
    desktop_info = _desktop_tracker_info()
    context = {
        'page_title': 'Download Vaani Caller App (Android) & Desktop Tracker (Windows) | Vaani CRM',
        'meta_description': (
            'Download the official Vaani Android Caller APK and Windows Desktop Tracker (.exe). '
            'Auto-matched for your device with SHA-256 verification, install steps, and all 12 CRM modules.'
        ),
        'meta_keywords': (
            'Vaani Caller App APK download, Vaani Desktop Tracker Windows download, Android telecalling app, '
            'Windows employee shift tracker, desktop daily work report app, AI call transcription CRM, '
            'SIM based auto dialer India, Vaani CRM apps'
        ),
        'canonical_url': f'{base}/app/',
        'og_image_url': f'{base}/static/web/images/app-showcase/android-caller-app.png',
        'og_image_width': '1536',
        'og_image_height': '1024',
        'og_image_type': 'image/png',
        'og_image_alt': 'Vaani Android Caller App and Windows Desktop Tracker download hub',
        'current_section': 'app',
        'is_public_marketing': True,
        'user_is_authenticated': request.user.is_authenticated,
        'apk': apk_info,
        'desktop_tracker': desktop_info,
        **device_ctx,
    }
    response = render(request, 'web/product_app.html', context)
    patch_vary_headers(response, ('User-Agent', 'Sec-CH-UA-Mobile'))
    return response


@require_http_methods(["POST"])
def book_demo_view(request):
    """
    Handles public "Book a Free Demo" submissions.
    Reuses the existing Lead model safely (without triggering student caller distribution),
    providing comprehensive input validation, CSRF verification, rate limiting, and honeypot spam protection.
    """
    from .rate_limit import check_rate_limit, trusted_client_ip
    allowed, retry_after = check_rate_limit(
        'public_book_demo', trusted_client_ip(request), limit=10, window_seconds=3600
    )
    if not allowed:
        resp = JsonResponse(
            {'success': False, 'message': 'Too many demo requests. Please try again later.'},
            status=429,
        )
        resp['Retry-After'] = str(retry_after)
        return resp

    data = {}
    if request.content_type == 'application/json':
        try:
            data = json.loads(request.body.decode('utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse({'success': False, 'message': 'Invalid JSON request payload.'}, status=400)
    else:
        data = request.POST.dict()

    if data.get('website_url'):
        logger.warning("Spam bot detected in demo request via honeypot.")
        return JsonResponse({
            'success': True,
            'message': 'Thank you! Your demo request has been received. Our team will contact you shortly.'
        }, status=200)

    errors = {}
    name = (data.get('name') or '').strip()
    company = (data.get('company') or '').strip()
    phone = (data.get('phone') or '').strip()
    email = (data.get('email') or '').strip()
    employees = (data.get('employees') or '').strip()
    message = (data.get('message') or '').strip()

    if not name or len(name) < 2:
        errors['name'] = 'Full Name is required (at least 2 characters).'

    if not company or len(company) < 2:
        errors['company'] = 'Company Name is required.'

    cleaned_digits = re.sub(r'[^0-9]', '', phone)
    if not phone or len(cleaned_digits) < 8:
        errors['phone'] = 'A valid phone number with at least 8 digits is required.'

    if not email or not EMAIL_REGEX.match(email):
        errors['email'] = 'A valid corporate or work email address is required.'

    if not employees:
        errors['employees'] = 'Please select your organization team size.'

    if errors:
        return JsonResponse({
            'success': False,
            'message': 'Please correct the errors in the form.',
            'errors': errors
        }, status=400)

    try:
        notes_content = f"Company: {company}\nTeam Size: {employees}\nMessage: {message}".strip()
        lead = Lead.objects.create(
            name=name,
            phone=phone,
            email=email,
            source='vaani_demo_request',
            campaign='SaaS Website Demo Booking',
            notes=notes_content,
            status=Lead.Status.PENDING,
        )
        logger.info("New Vaani demo request received: %s (%s) - Lead ID: %s", name, company, lead.pk)
    except Exception as exc:
        logger.error("Failed to record demo request: %s", exc, exc_info=True)
        return JsonResponse({
            'success': False,
            'message': 'Unable to process your request at this time. Please try again later.'
        }, status=500)

    return JsonResponse({
        'success': True,
        'message': 'Thank you! Your demo request has been received. Our team will contact you shortly.'
    }, status=201)


def robots_txt_view(request):
    """
    Search engine robots.txt allowing public marketing, download & auth pages
    while blocking all private authenticated CRM workspace & API endpoints.
    """
    base = _canonical_base(request)
    lines = [
        "User-agent: *",
        "Allow: /",
        "Allow: /app/",
        "Allow: /login/",
        "Allow: /register/",
        "Allow: /static/",
        "Disallow: /admin/",
        "Disallow: /api/",
        "Disallow: /assistant/",
        "Disallow: /dashboard/",
        "Disallow: /analytics/",
        "Disallow: /leads/",
        "Disallow: /calls/",
        "Disallow: /recordings/",
        "Disallow: /external-calls/",
        "Disallow: /enquiry-calls/",
        "Disallow: /follow-ups/",
        "Disallow: /team/",
        "Disallow: /performance/",
        "Disallow: /attendance/",
        "Disallow: /pc-tracking/",
        "Disallow: /payroll/",
        "Disallow: /finance/",
        "Disallow: /reports/",
        "Disallow: /projects/",
        "Disallow: /employees/",
        "Disallow: /employee/",
        "Disallow: /employee-locations/",
        "Disallow: /employee-reports/",
        "Disallow: /expenses/",
        "Disallow: /messaging/",
        "Disallow: /chat/",
        "Disallow: /notices/",
        "Disallow: /branches/",
        "Disallow: /counselor-desk/",
        "Disallow: /admission-requests/",
        "Disallow: /admissions/",
        "Disallow: /counselling/",
        "Disallow: /apostilles/",
        "Disallow: /apostille-leads/",
        "Disallow: /caller-sessions/",
        "Disallow: /consultations/",
        "Disallow: /customers/",
        "Disallow: /invoices/",
        "Disallow: /leave/",
        "Disallow: /holidays/",
        "Disallow: /feedback/",
        "Disallow: /services/",
        "Disallow: /website-integrations/",
        "Disallow: /workforce/",
        "Disallow: /people/",
        "Disallow: /shift/",
        "Disallow: /m/",
        "Disallow: /errors/",
        "",
        f"Sitemap: {base}/sitemap.xml",
    ]
    return HttpResponse("\n".join(lines), content_type="text/plain; charset=utf-8")


def sitemap_xml_view(request):
    """
    Standards-compliant XML sitemap listing all public indexable routes with <lastmod> dates.
    """
    base = _canonical_base(request)
    today_iso = timezone.localdate().isoformat()
    root = f"{base}/"
    app_url = f"{base}/app/"
    login_url = f"{base}/login/"
    register_url = f"{base}/register/"

    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>{root}</loc>
    <lastmod>{today_iso}</lastmod>
    <changefreq>weekly</changefreq>
    <priority>1.0</priority>
  </url>
  <url>
    <loc>{app_url}</loc>
    <lastmod>{today_iso}</lastmod>
    <changefreq>weekly</changefreq>
    <priority>0.9</priority>
  </url>
  <url>
    <loc>{login_url}</loc>
    <lastmod>{today_iso}</lastmod>
    <changefreq>monthly</changefreq>
    <priority>0.5</priority>
  </url>
  <url>
    <loc>{register_url}</loc>
    <lastmod>{today_iso}</lastmod>
    <changefreq>monthly</changefreq>
    <priority>0.4</priority>
  </url>
</urlset>"""
    return HttpResponse(xml, content_type="application/xml; charset=utf-8")
