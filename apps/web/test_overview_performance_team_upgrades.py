from datetime import timedelta
from decimal import Decimal
import uuid

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.activity.models import (
    DesktopDailySummary,
    DesktopDevice,
    EmployeeOfficeAssignment,
    OfficeLocation,
    WorkSession,
)
from apps.calls.models import Call, CallRecording
from apps.leads.counselor import AdmissionRequest
from apps.leads.models import Admission, Lead, Service, WhatsAppActivity
from apps.messaging.models import MessageLog
from apps.web.models import Project, WorkReport
from apps.web.test_analytics import ALL_24_TOP_LEVEL_KEYS


class OverviewPerformanceTeamUpgradesTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.now = timezone.now()
        self.today = timezone.localdate(self.now)

        self.admin = User.objects.create_user(
            username='upgrade_admin',
            password='password123',
            role=User.Role.ADMIN,
            first_name='Aarav',
            last_name='Admin',
        )
        self.caller1 = User.objects.create_user(
            username='upgrade_caller1',
            password='password123',
            role=User.Role.CALLER,
            first_name='Priya',
            last_name='Sharma',
            designation='Senior Counselor',
        )
        self.caller2 = User.objects.create_user(
            username='upgrade_caller2',
            password='password123',
            role=User.Role.CALLER,
            first_name='Rohan',
            last_name='Verma',
        )
        self.dual_emp = User.objects.create_user(
            username='upgrade_dual',
            password='password123',
            role=User.Role.EMPLOYEE,
            can_act_as_caller=True,
            first_name='Meera',
            last_name='Dual',
        )
        self.it_emp = User.objects.create_user(
            username='upgrade_it',
            password='password123',
            role=User.Role.IT,
            first_name='Karan',
            last_name='Tech',
        )

        # Branch assignment
        self.branch = OfficeLocation.objects.create(
            name='Kolkata HQ',
            code='KOL-HQ',
            latitude=Decimal('22.572646'),
            longitude=Decimal('88.363895'),
        )
        EmployeeOfficeAssignment.objects.create(
            user=self.caller1,
            office=self.branch,
            is_primary=True,
            is_active=True,
        )

        self.service, _ = Service.objects.get_or_create(
            code='MBBS_UPG',
            defaults={'name': 'MBBS Abroad', 'is_active': True},
        )

        # Leads (including Hot AI lead)
        self.lead_hot = Lead.objects.create(
            name='Ananya Roy',
            phone='9876500001',
            service=self.service.name,
            service_type=self.service,
            assigned_caller=self.caller1,
            source='website',
            status=Lead.Status.INTERESTED,
            ai_score=88,
            ai_temperature=Lead.Temperature.HOT,
        )
        self.lead_other = Lead.objects.create(
            name='Vikram Das',
            phone='9876500002',
            service=self.service.name,
            service_type=self.service,
            assigned_caller=self.caller2,
            source='direct',
            status=Lead.Status.PENDING,
            ai_score=35,
            ai_temperature=Lead.Temperature.COLD,
        )

        # Outgoing, Incoming, and External calls for caller1 + Incoming for caller2
        self.call_out = Call.objects.create(
            caller=self.caller1,
            lead=self.lead_hot,
            phone_number=self.lead_hot.phone,
            direction=Call.Direction.OUTBOUND,
            outcome=Call.Outcome.INTERESTED,
            started_at=self.now - timedelta(hours=2),
            ended_at=self.now - timedelta(hours=2) + timedelta(minutes=4),
            duration_seconds=240,
        )
        self.call_in = Call.objects.create(
            caller=self.caller1,
            lead=self.lead_hot,
            phone_number=self.lead_hot.phone,
            direction=Call.Direction.INBOUND,
            outcome=Call.Outcome.CALL_BACK,
            started_at=self.now - timedelta(hours=1),
            ended_at=self.now - timedelta(hours=1) + timedelta(minutes=3),
            duration_seconds=180,
        )
        self.call_ext = Call.objects.create(
            caller=self.caller1,
            lead=None,
            phone_number='9876599999',
            direction=Call.Direction.INBOUND,
            outcome=Call.Outcome.INTERESTED,
            started_at=self.now - timedelta(minutes=30),
            ended_at=self.now - timedelta(minutes=28),
            duration_seconds=120,
        )
        self.call_other = Call.objects.create(
            caller=self.caller2,
            lead=self.lead_other,
            phone_number=self.lead_other.phone,
            direction=Call.Direction.INBOUND,
            outcome=Call.Outcome.NO_ANSWER,
            started_at=self.now - timedelta(minutes=45),
            duration_seconds=0,
        )

        # Call recordings (1 AI-analyzed for caller1, 1 unanalyzed for caller2)
        self.rec_ai = CallRecording.objects.create(
            call=self.call_in,
            file=SimpleUploadedFile('in_call.m4a', b'fake-audio-1', content_type='audio/mp4'),
            duration_seconds=180,
            file_size=12,
            sha256='a' * 64,
            transcript_status=CallRecording.TranscriptStatus.COMPLETED,
            ai_summary='Student wants MBBS Russia admission details and fee breakdown.',
            ai_sentiment=CallRecording.Sentiment.POSITIVE,
            ai_objections=['Hostel budget'],
        )
        self.rec_other = CallRecording.objects.create(
            call=self.call_other,
            file=SimpleUploadedFile('other_call.m4a', b'fake-audio-2', content_type='audio/mp4'),
            duration_seconds=45,
            file_size=12,
            sha256='b' * 64,
            transcript_status=CallRecording.TranscriptStatus.PENDING,
        )

        # Messaging (WhatsApp handoff + Email MessageLog)
        WhatsAppActivity.objects.create(lead=self.lead_hot, user=self.caller1, message_snippet='MBBS details sent')
        MessageLog.objects.create(
            channel=MessageLog.Channel.EMAIL,
            direction=MessageLog.Direction.OUTBOUND,
            lead=self.lead_hot,
            recipient_email='ananya@example.com',
            subject='MBBS Brochure',
            body_text='Attached brochure.',
            status=MessageLog.Status.SENT,
            sent_by=self.caller1,
        )
        MessageLog.objects.create(
            channel=MessageLog.Channel.WHATSAPP,
            direction=MessageLog.Direction.OUTBOUND,
            lead=self.lead_other,
            recipient_phone=self.lead_other.phone,
            body_text='Hi from caller2',
            status=MessageLog.Status.SENT,
            sent_by=self.caller2,
        )

        # Pending AdmissionRequest for caller1 & caller2
        AdmissionRequest.objects.create(
            lead=self.lead_hot,
            counselor=self.caller1,
            message='Ready for MBBS admission review.',
            status=AdmissionRequest.Status.PENDING,
        )
        AdmissionRequest.objects.create(
            lead=self.lead_other,
            counselor=self.caller2,
            message='Pending seat confirmation.',
            status=AdmissionRequest.Status.PENDING,
        )

        # Active WorkSession + Online DesktopDevice + DesktopDailySummary + WorkReport + Project
        WorkSession.objects.create(
            user=self.caller1,
            date=self.today,
            started_at=self.now - timedelta(hours=3),
            status=WorkSession.Status.ACTIVE,
        )
        WorkSession.objects.create(
            user=self.it_emp,
            date=self.today,
            started_at=self.now - timedelta(hours=4),
            status=WorkSession.Status.ACTIVE,
        )
        DesktopDevice.objects.create(
            user=self.caller1,
            device_uuid=uuid.uuid4(),
            machine_name='PRIYA-PC',
            auth_token_hash='h' * 64,
            is_active=True,
            is_revoked=False,
            last_seen_at=self.now - timedelta(seconds=30),
        )
        DesktopDevice.objects.create(
            user=self.it_emp,
            device_uuid=uuid.uuid4(),
            machine_name='KARAN-DEV',
            auth_token_hash='i' * 64,
            is_active=True,
            is_revoked=False,
            last_seen_at=self.now - timedelta(seconds=20),
        )
        DesktopDailySummary.objects.create(
            user=self.caller1,
            date=self.today,
            total_active_seconds=7200,
            total_idle_seconds=600,
        )
        DesktopDailySummary.objects.create(
            user=self.it_emp,
            date=self.today,
            total_active_seconds=10800,
            total_idle_seconds=300,
        )
        WorkReport.objects.create(
            employee=self.it_emp,
            date=self.today,
            notes='Deployed analytics dashboard upgrades.',
        )
        Project.objects.create(
            title='CRM Portal Upgrade',
            employee=self.it_emp,
            status=Project.Status.COMPLETED,
        )
        Admission.objects.create(
            lead=self.lead_hot,
            caller=self.caller1,
            college='Kazan Federal University',
            course='MBBS',
            admission_date=self.today,
            fees=Decimal('45000.00'),
            created_by=self.admin,
        )

    def tearDown(self):
        for rec in (getattr(self, 'rec_ai', None), getattr(self, 'rec_other', None)):
            if rec and rec.file:
                rec.file.delete(save=False)
        super().tearDown()

    def test_analytics_overview_exact_24_keys_and_upgraded_metrics_and_isolation(self):
        # 1. Management view
        self.client.force_login(self.admin)
        resp = self.client.get('/api/v1/analytics/overview/?days=7')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(set(data.keys()), set(ALL_24_TOP_LEVEL_KEYS))

        kpis = data['kpis']
        self.assertEqual(kpis['calls']['value'], 4)
        self.assertEqual(kpis['calls']['outgoing'], 1)
        self.assertEqual(kpis['calls']['incoming'], 3)
        self.assertEqual(kpis['calls']['external'], 1)
        self.assertEqual(kpis['calls']['recordings'], 2)
        self.assertEqual(kpis['calls']['ai_analyzed'], 1)
        self.assertEqual(kpis['incoming_calls']['value'], 3)
        self.assertEqual(kpis['call_recordings']['value'], 2)
        self.assertEqual(kpis['call_recordings']['ai_analyzed'], 1)
        self.assertEqual(kpis['hot_leads']['value'], 1)
        self.assertEqual(kpis['messages_sent']['value'], 3)
        self.assertEqual(kpis['pending_admission_requests']['value'], 2)

        live = data['live_status']
        self.assertEqual(live['incoming_calls_today'], 3)
        self.assertEqual(live['recordings_today'], 2)
        self.assertEqual(live['ai_insights_today'], 1)
        self.assertEqual(live['desktop_online_devices'], 2)
        self.assertEqual(live['pending_admission_requests'], 2)

        self.assertIn('outgoing_values', data['call_trend'])
        self.assertIn('incoming_values', data['call_trend'])
        self.assertIn('recordings_values', data['call_trend'])

        priya_row = next(r for r in data['employee_performance'] if r['username'] == 'upgrade_caller1')
        self.assertEqual(priya_row['outgoing_calls'], 1)
        self.assertEqual(priya_row['inbound_calls'], 2)
        self.assertEqual(priya_row['recordings'], 1)
        self.assertEqual(priya_row['ai_recordings'], 1)
        self.assertEqual(priya_row['messages_sent'], 2)

        # 2. Scoped caller isolation
        self.client.force_login(self.caller1)
        resp_c1 = self.client.get('/api/v1/analytics/overview/?days=7')
        self.assertEqual(resp_c1.status_code, 200)
        c1_data = resp_c1.json()
        self.assertEqual(set(c1_data.keys()), set(ALL_24_TOP_LEVEL_KEYS))
        self.assertEqual(c1_data['kpis']['calls']['value'], 3)
        self.assertEqual(c1_data['kpis']['incoming_calls']['value'], 2)
        self.assertEqual(c1_data['kpis']['call_recordings']['value'], 1)
        self.assertEqual(c1_data['kpis']['messages_sent']['value'], 2)
        self.assertEqual(c1_data['live_status']['desktop_online_devices'], 1)
        self.assertEqual(c1_data['live_status']['pending_admission_requests'], 1)
        self.assertEqual(c1_data['live_status']['active_callers'], 1)

    def test_dashboard_html_renders_upgraded_overview_widgets(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('web:dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Incoming Calls')
        self.assertContains(resp, 'Call Recordings &amp; AI')
        self.assertContains(resp, 'Hot AI Leads')
        self.assertContains(resp, 'Messages / WhatsApp')
        self.assertContains(resp, 'Incoming Today')
        self.assertContains(resp, 'Recordings Today')
        self.assertContains(resp, 'PCs Online')
        self.assertContains(resp, 'Calls (Out / In)')

    def test_performance_page_renders_upgraded_fields_and_dual_role(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('web:performance'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Call Recordings &amp; AI')
        self.assertContains(resp, 'Calls (Out / In)')
        self.assertContains(resp, 'Meera Dual')
        self.assertContains(resp, 'Karan Tech')
        self.assertContains(resp, 'PC Active Time')
        self.assertContains(resp, '3h 0m')

    def test_team_and_caller_detail_pages_render_recordings_incoming_and_upgrades(self):
        self.client.force_login(self.admin)
        team_resp = self.client.get(reverse('web:team'))
        self.assertEqual(team_resp.status_code, 200)
        self.assertContains(team_resp, 'Priya Sharma')
        self.assertContains(team_resp, 'Meera Dual')
        self.assertContains(team_resp, 'Recordings (AI)')
        self.assertContains(team_resp, 'Active Shift')

        detail_resp = self.client.get(reverse('web:caller-detail', args=[self.caller1.pk]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, 'Kolkata HQ')
        self.assertContains(detail_resp, 'PRIYA-PC')
        self.assertContains(detail_resp, 'Recent Call Recordings &amp; AI Insights')
        self.assertContains(detail_resp, f'/calls/{self.call_in.pk}/recording/')
        self.assertContains(detail_resp, 'Student wants MBBS Russia admission details')
        self.assertContains(detail_resp, '1 objection')
        self.assertContains(detail_resp, 'Verified Attendance')
        self.assertContains(detail_resp, 'Desktop PC Activity')
        self.assertContains(detail_resp, 'Messaging &amp; Apostilles')
        self.assertContains(detail_resp, 'AI Score')

    def test_people_finance_and_employee_home_overviews(self):
        self.client.force_login(self.admin)
        people_resp = self.client.get(reverse('web:people-overview'))
        self.assertEqual(people_resp.status_code, 200)
        self.assertContains(people_resp, 'PCs Online &amp; Reports')
        self.assertContains(people_resp, 'Payment Attendance')
        self.assertContains(people_resp, 'Kolkata HQ')
        self.assertContains(people_resp, '✓ Submitted')

        fin_resp = self.client.get(reverse('web:finance-overview'))
        self.assertEqual(fin_resp.status_code, 200)
        self.assertContains(fin_resp, 'Recorded admission fees')
        self.assertContains(fin_resp, 'Attendance payment sheet')
        self.assertContains(fin_resp, '/attendance/?view=payroll')

        self.client.force_login(self.it_emp)
        emp_resp = self.client.get(reverse('web:employee-home'))
        self.assertEqual(emp_resp.status_code, 200)
        self.assertContains(emp_resp, "Today's Verified Shift")
        self.assertContains(emp_resp, 'Payable Days')
        self.assertContains(emp_resp, 'Desktop PC Today')
        self.assertContains(emp_resp, '✓ Submitted')

        self.client.force_login(self.dual_emp)
        dual_resp = self.client.get(reverse('web:employee-home'))
        self.assertEqual(dual_resp.status_code, 200)
        self.assertContains(dual_resp, "Today's Calls (Out / In)")
        self.assertContains(dual_resp, "Today's Recordings &amp; AI")
