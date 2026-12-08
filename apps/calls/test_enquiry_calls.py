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

    def test_multiple_callbacks_on_missed_enquiry_log_each_call_and_recording_on_lead(self):
        from uuid import uuid4
        now = timezone.now()
        enq = IncomingEnquiryCall.objects.create(
            caller=self.caller1,
            phone_number='+919876599111',
            phone_identity='9876599111',
            call_type=IncomingEnquiryCall.CallType.MISSED,
            started_at=now - timedelta(hours=3),
            ended_at=now - timedelta(hours=3),
            duration_seconds=0,
        )

        # Caller calls back 3 times: 1st unanswered (0s), 2nd connected (65s), 3rd connected (180s)
        ev1, ev2, ev3 = str(uuid4()), str(uuid4()), str(uuid4())
        cb1 = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/callback-complete/',
            {
                'started_at': (now - timedelta(hours=2)).isoformat(),
                'duration_seconds': 0,
                'client_event_id': ev1,
                'increment_attempt': True,
            },
            format='json',
        )
        self.assertEqual(cb1.status_code, 201, cb1.content)
        cb2 = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/callback-complete/',
            {
                'started_at': (now - timedelta(hours=1)).isoformat(),
                'duration_seconds': 65,
                'client_event_id': ev2,
                'increment_attempt': True,
            },
            format='json',
        )
        self.assertEqual(cb2.status_code, 201, cb2.content)
        cb3 = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/callback-complete/',
            {
                'started_at': (now - timedelta(minutes=10)).isoformat(),
                'duration_seconds': 180,
                'client_event_id': ev3,
                'increment_attempt': True,
            },
            format='json',
        )
        self.assertEqual(cb3.status_code, 201, cb3.content)

        # Replaying cb3 with same client_event_id is idempotent (no duplicate)
        cb3_dup = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/callback-complete/',
            {
                'started_at': (now - timedelta(minutes=10)).isoformat(),
                'duration_seconds': 180,
                'client_event_id': ev3,
                'increment_attempt': True,
            },
            format='json',
        )
        self.assertEqual(cb3_dup.status_code, 200)
        self.assertEqual(cb3_dup.json()['call_id'], cb3.json()['call_id'])

        # Attach recordings to both connected callbacks (#2 and #3)
        for cid, dur in [(cb2.json()['call_id'], 65), (cb3.json()['call_id'], 180)]:
            up = self.api1.post(
                f'/api/v1/calls/{cid}/recording/',
                {
                    'recording': SimpleUploadedFile(f'cb_{cid}.m4a', self.m4a_bytes, content_type='audio/mp4'),
                    'duration_seconds': dur,
                    'source_type': 'OEM_AUTO_SYNC',
                },
                format='multipart',
            )
            self.assertEqual(up.status_code, 201, up.content)

        # Save INTERESTED outcome pointing to latest callback (cb3)
        out = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/outcome/',
            {
                'outcome': 'INTERESTED',
                'student_name': 'Arjun Multi Callback',
                'selected_course': 'MBBS',
                'expected_admission_year': 2026,
                'notes': 'Confirmed on 3rd callback',
                'call_id': cb3.json()['call_id'],
            },
            format='json',
        )
        self.assertEqual(out.status_code, 200, out.content)
        lead_id = out.json()['lead_id']
        self.assertIsNotNone(lead_id)

        # ALL 3 callbacks must exist on the Lead with their real durations & 2 recordings!
        lead_calls = list(Call.objects.filter(lead_id=lead_id).order_by('started_at'))
        self.assertEqual(len(lead_calls), 3)
        self.assertEqual([c.duration_seconds for c in lead_calls], [0, 65, 180])
        self.assertEqual(sum(1 for c in lead_calls if CallRecording.objects.filter(call=c).exists()), 2)

        # Detail endpoint must show all 3 outbound callbacks (never hidden by linked_call_ids)
        detail = self.api1.get(f'/api/v1/calls/enquiries/{enq.pk}/').json()
        self.assertEqual(detail['outbound_callbacks_count'], 3)
        self.assertEqual(detail['connected_calls_count'], 2)
        call_timeline_ids = {row['id'] for row in detail['call_history_for_number'] if row['kind'] == 'CALL'}
        self.assertEqual(call_timeline_ids, {cb1.json()['call_id'], cb2.json()['call_id'], cb3.json()['call_id']})

    def test_received_enquiry_with_two_callbacks_preserves_inbound_and_both_outbound_calls_and_recordings(self):
        from uuid import uuid4
        now = timezone.now()
        enq = IncomingEnquiryCall.objects.create(
            caller=self.caller1,
            phone_number='+919876599222',
            phone_identity='9876599222',
            call_type=IncomingEnquiryCall.CallType.RECEIVED,
            started_at=now - timedelta(hours=2),
            ended_at=now - timedelta(hours=2) + timedelta(seconds=120),
            duration_seconds=120,
        )
        # Upload incoming audio on the enquiry
        up_in = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/recording/',
            {
                'recording': SimpleUploadedFile('incoming.m4a', self.m4a_bytes, content_type='audio/mp4'),
                'duration_seconds': 120,
                'source_type': 'OEM_AUTO_SYNC',
            },
            format='multipart',
        )
        self.assertEqual(up_in.status_code, 201)

        # Place 2 connected callbacks
        cb1 = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/callback-complete/',
            {'started_at': (now - timedelta(minutes=50)).isoformat(), 'duration_seconds': 45, 'client_event_id': str(uuid4())},
            format='json',
        )
        cb2 = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/callback-complete/',
            {'started_at': (now - timedelta(minutes=15)).isoformat(), 'duration_seconds': 90, 'client_event_id': str(uuid4())},
            format='json',
        )
        self.assertEqual(cb1.status_code, 201)
        self.assertEqual(cb2.status_code, 201)

        # Save outcome
        out = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/outcome/',
            {
                'outcome': 'INTERESTED',
                'student_name': 'Neha Incoming Plus Callbacks',
                'selected_course': 'MBBS',
                'expected_admission_year': 2026,
                'notes': 'All 3 calls connected',
                'call_id': cb2.json()['call_id'],
            },
            format='json',
        )
        self.assertEqual(out.status_code, 200, out.content)
        lead_id = out.json()['lead_id']

        lead_calls = list(Call.objects.filter(lead_id=lead_id).order_by('started_at'))
        self.assertEqual(len(lead_calls), 3)
        self.assertEqual([c.direction for c in lead_calls], ['INBOUND', 'OUTBOUND', 'OUTBOUND'])
        self.assertEqual([c.duration_seconds for c in lead_calls], [120, 45, 90])
        # Original INBOUND call MUST have the incoming enquiry recording mirrored!
        self.assertTrue(CallRecording.objects.filter(call=lead_calls[0]).exists())

    def test_rapid_back_to_back_incoming_calls_with_distinct_call_log_ids_are_not_collapsed(self):
        now = timezone.now()
        # Two consecutive incoming calls from the SAME number 25 seconds apart (10s call drops, redials 15s later)
        payload = {
            'calls': [
                {
                    'phone_number': '+919876599333',
                    'call_type': 'RECEIVED',
                    'started_at': (now - timedelta(seconds=60)).isoformat(),
                    'duration_seconds': 10,
                    'device_call_log_id': '7001',
                },
                {
                    'phone_number': '+919876599333',
                    'call_type': 'RECEIVED',
                    'started_at': (now - timedelta(seconds=35)).isoformat(),
                    'duration_seconds': 30,
                    'device_call_log_id': '7002',
                },
                # Also test two consecutive incoming calls for an EXISTING CRM Lead 25s apart!
                {
                    'phone_number': '+919876500001',
                    'call_type': 'RECEIVED',
                    'started_at': (now - timedelta(seconds=60)).isoformat(),
                    'duration_seconds': 10,
                    'device_call_log_id': '7003',
                },
                {
                    'phone_number': '+919876500001',
                    'call_type': 'RECEIVED',
                    'started_at': (now - timedelta(seconds=35)).isoformat(),
                    'duration_seconds': 30,
                    'device_call_log_id': '7004',
                },
            ]
        }
        res = self.api1.post('/api/v1/calls/enquiries/sync/', payload, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body['created_count'], 2)
        self.assertEqual(IncomingEnquiryCall.objects.filter(caller=self.caller1, phone_identity='9876599333').count(), 2)
        self.assertEqual(Call.objects.filter(caller=self.caller1, lead=self.existing_lead, direction='INBOUND').count(), 2)

        # Re-syncing the exact same batch creates 0 new duplicates
        res2 = self.api1.post('/api/v1/calls/enquiries/sync/', payload, format='json')
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()['created_count'], 0)
        self.assertEqual(Call.objects.filter(caller=self.caller1, lead=self.existing_lead, direction='INBOUND').count(), 2)

    def test_preexisting_enquiry_recording_auto_mirrors_when_number_later_becomes_lead_and_no_duplicate_inbound_call(self):
        now = timezone.now()
        t0 = now - timedelta(hours=1)
        # 1. Student calls before being a Lead -> IncomingEnquiryCall + recording uploaded
        enq = IncomingEnquiryCall.objects.create(
            caller=self.caller1,
            phone_number='+919876599444',
            phone_identity='9876599444',
            call_type=IncomingEnquiryCall.CallType.RECEIVED,
            started_at=t0,
            ended_at=t0 + timedelta(seconds=256),
            duration_seconds=256,
        )
        up = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/recording/',
            {
                'recording': SimpleUploadedFile('megha_style.m4a', self.m4a_bytes, content_type='audio/mp4'),
                'duration_seconds': 256,
                'source_type': 'OEM_AUTO_SYNC',
            },
            format='multipart',
        )
        self.assertEqual(up.status_code, 201)

        # 2. Later, number is added as a Lead (outside enquiry outcome flow)
        lead = Lead.objects.create(
            name='Later Lead Student',
            phone='9876599444',
            assigned_caller=self.caller1,
            status=Lead.Status.PENDING,
        )

        # 3. Device scans call log again -> _sync_existing_lead_inbound_call creates INBOUND Call
        #    and MUST automatically mirror the recording already uploaded on `enq`!
        sync_res = self.api1.post(
            '/api/v1/calls/enquiries/sync/',
            {
                'calls': [
                    {
                        'phone_number': '+919876599444',
                        'call_type': 'RECEIVED',
                        'started_at': t0.isoformat(),
                        'duration_seconds': 256,
                        'device_call_log_id': '8801',
                    }
                ]
            },
            format='json',
        )
        self.assertEqual(sync_res.status_code, 200)
        synced = sync_res.json()['existing_crm_synced']
        self.assertEqual(len(synced), 1)
        self.assertTrue(synced[0]['has_recording'])

        # 4. Also test no duplicate INBOUND Call when IncomingCallsSyncView already synced an external call
        t1 = now - timedelta(minutes=20)
        enq2 = IncomingEnquiryCall.objects.create(
            caller=self.caller1,
            phone_number='+919876599555',
            phone_identity='9876599555',
            call_type=IncomingEnquiryCall.CallType.RECEIVED,
            started_at=t1,
            ended_at=t1 + timedelta(seconds=140),
            duration_seconds=140,
        )
        pre_inbound = Call.objects.create(
            caller=self.caller1,
            lead=None,
            phone_number='+919876599555',
            direction=Call.Direction.INBOUND,
            started_at=t1,
            ended_at=t1 + timedelta(seconds=140),
            duration_seconds=140,
            outcome='',
        )
        out2 = self.api1.post(
            f'/api/v1/calls/enquiries/{enq2.pk}/outcome/',
            {
                'outcome': 'INTERESTED',
                'student_name': 'No Dup Student',
                'selected_course': 'MBBS',
                'expected_admission_year': 2026,
            },
            format='json',
        )
        self.assertEqual(out2.status_code, 200, out2.content)
        # Reused pre_inbound instead of creating a duplicate!
        self.assertEqual(out2.json()['call_id'], pre_inbound.pk)
        self.assertEqual(Call.objects.filter(caller=self.caller1, phone_number__endswith='9876599555', direction='INBOUND').count(), 1)

    def test_outcome_offline_callback_fallback_uses_real_callback_timestamp_and_duration(self):
        from uuid import uuid4
        now = timezone.now()
        enq = IncomingEnquiryCall.objects.create(
            caller=self.caller1,
            phone_number='+919876599666',
            phone_identity='9876599666',
            call_type=IncomingEnquiryCall.CallType.MISSED,
            started_at=now - timedelta(days=1),
            ended_at=now - timedelta(days=1),
            duration_seconds=0,
        )
        cb_start = now - timedelta(minutes=3)
        cb_end = now - timedelta(minutes=1)
        res = self.api1.post(
            f'/api/v1/calls/enquiries/{enq.pk}/outcome/',
            {
                'outcome': 'CALL_BACK',
                'callback_at': (now + timedelta(hours=4)).isoformat(),
                'callback_started_at': cb_start.isoformat(),
                'callback_ended_at': cb_end.isoformat(),
                'callback_duration_seconds': 120,
                'callback_client_event_id': str(uuid4()),
            },
            format='json',
        )
        self.assertEqual(res.status_code, 200, res.content)
        created_call = Call.objects.get(pk=res.json()['call_id'])
        self.assertEqual(created_call.direction, Call.Direction.OUTBOUND)
        self.assertEqual(created_call.duration_seconds, 120)
        self.assertLess(abs((created_call.started_at - cb_start).total_seconds()), 2)
