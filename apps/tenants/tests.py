"""Comprehensive Multi-Tenant SaaS Isolation, Crypto, Phone Identity, Quota & Manual Billing Tests."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from apps.activity.models import ActivityCategory
from apps.billing.entitlements import (
    activate_subscription_manually,
    check_seat_limit,
    extend_trial,
    has_feature,
    reactivate_organization,
    seed_default_plans,
    suspend_organization,
)
from apps.billing.models import BillingAuditLog, Plan, PlanUpgradeRequest, SubscriptionInvoice
from apps.calls.models import Call
from apps.calls.phone import matching_lead
from apps.chat.models import ChatChannel
from apps.leads.models import Lead, Service, WebsiteSource
from apps.leads.utils import find_duplicate_lead
from apps.messaging.models import ChannelConfig
from apps.tenants.context import organization_scope
from apps.tenants.crypto import ENC_PREFIX
from apps.tenants.models import Organization
from apps.tenants.provisioning import provision_organization
from apps.web.models import Holiday

User = get_user_model()


@override_settings(ALLOWED_HOSTS=['*'])
class VaaniMultiTenantAndBillingTests(TestCase):
    def setUp(self):
        cache.clear()
        seed_default_plans()
        self.superuser = User.objects.create_superuser(
            username='platform_super',
            email='ops@vaaniapp.co.in',
            password='SuperStrongPassword123!',
            role=User.Role.SUPER_ADMIN,
        )
        self.org_a, self.owner_a, self.sub_a = provision_organization(
            name='Acme Admissions',
            slug='acme-edu',
            owner_email='owner@acme.test',
            owner_password='AcmePassword123!',
            industry_preset=Organization.IndustryPreset.EDUCATION,
            plan_code='starter',
            trial_days=14,
        )
        self.org_b, self.owner_b, self.sub_b = provision_organization(
            name='Globex Consultants',
            slug='globex-b2b',
            owner_email='owner@globex.test',
            owner_password='GlobexPassword123!',
            industry_preset=Organization.IndustryPreset.B2B_SERVICES,
            plan_code='growth',
            trial_days=14,
        )

    def test_1_identical_tenant_codes_channels_holidays_and_web_isolation(self):
        # Both orgs can independently own identical Service codes, ChatChannel("General"), Holidays & Leads
        with organization_scope(self.org_a):
            Service.objects.get_or_create(organization=self.org_a, code='SHARED_CODE', defaults={'name': 'Acme Shared'})
            Holiday.objects.create(organization=self.org_a, name='Acme Day', date=timezone.localdate())
            lead_a = Lead.objects.create(organization=self.org_a, name='Acme Secret Student', phone='9830123456')

        with organization_scope(self.org_b):
            Service.objects.get_or_create(organization=self.org_b, code='SHARED_CODE', defaults={'name': 'Globex Shared'})
            Holiday.objects.create(organization=self.org_b, name='Globex Day', date=timezone.localdate())
            lead_b = Lead.objects.create(organization=self.org_b, name='Globex Secret Client', phone='9830123456')

        self.assertNotEqual(lead_a.pk, lead_b.pk)
        self.assertEqual(ChatChannel.all_objects.filter(name='General').count(), 3)  # default + acme + globex

        # ChatChannel.visible_to isolates GENERAL channel strictly to user's own org
        vis_a = list(ChatChannel.visible_to(self.owner_a).values_list('organization_id', flat=True))
        self.assertEqual(set(vis_a), {self.org_a.pk})

        # Web views strictly isolate Leads and Employees between Org A and Org B
        client_a = Client(HTTP_HOST='acme-edu.vaaniapp.co.in', secure=True)
        client_a.force_login(self.owner_a)

        resp_leads = client_a.get('/leads/', secure=True)
        self.assertEqual(resp_leads.status_code, 200)
        html = resp_leads.content.decode('utf-8')
        self.assertIn('Acme Secret Student', html)
        self.assertNotIn('Globex Secret Client', html)

        # Direct URL access to Org B's Lead detail returns 404 (not leaked!)
        resp_other_lead = client_a.get(f'/leads/{lead_b.pk}/', secure=True)
        self.assertEqual(resp_other_lead.status_code, 404)

        # Employee directory only shows Org A's users
        resp_emp = client_a.get('/employees/', secure=True)
        self.assertEqual(resp_emp.status_code, 200)
        emp_html = resp_emp.content.decode('utf-8')
        self.assertIn(self.owner_a.username, emp_html)
        self.assertNotIn(self.owner_b.username, emp_html)

    def test_2_cross_tenant_header_and_subdomain_spoofing_blocked(self):
        client_a = Client(HTTP_HOST='acme-edu.vaaniapp.co.in', secure=True)
        client_a.force_login(self.owner_a)

        # Attempting to spoof Org B via X-Workspace-Slug header must return 403 Forbidden
        r_api = client_a.get('/api/v1/leads/', HTTP_X_WORKSPACE_SLUG='globex-b2b', secure=True)
        self.assertEqual(r_api.status_code, 403)

        # Attempting to visit Org B's subdomain while authenticated as Org A must return 403 Forbidden
        client_spoof = Client(HTTP_HOST='globex-b2b.vaaniapp.co.in', secure=True)
        client_spoof.force_login(self.owner_a)
        r_web = client_spoof.get('/dashboard/', secure=True)
        self.assertEqual(r_web.status_code, 403)

    def test_3_workspace_discovery_api_active_unknown_and_suspended(self):
        c = Client(secure=True)
        r_ok = c.get('/api/v1/public/workspaces/resolve/?slug=acme-edu', secure=True)
        self.assertEqual(r_ok.status_code, 200)
        data = r_ok.json()
        self.assertEqual(data['workspace_slug'], 'acme-edu')
        self.assertEqual(data['company_name'], 'Acme Admissions')
        self.assertIn('acme-edu.vaaniapp.co.in', data['api_base_url'])

        r_404 = c.get('/api/v1/public/workspaces/resolve/?slug=does-not-exist', secure=True)
        self.assertEqual(r_404.status_code, 404)

        suspend_organization(self.org_b, self.superuser, reason='Unpaid renewal')
        r_susp = c.get('/api/v1/public/workspaces/resolve/?slug=globex-b2b', secure=True)
        self.assertEqual(r_susp.status_code, 403)
        self.assertEqual(r_susp.json().get('code'), 'WORKSPACE_SUSPENDED')

    def test_4_channel_config_fernet_encryption_at_rest(self):
        with organization_scope(self.org_a):
            cfg, _ = ChannelConfig.objects.update_or_create(
                organization=self.org_a,
                channel=ChannelConfig.Channel.WHATSAPP,
                defaults={
                    'provider': ChannelConfig.Provider.WA_META_CLOUD,
                    'credentials': {
                        'access_token': 'EAAG-SUPER-SECRET-TOKEN-999',
                        'app_secret': 'meta-app-secret-xyz',
                        'sender_label': 'visible-label',
                    },
                },
            )
            cfg.refresh_from_db()
            # Raw stored DB values MUST be encrypted with Fernet enc:v1: prefix
            self.assertTrue(cfg.credentials['access_token'].startswith(ENC_PREFIX))
            self.assertTrue(cfg.credentials['app_secret'].startswith(ENC_PREFIX))
            self.assertNotIn('EAAG-SUPER-SECRET', cfg.credentials['access_token'])
            self.assertEqual(cfg.credentials['sender_label'], 'visible-label')
            # Transparent decryption via get_credential()
            self.assertEqual(cfg.get_credential('access_token'), 'EAAG-SUPER-SECRET-TOKEN-999')
            self.assertEqual(cfg.get_credential('app_secret'), 'meta-app-secret-xyz')

    def test_5_indexed_phone_identity_duplicate_and_call_matching_scoped_per_org(self):
        with organization_scope(self.org_a):
            lead_a_mob = Lead.objects.create(organization=self.org_a, name='A Mob', phone='+91 98301-55555')
            lead_a_land = Lead.objects.create(organization=self.org_a, name='A Landline', phone='03324809914')
            call_a = Call.objects.create(
                organization=self.org_a, lead=lead_a_land, caller=self.owner_a,
                phone_number='033-2480-9914', started_at=timezone.now(),
            )
        with organization_scope(self.org_b):
            lead_b_mob = Lead.objects.create(organization=self.org_b, name='B Mob', phone='9830155555')

        self.assertEqual(lead_a_mob.phone_identity, '9830155555')
        self.assertEqual(lead_a_land.phone_identity, '3324809914')
        self.assertEqual(call_a.phone_identity, '3324809914')

        # Duplicate search & call matching strictly return each tenant's own lead
        self.assertEqual(find_duplicate_lead('9830155555', organization=self.org_a).pk, lead_a_mob.pk)
        self.assertEqual(find_duplicate_lead('9830155555', organization=self.org_b).pk, lead_b_mob.pk)
        self.assertEqual(matching_lead('+919830155555', self.owner_a).pk, lead_a_mob.pk)
        self.assertEqual(matching_lead('+919830155555', self.owner_b).pk, lead_b_mob.pk)

    def test_6_manual_billing_seat_limits_feature_gates_gst_invoice_and_suspension(self):
        # Org A starts on Starter (10 seats, quizzes=False, messaging=False)
        self.assertFalse(has_feature(self.org_a, 'quizzes'))
        self.assertTrue(has_feature(self.org_b, 'quizzes'))

        # Create 9 more active employees in Org A to reach 10/10 Starter seat cap
        for i in range(9):
            User.objects.create_user(
                username=f'acme_emp_{i}',
                password='Password123!',
                role=User.Role.CALLER,
                organization=self.org_a,
                is_active=True,
            )
        ok_11, used, limit = check_seat_limit(self.org_a, additional=1)
        self.assertFalse(ok_11)
        self.assertEqual((used, limit), (10, 10))

        # Tenant admin CANNOT access Platform Super-Admin console
        client_a = Client(HTTP_HOST='acme-edu.vaaniapp.co.in', secure=True)
        client_a.force_login(self.owner_a)
        self.assertEqual(client_a.get('/platform-admin/', secure=True).status_code, 403)
        self.assertEqual(client_a.get('/billing/', secure=True).status_code, 200)

        # Platform Super-Admin manually activates Growth plan (50 seats, quizzes=True) & issues Paid GST Invoice
        growth = Plan.objects.get(code='growth')
        sub, inv = activate_subscription_manually(
            org=self.org_a,
            plan=growth,
            actor=self.superuser,
            billing_cycle='MONTHLY',
            payment_reference='UTR9988776655',
            note='Verified UPI payment',
        )
        self.org_a.refresh_from_db()
        self.assertEqual(self.org_a.status, Organization.Status.ACTIVE)
        self.assertTrue(has_feature(self.org_a, 'quizzes'))
        ok_after, _, limit_after = check_seat_limit(self.org_a, additional=1)
        self.assertTrue(ok_after)
        self.assertEqual(limit_after, 50)

        # Verify 18% GST Invoice math (₹5999 + 18% = ₹7078.82)
        self.assertIsNotNone(inv)
        self.assertEqual(inv.subtotal_inr, Decimal('5999.00'))
        self.assertEqual(inv.gst_amount_inr, Decimal('1079.82'))
        self.assertEqual(inv.total_inr, Decimal('7078.82'))
        self.assertEqual(inv.sac_code, '998314')

        # Org A owner can view own GST invoice; Org B owner gets 404 on Org A's invoice!
        self.assertEqual(client_a.get(f'/billing/invoices/{inv.pk}/', secure=True).status_code, 200)
        client_b = Client(HTTP_HOST='globex-b2b.vaaniapp.co.in', secure=True)
        client_b.force_login(self.owner_b)
        self.assertEqual(client_b.get(f'/billing/invoices/{inv.pk}/', secure=True).status_code, 404)

        # Platform Super-Admin dashboard renders 200 OK
        client_super = Client(HTTP_HOST='app.vaaniapp.co.in', secure=True)
        client_super.force_login(self.superuser)
        self.assertEqual(client_super.get('/platform-admin/', secure=True).status_code, 200)
        self.assertEqual(client_super.get(f'/platform-admin/orgs/{self.org_a.pk}/', secure=True).status_code, 200)

        # Suspension blocks /dashboard/ (HTTP 402) while keeping /billing/ accessible (HTTP 200)
        suspend_organization(self.org_a, self.superuser, reason='Overdue invoice')
        self.assertEqual(client_a.get('/dashboard/', secure=True).status_code, 402)
        self.assertEqual(client_a.get('/billing/', secure=True).status_code, 200)

        # Reactivation restores normal access immediately
        reactivate_organization(self.org_a, self.superuser, note='Settled')
        self.assertEqual(client_a.get('/dashboard/', secure=True).status_code, 200)
        self.assertGreaterEqual(BillingAuditLog.objects.filter(organization=self.org_a).count(), 3)

    def test_7_public_pricing_and_self_serve_trial_signup(self):
        c = Client(HTTP_HOST='app.vaaniapp.co.in', secure=True)
        self.assertEqual(c.get('/pricing/', secure=True).status_code, 200)
        self.assertEqual(c.get('/signup/', secure=True).status_code, 200)

        # Reserved slug 'demo' or 'www' must be rejected cleanly
        r_bad = c.post('/signup/', {
            'company_name': 'Fake Demo',
            'slug': 'demo',
            'industry_preset': 'EDUCATION',
            'plan_code': 'growth',
            'owner_first_name': 'Bad',
            'owner_email': 'bad@example.com',
            'password': 'StrongPassword123!',
        }, secure=True)
        self.assertEqual(r_bad.status_code, 200)
        self.assertFalse(Organization.objects.filter(name='Fake Demo').exists())

        # Valid self-serve signup provisions new tenant and logs owner in
        r_ok = c.post('/signup/', {
            'company_name': 'Zenith Overseas',
            'slug': 'zenith-overseas',
            'industry_preset': 'EDUCATION',
            'plan_code': 'growth',
            'owner_first_name': 'Riya',
            'owner_last_name': 'Sen',
            'owner_email': 'riya@zenith.test',
            'phone': '+919830099887',
            'password': 'ZenithPassword123!',
        }, secure=True)
        self.assertEqual(r_ok.status_code, 302)
        org_z = Organization.objects.get(slug='zenith-overseas')
        self.assertEqual(org_z.status, Organization.Status.TRIAL)
        self.assertGreaterEqual(Service.all_objects.filter(organization=org_z).count(), 3)
        self.assertTrue(ChatChannel.all_objects.filter(organization=org_z, name='General').exists())

    def test_8_public_website_api_key_routes_lead_into_correct_tenant(self):
        with organization_scope(self.org_b):
            srv_b = Service.objects.filter(organization=self.org_b).first()
            ws_b = WebsiteSource.objects.create(
                organization=self.org_b,
                name='Globex Landing Page',
                code='globex_lp',
                default_service=srv_b,
                is_active=True,
            )
            ws_b.allowed_services.add(srv_b)

        c = Client(HTTP_HOST='app.vaaniapp.co.in', secure=True)
        resp = c.post(
            '/api/v1/public/leads/',
            data={
                'name': 'Inbound Globex Prospect',
                'phone': '9830777888',
                'service': srv_b.code,
                'source': 'globex_lp',
            },
            content_type='application/json',
            HTTP_X_API_KEY=ws_b.api_key,
            secure=True,
        )
        self.assertEqual(resp.status_code, 202)
        lead_id = resp.json()['lead_id']
        created = Lead.all_objects.get(pk=lead_id)
        self.assertEqual(created.organization_id, self.org_b.pk)
        # Org A cannot see this lead!
        with organization_scope(self.org_a):
            self.assertFalse(Lead.objects.filter(pk=lead_id).exists())

    @override_settings(TENANT_POSTGRES_RLS_ENABLED=True)
    def test_9_central_portal_login_signup_and_rls_context_switching(self):
        # Central portal login on app.vaaniapp.co.in must authenticate any tenant user cleanly
        c = Client(HTTP_HOST='app.vaaniapp.co.in', secure=True)
        resp_login = c.post(
            '/login/',
            {'username': self.owner_b.username, 'password': 'GlobexPassword123!'},
            secure=True,
        )
        self.assertEqual(resp_login.status_code, 302)
        # Once logged in, authenticated central-portal request strictly scopes to Org B
        resp_leads = c.get('/leads/', secure=True)
        self.assertEqual(resp_leads.status_code, 200)
        self.assertEqual(resp_leads.get('X-Vaani-Workspace'), 'globex-b2b')

        # Central portal self-serve signup with TENANT_POSTGRES_RLS_ENABLED=True succeeds cleanly
        c_anon = Client(HTTP_HOST='app.vaaniapp.co.in', secure=True)
        resp_signup = c_anon.post('/signup/', {
            'company_name': 'Apex RLS Corp',
            'slug': 'apex-rls',
            'industry_preset': 'B2B_SERVICES',
            'plan_code': 'starter',
            'owner_first_name': 'Aarav',
            'owner_email': 'aarav@apexrls.test',
            'password': 'ApexRlsPassword123!',
        }, secure=True)
        self.assertEqual(resp_signup.status_code, 302)
        self.assertTrue(Organization.objects.filter(slug='apex-rls').exists())
