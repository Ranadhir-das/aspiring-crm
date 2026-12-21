"""Phase 1 SaaS security, rate-limiting, performance, and DEMO_MODE hardening regression tests."""
import hashlib
import hmac
import json
import uuid
from datetime import timedelta

from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.accounts.models import CallerSession, User
from apps.leads.models import Counselling, Lead
from apps.messaging.models import ChannelConfig, MessageLog
from apps.messaging.rendering import build_tracked_click_url
from config.demo_guard import validate_demo_settings


class Phase1SaaSHardeningTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user(
            username='sec_admin', password='Password123!', role=User.Role.ADMIN
        )
        self.caller = User.objects.create_user(
            username='sec_caller', password='Password123!', role=User.Role.CALLER
        )
        self.employee = User.objects.create_user(
            username='sec_emp', password='Password123!', role=User.Role.EMPLOYEE
        )
        self.it_user = User.objects.create_user(
            username='sec_it', password='Password123!', role=User.Role.IT
        )
        self.lead = Lead.objects.create(
            name='Protected Lead', phone='9876543210', assigned_caller=self.caller, source='Website'
        )
        self.counselling = Counselling.objects.create(
            lead=self.lead, caller=self.caller, created_by=self.caller, notes='Sensitive PII'
        )

    def test_1_email_click_redirect_blocks_open_redirect_and_accepts_signed_url(self):
        # 1. Unknown tracking token must be rejected (400), never 302
        resp_unknown = self.client.get(f'/m/c/{uuid.uuid4()}/?u=https://evil.example/phish')
        self.assertEqual(resp_unknown.status_code, 400)

        # 2. Valid token without valid HMAC signature must be rejected (403)
        log = MessageLog.objects.create(
            channel=ChannelConfig.Channel.EMAIL,
            recipient_email='lead@example.com',
            status=MessageLog.Status.SENT,
        )
        resp_unsigned = self.client.get(f'/m/c/{log.tracking_token}/?u=https://evil.example/phish')
        self.assertEqual(resp_unsigned.status_code, 403)

        # 3. Valid HMAC-signed tracked URL succeeds and increments click_count
        signed_url = build_tracked_click_url('https://demo.vaaniapp.co.in', log.tracking_token, 'https://vaaniapp.co.in/app/')
        path_and_qs = signed_url.replace('https://demo.vaaniapp.co.in', '')
        resp_ok = self.client.get(path_and_qs)
        self.assertEqual(resp_ok.status_code, 302)
        self.assertEqual(resp_ok['Location'], 'https://vaaniapp.co.in/app/')
        log.refresh_from_db()
        self.assertEqual(log.click_count, 1)

    @override_settings(WHATSAPP_APP_SECRET='')
    def test_2_meta_whatsapp_webhook_fails_closed_when_secret_missing(self):
        ChannelConfig.objects.update_or_create(
            channel=ChannelConfig.Channel.WHATSAPP,
            defaults={'provider': 'meta_cloud', 'credentials': {}},
        )
        payload = json.dumps({'entry': []}).encode('utf-8')
        resp = self.client.post('/api/v1/messaging/webhooks/whatsapp/', data=payload, content_type='application/json')
        self.assertEqual(resp.status_code, 403)

        # Valid signature succeeds when secret is configured
        secret = 'super-secret-meta-key'
        with override_settings(WHATSAPP_APP_SECRET=secret):
            sig = 'sha256=' + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
            resp_ok = self.client.post(
                '/api/v1/messaging/webhooks/whatsapp/',
                data=payload,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=sig,
            )
            self.assertEqual(resp_ok.status_code, 200)

    def _make_verified_session(self, user):
        now = timezone.now()
        return CallerSession.objects.create(
            caller=user,
            verified_at=now,
            expires_at=now + timedelta(hours=8),
        )

    def test_3_mobile_counselling_blocks_non_caller_non_management_roles(self):
        for role_user in (self.employee, self.it_user):
            self._make_verified_session(role_user)
            token, _ = Token.objects.get_or_create(user=role_user)
            api = APIClient()
            api.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')
            get_resp = api.get('/api/v1/mobile/counselling/')
            self.assertEqual(get_resp.status_code, 403, f'{role_user.role} must not read counselling PII')
            post_resp = api.post('/api/v1/mobile/counselling/', {
                'lead_id': self.lead.id,
                'college': 'Injected',
                'notes': 'IDOR attempt',
            }, format='json')
            self.assertEqual(post_resp.status_code, 403, f'{role_user.role} must not mutate Lead via counselling')

        # Caller CAN access their own counselling records
        self._make_verified_session(self.caller)
        caller_token, _ = Token.objects.get_or_create(user=self.caller)
        caller_api = APIClient()
        caller_api.credentials(HTTP_AUTHORIZATION=f'Token {caller_token.key}')
        self.assertEqual(caller_api.get('/api/v1/mobile/counselling/').status_code, 200)

    def test_4_webview_sso_ticket_single_use_and_verified_session_required(self):
        # Caller without active CallerSession is blocked from legacy token SSO bridge
        caller_token, _ = Token.objects.get_or_create(user=self.caller)
        resp_unverified = self.client.get(f'/api/v1/auth/webview-bridge/?token={caller_token.key}&next=/leads/')
        self.assertEqual(resp_unverified.status_code, 403)

        # Admin with active verified session mints a single-use ticket via POST /api/v1/auth/webview-ticket/
        self._make_verified_session(self.admin)
        admin_token, _ = Token.objects.get_or_create(user=self.admin)
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f'Token {admin_token.key}')
        ticket_resp = api.post('/api/v1/auth/webview-ticket/')
        self.assertEqual(ticket_resp.status_code, 200)
        ticket = ticket_resp.json()['ticket']

        # First redemption succeeds; replay fails with 403
        r1 = self.client.get(f'/api/v1/auth/webview-bridge/?ticket={ticket}&next=/leads/')
        self.assertEqual(r1.status_code, 302)
        self.assertEqual(r1['Location'], '/leads/')
        r2 = self.client.get(f'/api/v1/auth/webview-bridge/?ticket={ticket}&next=/leads/')
        self.assertEqual(r2.status_code, 403)

    def test_5_rate_limits_enforce_429_on_web_login_and_book_demo(self):
        # Book demo limit: 10/hour per IP -> 11th returns 429
        for i in range(10):
            resp = self.client.post(
                '/book-demo/',
                data=json.dumps({'website_url': 'bot'}),
                content_type='application/json',
            )
            self.assertEqual(resp.status_code, 200)
        resp_11 = self.client.post(
            '/book-demo/',
            data=json.dumps({'website_url': 'bot'}),
            content_type='application/json',
        )
        self.assertEqual(resp_11.status_code, 429)
        self.assertIn('Retry-After', resp_11)

        # Web login account burst limit: 12 attempts per 5 min -> 13th returns 429
        for i in range(12):
            resp = self.client.post('/login/', {'username': 'brute_user', 'password': 'wrong'})
            self.assertEqual(resp.status_code, 200)
        resp_13 = self.client.post('/login/', {'username': 'brute_user', 'password': 'wrong'})
        self.assertEqual(resp_13.status_code, 429)

    def test_6_analytics_overview_cache_and_grouped_source_matrix(self):
        self.client.force_login(self.admin)
        r1 = self.client.get('/api/v1/analytics/overview/?days=30')
        self.assertEqual(r1.status_code, 200)
        data1 = r1.json()
        self.assertIn('source_matrix', data1)
        # Second call hits Redis/LocMem cache directly
        with self.assertNumQueries(3):  # session + user auth + org lookup only (zero analytics queries!)
            r2 = self.client.get('/api/v1/analytics/overview/?days=30')
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()['kpis']['total_leads']['value'], data1['kpis']['total_leads']['value'])

    def test_7_demo_guard_blocks_production_db_and_host(self):
        bad_cfg = {
            'DEMO_MODE': True,
            'SECRET_KEY': 'a' * 40,
            'DATABASES': {'default': {'ENGINE': 'django.db.backends.postgresql', 'NAME': 'vaani', 'USER': 'vaani_user', 'HOST': '127.0.0.1'}},
            'ALLOWED_HOSTS': ['demo.vaaniapp.co.in'],
            'SESSION_COOKIE_NAME': 'vaani_demo_sessionid',
            'CSRF_COOKIE_NAME': 'vaani_demo_csrftoken',
            'CACHE_KEY_PREFIX': 'vaani_demo',
            'MEDIA_ROOT': '/opt/vaani-demo/media',
            'STATIC_ROOT': '/opt/vaani-demo/staticfiles',
        }
        with self.assertRaises(ImproperlyConfigured):
            validate_demo_settings(bad_cfg)

    def test_8_client_demo_showcase_seeder_populates_all_modules_idempotently(self):
        from django.utils import timezone
        from apps.leads.models import Service
        from apps.web.demo_showcase_seeder import seed_client_demo_showcase
        from apps.quizzes.models import Quiz, QuizAttempt, QuizProctorEvent
        from apps.messaging.models import Campaign, MessageLog, MessageTemplate
        from apps.calls.models import CallRecording, IncomingEnquiryCall
        from apps.activity.models import DesktopDailySummary, DesktopDevice

        users = {
            'demo_admin': User.objects.create_user(username='demo_admin', password='DemoPassword123!', role=User.Role.ADMIN),
            'demo_manager': User.objects.create_user(username='demo_manager', password='DemoPassword123!', role=User.Role.MANAGER),
            'demo_caller1': User.objects.create_user(username='demo_caller1', password='DemoPassword123!', role=User.Role.CALLER),
            'demo_caller2': User.objects.create_user(username='demo_caller2', password='DemoPassword123!', role=User.Role.CALLER),
            'demo_counselor1': User.objects.create_user(username='demo_counselor1', password='DemoPassword123!', role=User.Role.COUNSELOR),
            'demo_employee1': User.objects.create_user(username='demo_employee1', password='DemoPassword123!', role=User.Role.EMPLOYEE),
            'demo_it_lead': User.objects.create_user(username='demo_it_lead', password='DemoPassword123!', role=User.Role.IT, is_it_team_lead=True),
        }
        services = {
            code: Service.objects.get_or_create(code=code, defaults={'name': code, 'is_active': True})[0]
            for code in ('MBBS_ABROAD', 'MBBS_INDIA', 'STUDY_ABROAD', 'APOSTILLE')
        }
        today = timezone.localdate()
        res1 = seed_client_demo_showcase(users, services, today, 'DemoPassword123!')
        self.assertGreaterEqual(res1['quizzes'], 2)
        self.assertGreaterEqual(res1['quiz_attempts'], 4)
        self.assertGreaterEqual(res1['quiz_proctor_events'], 14)
        self.assertGreaterEqual(res1['msg_campaigns'], 3)
        self.assertGreaterEqual(res1['msg_logs'], 30)
        self.assertGreaterEqual(res1['desktop_devices'], 4)
        self.assertGreaterEqual(res1['desktop_summaries'], 16)
        self.assertGreaterEqual(IncomingEnquiryCall.objects.count(), 8)
        self.assertGreaterEqual(CallRecording.objects.filter(transcript_status='COMPLETED').count(), 8)

        # Idempotent re-run must not duplicate campaigns, quizzes, or enquiries
        before_q = Quiz.objects.count()
        before_c = Campaign.objects.count()
        before_e = IncomingEnquiryCall.objects.count()
        seed_client_demo_showcase(users, services, today, 'DemoPassword123!')
        self.assertEqual(Quiz.objects.count(), before_q)
        self.assertEqual(Campaign.objects.count(), before_c)
        self.assertEqual(IncomingEnquiryCall.objects.count(), before_e)

