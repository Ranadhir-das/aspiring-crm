import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from unittest.mock import patch

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.leads.models import Lead


def _extract_jsonld_blocks(html: str):
    """Extract and strictly parse every <script type="application/ld+json"> block."""
    pattern = re.compile(
        r'<script\s+type="application/ld\+json"\s*>(.*?)</script>',
        re.DOTALL | re.IGNORECASE,
    )
    blocks = []
    for raw in pattern.findall(html):
        blocks.append(json.loads(raw))
    return blocks


class MarketingWebsiteTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_superuser(
            username='admin_marketing',
            email='admin@vaani.com',
            password='TestPassword123!',
            role='ADMIN',
        )

    def test_anonymous_landing_page_seo_and_redesign(self):
        """
        Verify anonymous GET / returns HTTP 200 with the Royal Indigo demo-aligned
        production redesign, all recent Vaani features, accessible HTML, and valid SEO JSON-LD.
        """
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        # 1. Title, Meta Description, Keywords, Theme Color & Clean Canonical
        self.assertIn(
            '<title>Vaani CRM | AI Telecalling CRM, Call Recordings &amp; Workforce Suite</title>',
            content,
        )
        self.assertIn('name="description"', content)
        self.assertIn('name="keywords"', content)
        self.assertIn('name="theme-color" content="#1d4ed8"', content)
        self.assertIn('<link rel="canonical" href="http://testserver/">', content)

        # 2. Clean Open Graph & Twitter Cards (verify no double-appended URL bug)
        self.assertIn('property="og:locale" content="en_IN"', content)
        self.assertIn(
            'property="og:image" content="http://testserver/static/web/images/product-showcase/crm-dashboard.png"',
            content,
        )
        self.assertIn(
            'name="twitter:image" content="http://testserver/static/web/images/product-showcase/crm-dashboard.png"',
            content,
        )
        self.assertIn('name="twitter:card" content="summary_large_image"', content)

        # 3. Single H1 & Accessible <summary> (no heading elements nested inside <summary>)
        self.assertEqual(len(re.findall(r'<h1\b', content)), 1)
        summaries = re.findall(r'<summary\b[^>]*>(.*?)</summary>', content, re.DOTALL | re.IGNORECASE)
        self.assertGreaterEqual(len(summaries), 8)
        for s in summaries:
            self.assertIsNone(re.search(r'<h[1-6]\b', s, re.IGNORECASE))

        # 4. Production Guard: No demo-only sandbox banners or auto-login role links
        self.assertNotIn('demo_admin', content)
        self.assertNotIn('demo-banner', content)
        self.assertNotIn('Quick Role Switch', content)

        # 5. Core Redesign & ALL Recently Added Vaani Features
        self.assertIn('Book a Free Demo', content)
        self.assertIn('href="/login/"', content)
        self.assertIn('href="/app/"', content)
        self.assertIn('id="vaani-video"', content)
        self.assertIn('vaani-intro.mp4', content)
        self.assertIn('tc-ai-preview-box', content)
        self.assertIn('data-ai-preset="excel_calls"', content)
        self.assertIn('data-ai-preset="hindi_voice"', content)
        self.assertIn('Call Recordings', content)
        self.assertIn('100-Point', content)
        self.assertIn('Desktop Tracker', content)
        self.assertIn('Payment Attendance', content)
        self.assertIn('3-Sheet', content)
        self.assertIn('href="/pricing/"', content)
        self.assertIn('href="/signup/"', content)
        self.assertIn('id="demo-form"', content)
        self.assertIn('name="website_url" class="hp-field" tabindex="-1" autocomplete="off" aria-hidden="true"', content)

        # 6. All 15 Official WebP Integration Logos Referenced
        for slug in [
            'facebook', 'instagram', 'googleads', '99acres', 'housingdotcom',
            'magicbricks', 'justdial', 'sulekha', 'tradeindia', 'sarv',
            'wordpress', 'wix', 'googlesheets', 'zapier', 'whatsapp',
        ]:
            with self.subTest(integration=slug):
                self.assertIn(f'images/integrations/{slug}.webp', content)

        # 7. Strictly Parseable JSON-LD @graph
        blocks = _extract_jsonld_blocks(content)
        self.assertEqual(len(blocks), 1)
        graph = blocks[0].get('@graph', [])
        types = {node.get('@type') for node in graph}
        self.assertTrue(
            {'Organization', 'WebSite', 'WebPage', 'SoftwareApplication', 'BreadcrumbList', 'VideoObject', 'FAQPage'}.issubset(types),
            f'Missing JSON-LD types in {types}',
        )
        faq_nodes = [n for n in graph if n.get('@type') == 'FAQPage']
        self.assertEqual(len(faq_nodes), 1)
        self.assertGreaterEqual(len(faq_nodes[0].get('mainEntity', [])), 8)

        # 8. Technical SEO & Performance Guards (WebP <picture>, LCP preload, lazy video, no noindex)
        self.assertNotIn('noindex', content.lower())
        self.assertIn('rel="preload" as="image" type="image/webp"', content)
        self.assertIn('product-showcase/crm-dashboard.webp', content)
        self.assertIn('vaani-mark-96.webp', content)
        self.assertIn('preload="none"', content)
        self.assertIn('property="og:image:width" content="1595"', content)
        self.assertIn('property="og:image:height" content="981"', content)

    def test_authenticated_landing_preview_and_dashboard(self):
        """
        Authenticated GET /?landing=1 serves the public marketing page,
        while authenticated GET / serves the CRM dashboard directly.
        """
        self.client.force_login(self.admin)
        landing_resp = self.client.get('/?landing=1')
        self.assertEqual(landing_resp.status_code, 200)
        self.assertIn('tc-ai-preview-box', landing_resp.content.decode('utf-8'))

        dash_resp = self.client.get('/')
        self.assertEqual(dash_resp.status_code, 200)

    def test_anonymous_product_app_page_seo_and_12_modules(self):
        """
        Verify GET /app/ returns HTTP 200 with Dual Download Hub, all 12 modules,
        accessible FAQ, and valid MobileApplication/SoftwareApplication/HowTo/FAQPage JSON-LD.
        """
        response = self.client.get('/app/')
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        # 1. Title, Canonical & Clean OG Image
        self.assertIn(
            '<title>Download Vaani Caller App (Android) &amp; Desktop Tracker (Windows) | Vaani CRM</title>',
            content,
        )
        self.assertIn('<link rel="canonical" href="http://testserver/app/">', content)
        self.assertIn(
            'property="og:image" content="http://testserver/static/web/images/app-showcase/android-caller-app.png"',
            content,
        )

        # 2. Single H1 & Accessible FAQ summaries (plus mobile nav <summary> without nested headings)
        self.assertEqual(len(re.findall(r'<h1\b', content)), 1)
        faq_summaries = re.findall(r'<summary\s+class="tc-faq-summary"[^>]*>(.*?)</summary>', content, re.DOTALL | re.IGNORECASE)
        self.assertEqual(len(faq_summaries), 5)
        for s in re.findall(r'<summary\b[^>]*>(.*?)</summary>', content, re.DOTALL | re.IGNORECASE):
            self.assertIsNone(re.search(r'<h[1-6]\b', s, re.IGNORECASE))

        # 3. Dual Download Hub (Android APK + Windows Desktop Tracker)
        self.assertIn('id="download-hub"', content)
        self.assertIn('Vaani Android Caller App', content)
        self.assertIn('Vaani Desktop Tracker', content)
        self.assertIn('no mobile phone required', content.lower())

        # 4. All 12 Deep-Dive Modules & Sticky Nav Pills
        for i in range(1, 13):
            mod_id = f'module-{i:02d}'
            with self.subTest(module=mod_id):
                self.assertIn(f'id="{mod_id}"', content)
                self.assertIn(f'data-target="{mod_id}"', content)

        # 5. New Modules 11 & 12 Highlights (Desktop Tracker, AI Bot, 3-Sheet Excel)
        self.assertIn('Daily Work Report', content)
        self.assertIn('tc-ai-preview-box', content)
        self.assertIn('tc-sheet-tabs-row', content)
        self.assertIn('tc-mini-matrix', content)
        self.assertIn('Payment Summary', content)
        self.assertIn('Monthly Matrix', content)
        self.assertIn('Attendance Records', content)
        self.assertIn('id="demo-form"', content)

        # 6. Strictly Parseable JSON-LD @graph
        blocks = _extract_jsonld_blocks(content)
        self.assertEqual(len(blocks), 1)
        graph = blocks[0].get('@graph', [])
        types = {node.get('@type') for node in graph}
        self.assertTrue(
            {
                'Organization',
                'WebSite',
                'WebPage',
                'SoftwareApplication',
                'MobileApplication',
                'BreadcrumbList',
                'HowTo',
                'FAQPage',
            }.issubset(types),
            f'Missing JSON-LD types on /app/: {types}',
        )
        self.assertNotIn('noindex', content.lower())
        self.assertIn('app-showcase/android-caller-app.webp', content)
        self.assertIn('app-showcase/crm-dashboard.webp', content)
        faq_nodes = [n for n in graph if n.get('@type') == 'FAQPage']
        self.assertEqual(len(faq_nodes), 1)
        self.assertEqual(len(faq_nodes[0].get('mainEntity', [])), 5)

    def test_product_app_page_renders_live_apk_and_desktop_tracker_downloads(self):
        """
        When production APK and Windows Desktop Tracker artifacts exist on disk,
        /app/ renders direct binary download links, versions, file sizes, release notes,
        installation guides, and SHA-256 verification.
        """
        built_dt = timezone.make_aware(datetime(2026, 12, 8, 10, 30))
        mock_apk = {
            'available': True,
            'version': '2.5.0',
            'version_code': 38,
            'size_bytes': 50423049,
            'size_bytes_display': '50,423,049',
            'size_mb': 48.1,
            'built_at': built_dt,
            'file_name': 'vaani-caller-2.5.0-38.apk',
            'download_url': '/app/download/releases/vaani-caller-2.5.0-38.apk',
            'stable_download_url': '/app/download/vaani-caller.apk',
            'sha256': 'd4402f3954c7068a3b51d594c370e23d3ed842d3cd2266980982ea1ee58fd460',
            'release_notes': ['Poco / Xiaomi recording discovery fix'],
            'min_os': 'Android 8.0+',
        }
        mock_desktop = {
            'available': True,
            'version': '1.3.1',
            'size_bytes': 17006243,
            'size_bytes_display': '17,006,243',
            'size_mb': 16.2,
            'built_at': built_dt,
            'file_name': 'VaaniTrackerSetup-1.3.1.exe',
            'download_url': '/app/download/releases/VaaniTrackerSetup-1.3.1.exe',
            'stable_download_url': '/app/download/VaaniTrackerSetup.exe',
            'sha256': 'df3fa389d4a70f7d3a2ae82d2d1dc1e3d22cc495bc3452151614a88af7cfeb2a',
            'release_notes': ['High-DPI Windows scaling fix & 12:00 AM IST midnight auto-end'],
            'min_os': 'Windows 10 / 11 (64-bit)',
        }
        with patch('apps.web.marketing_views._apk_info', return_value=mock_apk), patch(
            'apps.web.marketing_views._desktop_tracker_info', return_value=mock_desktop
        ):
            response = self.client.get(
                '/app/',
                HTTP_USER_AGENT='Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0',
            )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        self.assertIn('Download Caller APK (48.1 MB)', content)
        self.assertIn('href="/app/download/releases/vaani-caller-2.5.0-38.apk"', content)
        self.assertIn('href="/app/download/vaani-caller.apk"', content)
        self.assertIn('Download Windows Installer (16.2 MB)', content)
        self.assertIn('href="/app/download/releases/VaaniTrackerSetup-1.3.1.exe"', content)
        self.assertIn('href="/app/download/VaaniTrackerSetup.exe"', content)
        self.assertIn('v1.3.1 Latest', content)
        self.assertIn('v2.5.0 (Build 38)', content)
        self.assertIn('SHA-256: df3fa389d4a70f7d3a2ae82d', content)
        self.assertIn('SHA-256: d4402f3954c7068a3b51d594', content)
        self.assertIn('Windows 11 Error 4551', content)
        self.assertIn('Poco / Xiaomi recording discovery fix', content)
        self.assertIn('High-DPI Windows scaling fix', content)

    def test_product_app_device_first_ordering_and_legacy_download_redirect(self):
        """
        Verify /app/ automatically puts Android Caller App first for mobile visitors
        and Windows Desktop Tracker first for desktop visitors, supports ?platform= overrides,
        emits Vary headers, and /app/download/ permanently redirects to /app/#download-hub.
        """
        mobile_ua = 'Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Mobile Safari/537.36'
        desktop_ua = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36'

        # 1. Mobile visitor -> Android card rendered FIRST in DOM
        mob_resp = self.client.get('/app/', HTTP_USER_AGENT=mobile_ua)
        self.assertEqual(mob_resp.status_code, 200)
        mob_html = mob_resp.content.decode('utf-8')
        self.assertIn('data-recommended-platform="mobile"', mob_html)
        self.assertLess(
            mob_html.index('data-platform-card="mobile"'),
            mob_html.index('data-platform-card="desktop"'),
        )
        self.assertIn('User-Agent', mob_resp.get('Vary', ''))

        # 2. Desktop visitor -> Desktop Tracker card rendered FIRST in DOM
        desk_resp = self.client.get('/app/', HTTP_USER_AGENT=desktop_ua)
        self.assertEqual(desk_resp.status_code, 200)
        desk_html = desk_resp.content.decode('utf-8')
        self.assertIn('data-recommended-platform="desktop"', desk_html)
        self.assertLess(
            desk_html.index('data-platform-card="desktop"'),
            desk_html.index('data-platform-card="mobile"'),
        )

        # 3. Explicit ?platform= override works regardless of UA
        override_resp = self.client.get('/app/?platform=mobile', HTTP_USER_AGENT=desktop_ua)
        override_html = override_resp.content.decode('utf-8')
        self.assertIn('data-recommended-platform="mobile"', override_html)
        self.assertLess(
            override_html.index('data-platform-card="mobile"'),
            override_html.index('data-platform-card="desktop"'),
        )

        # 4. Legacy /app/download/ permanently redirects to unified /app/#download-hub
        redir_resp = self.client.get('/app/download/')
        self.assertEqual(redir_resp.status_code, 301)
        self.assertEqual(redir_resp['Location'], '/app/#download-hub')

        redir_desk = self.client.get('/app/download/?platform=desktop')
        self.assertEqual(redir_desk.status_code, 301)
        self.assertEqual(redir_desk['Location'], '/app/?platform=desktop#download-hub')

    def test_book_demo_valid_json_submission(self):
        """
        Verify anonymous user can submit a valid demo booking request via JSON.
        """
        payload = {
            'name': 'Priya Sharma',
            'company': 'Apex Education Partners',
            'phone': '+91 9876543210',
            'email': 'priya@apexedu.com',
            'employees': '11-50',
            'message': 'We manage 25 student counsellors and need automated callback alerts.',
        }
        response = self.client.post(
            reverse('web:book-demo'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertIn('received', data['message'])

        lead = Lead.objects.filter(email='priya@apexedu.com').first()
        self.assertIsNotNone(lead)
        self.assertEqual(lead.name, 'Priya Sharma')
        self.assertEqual(lead.source, 'vaani_demo_request')
        self.assertEqual(lead.campaign, 'SaaS Website Demo Booking')
        self.assertIn('Apex Education Partners', lead.notes)
        self.assertIn('11-50', lead.notes)

    def test_book_demo_missing_fields_validation(self):
        """
        Verify required fields validation: name, company, phone, email, employees.
        """
        payload = {
            'name': '',
            'company': '',
            'phone': '',
            'email': '',
            'employees': '',
        }
        response = self.client.post(
            reverse('web:book-demo'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertFalse(data['success'])
        for field in ('name', 'company', 'phone', 'email', 'employees'):
            self.assertIn(field, data['errors'])

    def test_book_demo_invalid_email_validation(self):
        """
        Verify email format validation rejects malformed emails.
        """
        payload = {
            'name': 'Aarav Patel',
            'company': 'Global Admissions',
            'phone': '9876543210',
            'email': 'invalid-email-address',
            'employees': '1-10',
        }
        response = self.client.post(
            reverse('web:book-demo'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('email', response.json()['errors'])

    def test_book_demo_invalid_phone_validation(self):
        """
        Verify phone validation requires at least 8 digits.
        """
        payload = {
            'name': 'Aarav Patel',
            'company': 'Global Admissions',
            'phone': '123',
            'email': 'aarav@global.com',
            'employees': '1-10',
        }
        response = self.client.post(
            reverse('web:book-demo'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('phone', response.json()['errors'])

    def test_book_demo_honeypot_spam_trap(self):
        """
        Verify bots filling the honeypot field are safely trapped without saving a Lead.
        """
        payload = {
            'name': 'Spam Bot',
            'company': 'Spam Co',
            'phone': '9999999999',
            'email': 'bot@spam.com',
            'employees': '1-10',
            'website_url': 'http://spam.example.com',
        }
        count_before = Lead.objects.count()
        response = self.client.post(
            reverse('web:book-demo'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Lead.objects.count(), count_before)

    def test_robots_txt_and_sitemap_xml(self):
        """
        Verify robots.txt and sitemap.xml return valid SEO directives and XML structure.
        """
        robots_resp = self.client.get('/robots.txt')
        self.assertEqual(robots_resp.status_code, 200)
        self.assertTrue(robots_resp['Content-Type'].startswith('text/plain'))
        robots_body = robots_resp.content.decode('utf-8')
        self.assertIn('Allow: /', robots_body)
        self.assertIn('Allow: /app/', robots_body)
        self.assertIn('Allow: /login/', robots_body)
        self.assertIn('Allow: /register/', robots_body)
        self.assertIn('Allow: /static/', robots_body)
        for path in (
            '/admin/',
            '/assistant/',
            '/dashboard/',
            '/recordings/',
            '/performance/',
            '/pc-tracking/',
            '/enquiry-calls/',
            '/employee-locations/',
            '/m/',
            '/errors/',
        ):
            self.assertIn(f'Disallow: {path}', robots_body)
        self.assertIn('Sitemap: http://testserver/sitemap.xml', robots_body)

        sitemap_resp = self.client.get('/sitemap.xml')
        self.assertEqual(sitemap_resp.status_code, 200)
        self.assertTrue(sitemap_resp['Content-Type'].startswith('application/xml'))
        xml_body = sitemap_resp.content.decode('utf-8')
        root = ET.fromstring(xml_body)
        ns = {'sm': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
        locs = [el.text for el in root.findall('sm:url/sm:loc', ns)]
        lastmods = [el.text for el in root.findall('sm:url/sm:lastmod', ns)]
        self.assertIn('http://testserver/', locs)
        self.assertIn('http://testserver/app/', locs)
        self.assertIn('http://testserver/login/', locs)
        self.assertIn('http://testserver/register/', locs)
        self.assertEqual(len(lastmods), len(locs))

    def test_public_auth_pages_seo_metadata_canonical_and_schema(self):
        """
        Verify /login/ and /register/ include unique titles, meta descriptions,
        self-referencing canonicals, Open Graph/Twitter Cards, single H1, WebP logos,
        and valid WebPage + BreadcrumbList JSON-LD with no accidental noindex.
        """
        expected_pages = [
            ('/login/', 'Sign In to Vaani CRM Workspace | Vaani', 'http://testserver/login/'),
            ('/register/', 'Request Employee Access · Vaani CRM', 'http://testserver/register/'),
        ]
        seen_titles = set()
        seen_descriptions = set()
        for path, title, canonical in expected_pages:
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200)
                html = resp.content.decode('utf-8')
                self.assertIn(f'<title>{title}</title>', html)
                self.assertIn(f'<link rel="canonical" href="{canonical}">', html)
                self.assertIn('name="robots" content="index, follow"', html)
                self.assertNotIn('noindex', html.lower())
                self.assertIn('property="og:title"', html)
                self.assertIn('property="og:description"', html)
                self.assertIn('property="og:image"', html)
                self.assertIn(f'property="og:url" content="{canonical}"', html)
                self.assertIn('name="twitter:card" content="summary_large_image"', html)
                self.assertIn('vaani-mark-96.webp', html)
                self.assertEqual(len(re.findall(r'<h1\b', html)), 1)

                desc_match = re.search(r'<meta\s+name="description"\s+content="([^"]+)"', html)
                self.assertIsNotNone(desc_match)
                seen_titles.add(title)
                seen_descriptions.add(desc_match.group(1))

                blocks = _extract_jsonld_blocks(html)
                self.assertEqual(len(blocks), 1)
                types = {n.get('@type') for n in blocks[0].get('@graph', [])}
                self.assertTrue({'WebPage', 'BreadcrumbList'}.issubset(types))

        self.assertEqual(len(seen_titles), len(expected_pages))
        self.assertEqual(len(seen_descriptions), len(expected_pages))

    def test_private_workspace_and_error_pages_emit_noindex(self):
        """
        Verify private CRM pages and error pages carry noindex, nofollow
        and anonymous 404 responses offer public navigation links.
        """
        resp_404 = self.client.get('/this-route-does-not-exist-seo-check/')
        self.assertEqual(resp_404.status_code, 404)
        html_404 = resp_404.content.decode('utf-8')
        self.assertIn('name="robots" content="noindex, nofollow"', html_404)
        self.assertIn('href="/"', html_404)

        self.client.force_login(self.admin)
        resp_leads = self.client.get('/leads/')
        self.assertEqual(resp_leads.status_code, 200)
        html_leads = resp_leads.content.decode('utf-8')
        self.assertIn('name="robots" content="noindex, nofollow"', html_leads)
        self.assertIn('<link rel="canonical" href="http://testserver/leads/">', html_leads)
        self.assertEqual(len(re.findall(r'<h1\b', html_leads)), 1)

    def test_no_internal_crm_leak_to_anonymous(self):
        """
        Verify anonymous visitors cannot access internal CRM data or endpoints.
        """
        for internal_url in [
            '/leads/',
            '/calls/',
            '/recordings/',
            '/team/',
            '/performance/',
            '/attendance/',
            '/payroll/',
        ]:
            with self.subTest(url=internal_url):
                resp = self.client.get(internal_url)
                self.assertIn(resp.status_code, [302, 401, 403])

    def test_work_email_login_and_favicon_route(self):
        """Verify /login/ accepts Work Email as well as username and /favicon.ico never 404s."""
        resp = self.client.post('/login/', {
            'username': 'admin@vaani.com',
            'password': 'TestPassword123!',
        })
        self.assertEqual(resp.status_code, 302)
        fav = self.client.get('/favicon.ico')
        self.assertIn(fav.status_code, [200, 301, 302])
