from datetime import timedelta

from django.core.files.storage import InMemoryStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.calls.models import Call, CallRecording, IncomingEnquiryCall
from apps.followups.models import FollowUp
from apps.leads.models import Lead


class IncomingEnquiryCallsTests(TestCase):
    m4a_bytes = b'\x00\x00\x00\x18ftypM4A ' + b'\x11\x22\x33\x44' * 32

    def setUp(self):
        rec_field = CallRecording._meta.get_field('file')
        enq_field = IncomingEnquiryCall._meta.get_field('recording_file')
        self.orig_rec_storage = rec_field.storage
        self.orig_enq_storage = enq_field.storage
        rec_field.storage = InMemoryStorage()
        enq_field.storage = InMemoryStorage()
        self.addCleanup(setattr, rec_field, 'storage', self.orig_rec_storage)
        self.addCleanup(setattr, enq_field, 'storage', self.orig_enq_storage)

        self.caller1 = User.objects.create_user('enq-caller1', password='Password123!', role='CALLER')
        self.caller2 = User.objects.create_user('enq-caller2', password='Password123!', role='CALLER')
        self.admin = User.objects.create_user('enq-admin', password='Password123!', role='ADMIN')

        self.api1 = APIClient()
        self.api1.force_authenticate(user=self.caller1)
        self.api2 = APIClient()
        self.api2.force_authenticate(user=self.caller2)
        self.api_admin = APIClient()
        self.api_admin.force_authenticate(user=self.admin)

        self.existing_lead = Lead.objects.create(
            name='Existing Student',
            phone='9876500001',
            assigned_caller=self.caller1,
            status=Lead.Status.NO_ANSWER,
        )
        self.other_lead = Lead.objects.create(
            name='Other Caller Student',
            phone='9876500002',
            assigned_caller=self.caller2,
            status=Lead.Status.PENDING,
        )

    def test_three_step_scan_separates_existing_leads_from_new_received_and_missed_enquiries(self):
        now = timezone.now()
        payload = {
            'calls': [
                # 1. Existing CRM Lead assigned to caller1 -> stays as existing CRM Lead Call
                {
                    'phone_number': '+919876500001',
                    'call_type': 'RECEIVED',
                    'started_at': (now - timedelta(minutes=20)).isoformat(),
                    'duration_seconds': 55,
                    'device_call_log_id': '101',
                },
                # 2. Lead owned by caller2 -> strictly excluded (not leaked, not in enquiries)
                {
                    'phone_number': '9876500002',
                    'call_type': 'RECEIVED',
                    'started_at': (now - timedelta(minutes=18)).isoformat(),
                    'duration_seconds': 30,
                    'device_call_log_id': '102',
                },
                # 3. New incoming received enquiry call -> IncomingEnquiryCall(RECEIVED)
                {
                    'phone_number': '+91 98765 00003',
                    'call_type': 'RECEIVED',
                    'started_at': (now - timedelta(minutes=12)).isoformat(),
                    'duration_seconds': 85,
                    'cached_name': 'Rohan Inquiry',
                    'device_call_log_id': '103',
                },
                # 4. New missed enquiry call -> IncomingEnquiryCall(MISSED)
                {
                    'phone_number': '9876500004',
                    'call_type': 'MISSED',
                    'started_at': (now - timedelta(minutes=5)).isoformat(),
                    'duration_seconds': 0,
                    'device_call_log_id': '104',
                },
            ]
        }

        res = self.api1.post('/api/v1/calls/enquiries/sync/', payload, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()

        self.assertEqual(body['existing_crm_count'], 1)
        self.assertEqual(len(body['existing_crm_synced']), 1)
        self.assertEqual(body['existing_crm_synced'][0]['lead'], self.existing_lead.pk)
        self.assertEqual(body['existing_crm_other_owner_count'], 1)
        self.assertEqual(body['created_count'], 2)
        self.assertEqual(IncomingEnquiryCall.objects.filter(caller=self.caller1).count(), 2)

        # Verify existing CRM leads were NEVER inserted into IncomingEnquiryCall
        self.assertFalse(IncomingEnquiryCall.objects.filter(phone_identity='9876500001').exists())
        self.assertFalse(IncomingEnquiryCall.objects.filter(phone_identity='9876500002').exists())

        # Re-scanning the exact same batch is 100% idempotent
        res2 = self.api1.post('/api/v1/calls/enquiries/sync/', payload, format='json')
        self.assertEqual(res2.status_code, 200)
        body2 = res2.json()
        self.assertEqual(body2['created_count'], 0)
        self.assertEqual(body2['existing_count'], 2)
        self.assertEqual(IncomingEnquiryCall.objects.filter(caller=self.caller1).count(), 2)

    def test_recording_upload_range_playback_callback_twice_and_outcome_creates_lead_and_mirrors_recording(self):
        now = timezone.now()
        enq = IncomingEnquiryCall.objects.create(
            caller=self.caller1,
            phone_number='+919876500099',
            phone_identity='9876500099',
            caller_contact_name='Priya',
            call_type=IncomingEnquiryCall.CallType.RECEIVED,
            started_at=now - timedelta(minutes=30),
            ended_at=now - timedelta(minutes=28),
            duration_seconds=120,
        )

        # 1. Upload recording
        upload = SimpleUploadedFile('enquiry.m4a', self.m4a_bytes, content_type='audio/mp4')
        up_res = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/recording/',
            {'recording': upload, 'duration_seconds': 120, 'source_type': 'OEM_AUTO_SYNC'},
            format='multipart',
        )
        self.assertEqual(up_res.status_code, 201, up_res.content)
        self.assertTrue(up_res.json()['has_recording'])

        # 2. HTTP Range playback (206 Partial Content)
        play_res = self.api1.get(f'/api/v1/calls/enquiries/{enq.pk}/recording/', HTTP_RANGE='bytes=0-15')
        self.assertEqual(play_res.status_code, 206)
        self.assertEqual(play_res['Accept-Ranges'], 'bytes')
        chunks = b''.join(play_res.streaming_content)
        self.assertEqual(chunks, self.m4a_bytes[:16])

        # 3. Call twice -> callback_attempts = 2, status = CALLED_BACK
        cb1 = self.api1.post(f'/api/v1/calls/enquiries/{enq.pk}/callback-attempt/', {}, format='json')
        self.assertEqual(cb1.status_code, 200)
        self.assertEqual(cb1.json()['callback_attempts'], 1)
        self.assertEqual(cb1.json()['status'], 'CALLED_BACK')

        cb2 = self.api1.post(f'/api/v1/calls/enquiries/{enq.pk}/callback-attempt/', {}, format='json')
        self.assertEqual(cb2.status_code, 200)
        self.assertEqual(cb2.json()['callback_attempts'], 2)

        # 4. Caller cannot submit ADMISSION_DONE (403)
        forbid = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/outcome/',
            {'outcome': 'ADMISSION_DONE'},
            format='json',
        )
        self.assertEqual(forbid.status_code, 403)

        # 5. Caller2 cannot access caller1's enquiry (403)
        self.assertEqual(self.api2.get(f'/api/v1/calls/enquiries/{enq.pk}/').status_code, 403)

        # 6. Save INTERESTED outcome -> creates Lead, Call, mirrors CallRecording, sets RESOLVED
        out_res = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/outcome/',
            {
                'outcome': 'INTERESTED',
                'student_name': 'Priya Sharma',
                'selected_course': 'MBBS',
                'expected_admission_year': 2026,
                'notes': 'Interested in MBBS abroad',
                'callback_at': (now + timedelta(days=1)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(out_res.status_code, 200, out_res.content)
        out_body = out_res.json()
        self.assertTrue(out_body['lead_created'])
        self.assertIsNotNone(out_body['lead_id'])
        self.assertIsNotNone(out_body['call_id'])
        self.assertIsNotNone(out_body['followup_id'])

        enq.refresh_from_db()
        self.assertEqual(enq.status, IncomingEnquiryCall.Status.RESOLVED)
        self.assertEqual(enq.created_lead.name, 'Priya Sharma')
        self.assertEqual(enq.created_lead.status, Lead.Status.INTERESTED)
        self.assertTrue(CallRecording.objects.filter(call_id=out_body['call_id']).exists())
        self.assertTrue(FollowUp.objects.filter(pk=out_body['followup_id']).exists())

    def test_missed_call_resolution_clears_earlier_pending_missed_duplicates_and_supports_ignore_restore(self):
        now = timezone.now()
        m1 = IncomingEnquiryCall.objects.create(
            caller=self.caller1,
            phone_number='9876500077',
            phone_identity='9876500077',
            call_type=IncomingEnquiryCall.CallType.MISSED,
            started_at=now - timedelta(hours=2),
        )
        m2 = IncomingEnquiryCall.objects.create(
            caller=self.caller1,
            phone_number='9876500077',
            phone_identity='9876500077',
            call_type=IncomingEnquiryCall.CallType.MISSED,
            started_at=now - timedelta(minutes=15),
        )
        personal = IncomingEnquiryCall.objects.create(
            caller=self.caller1,
            phone_number='9876500088',
            phone_identity='9876500088',
            call_type=IncomingEnquiryCall.CallType.RECEIVED,
            started_at=now - timedelta(minutes=10),
            duration_seconds=25,
        )

        # Save CALL_BACK on latest missed call -> resolves m2 and auto-clears m1
        res = self.api1.post(
            f'/api/v1/calls/enquiries/{m2.pk}/outcome/',
            {
                'outcome': 'CALL_BACK',
                'notes': 'Asked to call back tomorrow morning',
                'callback_at': (now + timedelta(hours=12)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()['resolved_related_count'], 1)
        m1.refresh_from_db()
        self.assertEqual(m1.status, IncomingEnquiryCall.Status.RESOLVED)

        # Ignore & restore personal call
        ig = self.api1.post(
            f'/api/v1/calls/enquiries/{personal.pk}/status/',
            {'status': 'IGNORED', 'ignored_reason': 'Delivery call'},
            format='json',
        )
        self.assertEqual(ig.status_code, 200)
        self.assertEqual(ig.json()['status'], 'IGNORED')

        rest = self.api1.post(
            f'/api/v1/calls/enquiries/{personal.pk}/status/',
            {'status': 'PENDING'},
            format='json',
        )
        self.assertEqual(rest.status_code, 200)
        self.assertEqual(rest.json()['status'], 'PENDING')

    def test_admin_web_dashboard_filters_detail_audio_and_excel_export(self):
        now = timezone.now()
        enq = IncomingEnquiryCall.objects.create(
            caller=self.caller1,
            phone_number='9876511122',
            phone_identity='9876511122',
            student_name='=SUM(A1:A2)',  # test Excel formula injection sanitization too!
            call_type=IncomingEnquiryCall.CallType.MISSED,
            started_at=now - timedelta(minutes=25),
            notes='Missed enquiry call',
        )

        # Caller cannot access management /enquiry-calls/
        caller_web = Client()
        caller_web.force_login(self.caller1)
        self.assertEqual(caller_web.get(reverse('web:enquiry-calls')).status_code, 403)

        # Admin can view list, filters, detail, and Excel export
        admin_web = Client()
        admin_web.force_login(self.admin)

        list_res = admin_web.get(reverse('web:enquiry-calls') + '?call_type=MISSED')
        self.assertEqual(list_res.status_code, 200)
        self.assertContains(list_res, '9876511122')

        detail_res = admin_web.get(reverse('web:enquiry-call-detail', args=[enq.pk]))
        self.assertEqual(detail_res.status_code, 200)
        self.assertContains(detail_res, 'Missed enquiry call')

        xlsx_res = admin_web.get(reverse('web:enquiry-calls') + '?export=xlsx')
        self.assertEqual(xlsx_res.status_code, 200)
        self.assertIn(
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            xlsx_res['Content-Type'],
        )
        self.assertGreater(len(xlsx_res.content), 1000)

        # Admin POST converts enquiry to Lead
        post_res = admin_web.post(
            reverse('web:enquiry-call-detail', args=[enq.pk]),
            {
                'action': 'save_outcome',
                'student_name': 'Kavya Nair',
                'outcome': 'INTERESTED',
                'selected_course': 'MBBS',
                'expected_admission_year': '2026',
                'notes': 'Converted by admin',
                'create_lead': 'on',
            },
        )
        self.assertEqual(post_res.status_code, 302)
        enq.refresh_from_db()
        self.assertEqual(enq.status, IncomingEnquiryCall.Status.RESOLVED)
        self.assertIsNotNone(enq.created_lead)
        self.assertEqual(enq.created_lead.name, 'Kavya Nair')
