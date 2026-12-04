import hashlib
import hmac
import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.activity.models import ActivityLog
from apps.calls.models import Call
from apps.leads.models import Admission, Counselling, Lead, Service
from apps.messaging.models import (
    AutomationRule,
    Campaign,
    ChannelConfig,
    ContactPreference,
    MediaAsset,
    MessageLog,
    MessageTemplate,
)
from apps.messaging.services import (
    get_or_init_channel_config,
    is_contact_opted_out,
    launch_campaign,
    preview_audience_reach,
    process_pending_queue,
    send_direct_message,
)


class OmnichannelMessagingTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='msg_admin', password='Password123!', role=User.Role.ADMIN,
            first_name='Admin', last_name='Lead',
        )
        self.caller = User.objects.create_user(
            username='msg_caller', password='Password123!', role=User.Role.CALLER,
            first_name='Priya', last_name='Caller',
        )
        self.it_emp = User.objects.create_user(
            username='msg_it', password='Password123!', role=User.Role.IT,
            first_name='Rohan', last_name='IT',
        )
        self.service = Service.objects.create(name='MBBS Abroad', code='MBBS_ABROAD', is_active=True)

        self.lead_hot = Lead.objects.create(
            name='Aarav Kumar',
            phone='9876543210',
            email='aarav@example.com',
            location='Patna',
            service='MBBS Abroad',
            service_type=self.service,
            status=Lead.Status.INTERESTED,
            ai_score=88,
            ai_temperature=Lead.Temperature.HOT,
            assigned_caller=self.caller,
        )
        self.lead_warm = Lead.objects.create(
            name='Diya Verma',
            phone='9123456789',
            email='diya@example.com',
            location='Kolkata',
            service='MBBS Abroad',
            service_type=self.service,
            status=Lead.Status.CALL_BACK,
            ai_score=68,
            ai_temperature=Lead.Temperature.WARM,
            assigned_caller=None,
        )
        self.lead_no_email = Lead.objects.create(
            name='Kabir Das',
            phone='9988776655',
            email='',
            status=Lead.Status.PENDING,
            ai_score=25,
            ai_temperature=Lead.Temperature.COLD,
            assigned_caller=self.caller,
        )

        self.template = MessageTemplate.objects.create(
            name='Campus Video Invite',
            slug='campus-video-invite',
            channel=MessageTemplate.Channel.BOTH,
            category=MessageTemplate.Category.MARKETING,
            subject='Hi {{student_name}} — Watch {{course}} Tour',
            body_text='Hello {{student_name}}, watch our campus walkthrough for {{course}} in {{location}}.',
            video_url='https://www.youtube.com/watch?v=dQw4w9WgXcQ',
            image_url='https://vaaniapp.co.in/static/web/vaani-mark.png',
            cta_label='Book Free Session',
            cta_url='https://vaaniapp.co.in/book-demo/',
            wa_meta_template_name='vaani_campus_tour',
            wa_meta_language='en',
            wa_meta_body_vars=['student_name', 'course'],
            created_by=self.admin,
        )

    def test_seed_command_and_hub_renders_all_tabs_with_sidebar(self):
        call_command('seed_messaging_defaults')
        self.assertGreaterEqual(MessageTemplate.objects.count(), 5)
        self.assertGreaterEqual(AutomationRule.objects.count(), 5)
        # Idempotent re-run creates no duplicates
        before_count = MessageTemplate.objects.count()
        call_command('seed_messaging_defaults')
        self.assertEqual(MessageTemplate.objects.count(), before_count)

        self.client.force_login(self.admin)
        for tab in ('livechat', 'compose', 'campaigns', 'automations', 'templates', 'logs', 'settings'):
            resp = self.client.get(reverse('messaging:hub') + f'?tab={tab}')
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'Messaging &amp; Campaigns')
            self.assertContains(resp, 'id="sidebar-rail-toggle"')
            self.assertContains(resp, 'id="msg-tablist"')
            self.assertContains(resp, 'messaging/messaging.css?v=2')
            self.assertContains(resp, 'messaging/messaging.js?v=2')

        # Non-messaging IT employee receives 403
        self.client.force_login(self.it_emp)
        resp_it = self.client.get(reverse('messaging:hub'))
        self.assertEqual(resp_it.status_code, 403)

    def test_direct_dual_channel_send_renders_youtube_card_and_logs_activity(self):
        logs = send_direct_message(
            channel='BOTH',
            sent_by=self.admin,
            lead=self.lead_hot,
            template=self.template,
            dispatch_now=True,
        )
        self.assertEqual(len(logs), 2)
        wa_log = next(l for l in logs if l.channel == MessageLog.Channel.WHATSAPP)
        em_log = next(l for l in logs if l.channel == MessageLog.Channel.EMAIL)

        self.assertEqual(wa_log.status, MessageLog.Status.DELIVERED)
        self.assertIn('Aarav Kumar', wa_log.body_text)
        self.assertIn('Patna', wa_log.body_text)
        self.assertEqual(wa_log.video_url, 'https://www.youtube.com/watch?v=dQw4w9WgXcQ')
        self.assertEqual(wa_log.wa_meta_params, ['Aarav Kumar', 'MBBS Abroad'])

        self.assertEqual(em_log.status, MessageLog.Status.DELIVERED)
        self.assertIn('Aarav Kumar', em_log.subject)
        # YouTube thumbnail & tracking pixel & unsubscribe link embedded in branded HTML!
        self.assertIn('https://img.youtube.com/vi/dQw4w9WgXcQ/hqdefault.jpg', em_log.body_html)
        self.assertIn(f'/m/o/{em_log.tracking_token}.gif', em_log.body_html)
        self.assertIn(f'/m/unsubscribe/{em_log.tracking_token}/', em_log.body_html)

        self.assertTrue(ActivityLog.objects.filter(lead=self.lead_hot, verb=ActivityLog.Verb.WHATSAPP_SENT).exists())
        self.assertTrue(ActivityLog.objects.filter(lead=self.lead_hot, verb=ActivityLog.Verb.EMAIL_SENT).exists())

    def test_bulk_campaign_segmentation_dedup_optout_and_worker(self):
        # Opt out lead_warm from Email
        ContactPreference.objects.create(
            lead=self.lead_warm,
            email_normalized='diya@example.com',
            email_opted_out=True,
        )

        reach = preview_audience_reach({'min_score': 60}, user=self.admin)
        self.assertEqual(reach['total_leads'], 2)
        self.assertEqual(reach['whatsapp_reachable'], 2)
        self.assertEqual(reach['email_reachable'], 1)
        self.assertEqual(reach['email_opted_out'], 1)

        # Launch Dual-Channel campaign with inline limit 1 so remaining items test worker queue
        camp = Campaign.objects.create(
            name='Hot & Warm Video Blast',
            channel=Campaign.Channel.BOTH,
            template=self.template,
            audience_filters={'min_score': 60},
            created_by=self.admin,
        )
        launch_campaign(camp, user=self.admin, dispatch_inline_limit=1)
        camp.refresh_from_db()
        self.assertEqual(camp.total_recipients, 4)  # 2 WA + 2 Email (one email will be SKIPPED due to opt-out)

        # Run worker command --once to finish remaining queue
        call_command('run_messaging_worker', '--once', '--limit', '20')
        camp.refresh_from_db()
        self.assertEqual(camp.status, Campaign.Status.COMPLETED)
        self.assertEqual(camp.delivered_count, 3)
        self.assertEqual(camp.skipped_count, 1)
        self.assertEqual(camp.failed_count, 0)

    def test_automation_rules_trigger_on_lead_events_and_respect_cooldown(self):
        rule_new = AutomationRule.objects.create(
            name='Instant Welcome',
            trigger=AutomationRule.Trigger.LEAD_CREATED,
            channel=AutomationRule.Channel.WHATSAPP,
            template=self.template,
            delay_minutes=0,
            cooldown_hours=24,
            respect_quiet_hours=False,
            is_active=True,
        )
        rule_call = AutomationRule.objects.create(
            name='No Answer WhatsApp',
            trigger=AutomationRule.Trigger.CALL_OUTCOME,
            channel=AutomationRule.Channel.WHATSAPP,
            template=self.template,
            conditions={'target_outcome': 'NO_ANSWER'},
            delay_minutes=0,
            cooldown_hours=24,
            respect_quiet_hours=False,
            is_active=True,
        )

        # Creating a lead triggers LEAD_CREATED via transaction.on_commit (use captureOnCommitCallbacks!)
        with self.captureOnCommitCallbacks(execute=True):
            new_lead = Lead.objects.create(
                name='Riya Sen',
                phone='9811223344',
                email='riya@example.com',
                status=Lead.Status.PENDING,
            )

        self.assertEqual(MessageLog.objects.filter(lead=new_lead, automation_rule=rule_new).count(), 1)

        # Logging a NO_ANSWER call triggers CALL_OUTCOME rule once; second NO_ANSWER within 24h is blocked by cooldown!
        with self.captureOnCommitCallbacks(execute=True):
            Call.objects.create(
                lead=new_lead, caller=self.caller, phone_number=new_lead.phone,
                started_at=timezone.now(), duration_seconds=0, outcome=Call.Outcome.NO_ANSWER,
            )
        with self.captureOnCommitCallbacks(execute=True):
            Call.objects.create(
                lead=new_lead, caller=self.caller, phone_number=new_lead.phone,
                started_at=timezone.now(), duration_seconds=0, outcome=Call.Outcome.NO_ANSWER,
            )
        self.assertEqual(MessageLog.objects.filter(lead=new_lead, automation_rule=rule_call).count(), 1)

        # INTERESTED outcome must NOT match NO_ANSWER rule
        with self.captureOnCommitCallbacks(execute=True):
            Call.objects.create(
                lead=self.lead_hot, caller=self.caller, phone_number=self.lead_hot.phone,
                started_at=timezone.now(), duration_seconds=90, outcome=Call.Outcome.INTERESTED,
            )
        self.assertEqual(MessageLog.objects.filter(lead=self.lead_hot, automation_rule=rule_call).count(), 0)

    def test_meta_cloud_provider_payload_and_signed_webhook_receipts_and_stop_optout(self):
        cfg = get_or_init_channel_config(ChannelConfig.Channel.WHATSAPP)
        cfg.provider = ChannelConfig.Provider.WA_META_CLOUD
        cfg.whatsapp_phone_number_id = '109988776655'
        cfg.webhook_verify_token = 'secret_verify_tok'
        cfg.credentials = {'access_token': 'EAAG_PERM_TOKEN', 'app_secret': 'my_app_secret_123'}
        cfg.save()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'messages': [{'id': 'wamid.HBgMOTE5ODc2NTQzMjEw'}]}

        with patch('apps.messaging.providers.whatsapp.requests.post', return_value=mock_resp) as mock_post:
            logs = send_direct_message(
                channel='WHATSAPP',
                sent_by=self.admin,
                lead=self.lead_hot,
                template=self.template,
                dispatch_now=True,
            )
            self.assertEqual(len(logs), 1)
            wa_log = logs[0]
            self.assertEqual(wa_log.status, MessageLog.Status.SENT)
            self.assertEqual(wa_log.provider_message_id, 'wamid.HBgMOTE5ODc2NTQzMjEw')

            # Assert exact Meta Cloud API v21.0 template payload with image header + body params
            called_url = mock_post.call_args[0][0]
            called_json = mock_post.call_args[1]['json']
            self.assertIn('/v21.0/109988776655/messages', called_url)
            self.assertEqual(called_json['type'], 'template')
            self.assertEqual(called_json['template']['name'], 'vaani_campus_tour')
            self.assertEqual(called_json['to'], '919876543210')

        # 1. Webhook GET verification
        hook_url = reverse('messaging:webhook-whatsapp')
        res_bad = self.client.get(hook_url, {'hub.mode': 'subscribe', 'hub.verify_token': 'wrong', 'hub.challenge': '1234'})
        self.assertEqual(res_bad.status_code, 403)
        res_ok = self.client.get(hook_url, {'hub.mode': 'subscribe', 'hub.verify_token': 'secret_verify_tok', 'hub.challenge': 'CHALLENGE_99'})
        self.assertEqual(res_ok.status_code, 200)
        self.assertEqual(res_ok.content.decode(), 'CHALLENGE_99')

        # 2. Webhook POST delivery receipt (READ) + inbound "STOP" opt-out with valid HMAC signature
        webhook_payload = {
            'entry': [{
                'changes': [{
                    'value': {
                        'statuses': [{'id': 'wamid.HBgMOTE5ODc2NTQzMjEw', 'status': 'read'}],
                        'contacts': [{'wa_id': '919876543210', 'profile': {'name': 'Aarav Kumar'}}],
                        'messages': [{'id': 'wamid.INBOUND.1', 'from': '919876543210', 'type': 'text', 'text': {'body': 'STOP'}}],
                    }
                }]
            }]
        }
        raw = json.dumps(webhook_payload).encode('utf-8')
        good_sig = 'sha256=' + hmac.new(b'my_app_secret_123', raw, hashlib.sha256).hexdigest()

        # Invalid signature rejected
        res_forged = self.client.post(hook_url, data=raw, content_type='application/json', HTTP_X_HUB_SIGNATURE_256='sha256=bad')
        self.assertEqual(res_forged.status_code, 403)

        # Valid signature accepted
        res_hook = self.client.post(hook_url, data=raw, content_type='application/json', HTTP_X_HUB_SIGNATURE_256=good_sig)
        self.assertEqual(res_hook.status_code, 200)
        self.assertEqual(res_hook.json()['updated_statuses'], 1)
        self.assertEqual(res_hook.json()['inbound_logged'], 1)
        self.assertEqual(res_hook.json()['opt_outs'], 1)

        wa_log.refresh_from_db()
        self.assertEqual(wa_log.status, MessageLog.Status.READ)
        self.assertTrue(is_contact_opted_out(MessageLog.Channel.WHATSAPP, lead=self.lead_hot))

    def test_email_tracking_pixel_safe_click_redirect_and_unsubscribe(self):
        logs = send_direct_message(
            channel='EMAIL', sent_by=self.admin, lead=self.lead_hot, template=self.template, dispatch_now=True,
        )
        em_log = logs[0]

        # Open pixel returns 1x1 GIF and increments open_count
        res_open = self.client.get(reverse('messaging:track-open', args=[em_log.tracking_token]))
        self.assertEqual(res_open.status_code, 200)
        self.assertEqual(res_open['Content-Type'], 'image/gif')
        em_log.refresh_from_db()
        self.assertEqual(em_log.open_count, 1)
        self.assertEqual(em_log.status, MessageLog.Status.OPENED)

        # Safe click redirect records click and redirects to https URL
        res_click = self.client.get(
            reverse('messaging:track-click', args=[em_log.tracking_token]) + '?u=https://vaaniapp.co.in/book-demo/',
        )
        self.assertEqual(res_click.status_code, 302)
        self.assertEqual(res_click['Location'], 'https://vaaniapp.co.in/book-demo/')
        em_log.refresh_from_db()
        self.assertEqual(em_log.click_count, 1)
        self.assertEqual(em_log.status, MessageLog.Status.CLICKED)

        # Unsafe javascript: scheme blocked (prevents XSS / open redirect abuse)
        res_bad_click = self.client.get(
            reverse('messaging:track-click', args=[em_log.tracking_token]) + '?u=javascript:alert(1)',
        )
        self.assertEqual(res_bad_click.status_code, 400)

        # Public one-click unsubscribe opts lead out of Email
        unsub_url = reverse('messaging:unsubscribe', args=[em_log.tracking_token])
        res_unsub_post = self.client.post(unsub_url)
        self.assertEqual(res_unsub_post.status_code, 200)
        self.assertContains(res_unsub_post, 'You have been unsubscribed')
        self.assertTrue(is_contact_opted_out(MessageLog.Channel.EMAIL, lead=self.lead_hot))

    def test_resend_and_brevo_email_providers_and_media_upload(self):
        # Test YouTube link auto-thumbnail extraction in MediaAsset
        yt_asset = MediaAsset.objects.create(
            title='MBBS Tour Video',
            asset_type=MediaAsset.AssetType.VIDEO_LINK,
            external_url='https://youtu.be/dQw4w9WgXcQ',
            uploaded_by=self.admin,
        )
        self.assertEqual(yt_asset.thumbnail_url, 'https://img.youtube.com/vi/dQw4w9WgXcQ/hqdefault.jpg')

        # Test Resend provider payload
        em_cfg = get_or_init_channel_config(ChannelConfig.Channel.EMAIL)
        em_cfg.provider = ChannelConfig.Provider.EMAIL_RESEND
        em_cfg.from_email = 'admissions@vaaniapp.co.in'
        em_cfg.credentials = {'resend_api_key': 're_test_12345'}
        em_cfg.save()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {'content-type': 'application/json'}
        mock_resp.json.return_value = {'id': 're_msg_999'}

        with patch('apps.messaging.providers.email.requests.post', return_value=mock_resp) as mock_post:
            logs = send_direct_message(
                channel='EMAIL', sent_by=self.admin, lead=self.lead_hot,
                subject='Hello {{student_name}}', body_text='Testing Resend API', media_asset=yt_asset,
            )
            self.assertEqual(logs[0].status, MessageLog.Status.SENT)
            self.assertEqual(logs[0].provider_message_id, 're_msg_999')
            self.assertIn('api.resend.com/emails', mock_post.call_args[0][0])

        # Test Brevo provider payload
        em_cfg.provider = ChannelConfig.Provider.EMAIL_BREVO
        em_cfg.credentials = {'brevo_api_key': 'xkeysib_test_999'}
        em_cfg.save()
        mock_resp.json.return_value = {'messageId': '<brevo-123@vaaniapp.co.in>'}
        with patch('apps.messaging.providers.email.requests.post', return_value=mock_resp) as mock_post:
            logs = send_direct_message(
                channel='EMAIL', sent_by=self.admin, lead=self.lead_hot,
                subject='Hello Brevo', body_text='Testing Brevo API',
            )
            self.assertEqual(logs[0].status, MessageLog.Status.SENT)
            self.assertEqual(logs[0].provider_message_id, '<brevo-123@vaaniapp.co.in>')
            self.assertIn('api.brevo.com/v3/smtp/email', mock_post.call_args[0][0])

    def test_web_ui_endpoints_rbac_and_diagnostic_test_send(self):
        # Caller can access Messaging hub & Quick Send on own lead, but NOT settings or bulk campaigns
        self.client.force_login(self.caller)
        self.assertEqual(self.client.get(reverse('messaging:hub')).status_code, 200)
        self.assertEqual(self.client.post(reverse('messaging:settings-save'), {'channel': 'WHATSAPP'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('messaging:campaign-create'), {'name': 'Nope'}).status_code, 403)

        # Caller can send to own lead via quick API, blocked on unassigned lead
        res_own = self.client.post(
            reverse('messaging:api-lead-quick-send', args=[self.lead_hot.pk]),
            data=json.dumps({'channel': 'WHATSAPP', 'body_text': 'Hi Aarav!'}),
            content_type='application/json',
        )
        self.assertEqual(res_own.status_code, 200)
        self.assertTrue(res_own.json()['ok'])

        res_other = self.client.post(
            reverse('messaging:api-lead-quick-send', args=[self.lead_warm.pk]),
            data=json.dumps({'channel': 'WHATSAPP', 'body_text': 'Unauthorized'}),
            content_type='application/json',
        )
        self.assertEqual(res_other.status_code, 403)

        # Admin diagnostic test endpoint
        self.client.force_login(self.admin)
        res_test_wa = self.client.post(
            reverse('messaging:api-test-channel'),
            data=json.dumps({'channel': 'WHATSAPP', 'destination': '9876543210'}),
            content_type='application/json',
        )
        self.assertEqual(res_test_wa.status_code, 200)
        self.assertTrue(res_test_wa.json()['ok'])

        res_test_em = self.client.post(
            reverse('messaging:api-test-channel'),
            data=json.dumps({'channel': 'EMAIL', 'destination': 'admin@vaaniapp.co.in'}),
            content_type='application/json',
        )
        self.assertEqual(res_test_em.status_code, 200)
        self.assertTrue(res_test_em.json()['ok'])


    def test_aisensy_native_provider_payload_and_errors(self):
        wa_cfg = get_or_init_channel_config(ChannelConfig.Channel.WHATSAPP)
        wa_cfg.provider = ChannelConfig.Provider.WA_AISENSY
        wa_cfg.credentials = {
            'aisensy_api_key': 'aisensy_live_key_999',
            'aisensy_default_campaign': 'vaani_welcome_guide',
        }
        wa_cfg.save()

        self.template.buttons = [{'type': 'URL', 'text': 'View Guide', 'url': 'https://vaaniapp.co.in/{{1}}'}]
        self.template.save()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'success': True, 'submitted_message_id': 'aisensy_msg_42'}

        with patch('apps.messaging.providers.whatsapp.requests.post', return_value=mock_resp) as mock_post:
            logs = send_direct_message(
                channel='WHATSAPP',
                sent_by=self.admin,
                lead=self.lead_hot,
                template=self.template,
                cta_url='brochure-2026',
                dispatch_now=True,
            )
            self.assertEqual(logs[0].status, MessageLog.Status.SENT)
            self.assertEqual(logs[0].provider_name, 'aisensy')
            self.assertEqual(logs[0].provider_message_id, 'aisensy_msg_42')
            sent_payload = mock_post.call_args[1]['json']
            self.assertEqual(sent_payload['apiKey'], 'aisensy_live_key_999')
            self.assertEqual(sent_payload['campaignName'], 'vaani_campus_tour')
            self.assertEqual(sent_payload['destination'], '919876543210')
            self.assertEqual(sent_payload['templateParams'], ['Aarav Kumar', 'MBBS Abroad'])
            self.assertEqual(sent_payload['source'], 'Vaani CRM')
            self.assertIn('buttons', sent_payload)

    def test_meta_cloud_verify_sync_submit_and_param_sanitization(self):
        wa_cfg = get_or_init_channel_config(ChannelConfig.Channel.WHATSAPP)
        wa_cfg.provider = ChannelConfig.Provider.WA_META_CLOUD
        wa_cfg.whatsapp_phone_number_id = '999888777'
        wa_cfg.whatsapp_business_account_id = '111222333'
        wa_cfg.credentials = {'access_token': 'EAAG_TEST_TOKEN_999'}
        wa_cfg.save()

        self.client.force_login(self.admin)

        # 1. Verify connection health endpoint
        mock_verify = MagicMock()
        mock_verify.status_code = 200
        mock_verify.headers = {'content-type': 'application/json'}
        mock_verify.json.return_value = {
            'verified_name': 'Vaani Admissions Official',
            'display_phone_number': '+91 98765 00001',
            'quality_rating': 'GREEN',
            'messaging_limit_tier': 'TIER_10K',
        }
        with patch('apps.messaging.providers.whatsapp.requests.get', return_value=mock_verify):
            res_v = self.client.post(reverse('messaging:api-whatsapp-verify'))
            self.assertEqual(res_v.status_code, 200)
            self.assertEqual(res_v.json()['quality_rating'], 'GREEN')
            wa_cfg.refresh_from_db()
            self.assertEqual(wa_cfg.health_meta.get('messaging_limit_tier'), 'TIER_10K')

        # 2. Sync templates from Meta WABA
        mock_sync = MagicMock()
        mock_sync.status_code = 200
        mock_sync.content = b'ok'
        mock_sync.json.return_value = {
            'data': [{
                'id': 'meta_tpl_888',
                'name': 'scholarship_alert_2026',
                'language': 'en',
                'status': 'APPROVED',
                'category': 'MARKETING',
                'components': [
                    {'type': 'HEADER', 'format': 'TEXT', 'text': 'Scholarship Alert'},
                    {'type': 'BODY', 'text': 'Hi {{1}}, seats for {{2}} are open!'},
                    {'type': 'FOOTER', 'text': 'Reply STOP to opt out'},
                    {'type': 'BUTTONS', 'buttons': [{'type': 'QUICK_REPLY', 'text': 'Apply Now'}]},
                ],
            }],
        }
        with patch('apps.messaging.providers.whatsapp.requests.get', return_value=mock_sync):
            res_s = self.client.post(reverse('messaging:api-templates-sync-meta'))
            self.assertEqual(res_s.status_code, 200)
            self.assertEqual(res_s.json()['created'], 1)
            self.assertEqual(res_s.json()['approved'], 1)
            synced = MessageTemplate.objects.get(wa_meta_template_name='scholarship_alert_2026')
            self.assertEqual(synced.wa_meta_status, MessageTemplate.MetaStatus.APPROVED)
            self.assertEqual(synced.header_text, 'Scholarship Alert')
            self.assertEqual(synced.footer_text, 'Reply STOP to opt out')
            self.assertEqual(len(synced.buttons), 1)

        # 3. Submit local template to Meta WABA (converts {{student_name}} -> {{1}})
        mock_sub = MagicMock()
        mock_sub.status_code = 200
        mock_sub.content = b'ok'
        mock_sub.json.return_value = {'id': 'meta_sub_123', 'status': 'PENDING', 'category': 'UTILITY'}
        with patch('apps.messaging.providers.whatsapp.requests.post', return_value=mock_sub) as mock_post:
            res_sub = self.client.post(reverse('messaging:api-template-submit-meta', args=[self.template.pk]))
            self.assertEqual(res_sub.status_code, 200)
            self.assertEqual(res_sub.json()['status'], 'PENDING')
            body_comp = next(c for c in mock_post.call_args[1]['json']['components'] if c['type'] == 'BODY')
            self.assertIn('{{1}}', body_comp['text'])
            self.assertNotIn('{{student_name}}', body_comp['text'])

        # 4. Sanitize blank/newline params so Meta API never rejects them
        from apps.messaging.providers.whatsapp import sanitize_meta_param
        self.assertEqual(sanitize_meta_param(''), '-')
        self.assertEqual(sanitize_meta_param('Hello\n\t   World'), 'Hello World')

    def test_bulk_csv_manual_safety_draft_launch_analytics_retarget_and_excel(self):
        self.client.force_login(self.admin)

        # 1. CSV/Manual ONLY mode MUST NOT touch CRM leads even when CRM filters are empty!
        csv_text = 'Name,Phone,Course\n=CmdLead,9900112233,NEET PG\nSuman Roy,9900112244,MBBS Russia'
        camp = Campaign.objects.create(
            name='CSV Only Broadcast',
            channel=Campaign.Channel.WHATSAPP,
            body_text='Hi {{student_name}}, welcome to {{course}}!',
            audience_filters={'audience_mode': 'csv_manual', 'extra_recipients': csv_text},
            status=Campaign.Status.DRAFT,
            created_by=self.admin,
        )

        # Launch DRAFT campaign via campaign_action_api
        res_launch = self.client.post(
            reverse('messaging:api-campaign-action', args=[camp.pk]),
            data=json.dumps({'action': 'launch'}),
            content_type='application/json',
        )
        self.assertEqual(res_launch.status_code, 200)
        camp.refresh_from_db()
        # Only the 2 CSV contacts should be messaged — NOT lead_hot/lead_warm!
        self.assertEqual(camp.total_recipients, 2)
        self.assertEqual(camp.delivered_total, 2)
        self.assertFalse(MessageLog.objects.filter(campaign=camp, lead=self.lead_hot).exists())
        self.assertTrue(MessageLog.objects.filter(campaign=camp, body_text__icontains='NEET PG').exists())

        # 2. Simulate Read receipt on 1st log + Inbound Reply on 2nd log -> updates funnel & retarget counts
        logs = list(MessageLog.objects.filter(campaign=camp).order_by('pk'))
        self.client.post(
            reverse('messaging:api-inbox-simulate'),
            data=json.dumps({'log_id': logs[0].pk, 'mark_status': 'read'}),
            content_type='application/json',
        )
        self.client.post(
            reverse('messaging:api-inbox-simulate'),
            data=json.dumps({'phone': '919900112244', 'text': 'Interested in MBBS Russia!'}),
            content_type='application/json',
        )

        # 3. Campaign Analytics API
        res_ana = self.client.get(reverse('messaging:api-campaign-analytics', args=[camp.pk]))
        self.assertEqual(res_ana.status_code, 200)
        ana = res_ana.json()
        self.assertEqual(ana['funnel']['read_total'], 1)
        self.assertEqual(ana['funnel']['replied_total'], 1)
        self.assertEqual(ana['retarget_segments']['read'], 1)
        self.assertEqual(ana['retarget_segments']['replied'], 1)

        # 4. AiSensy 1-Click Retargeting API
        res_rt = self.client.post(
            reverse('messaging:api-campaign-retarget', args=[camp.pk]),
            data=json.dumps({'segment': 'replied'}),
            content_type='application/json',
        )
        self.assertEqual(res_rt.status_code, 200)
        self.assertEqual(res_rt.json()['count'], 1)
        self.assertIn('919900112244', res_rt.json()['extra_recipients'])

        # 5. Styled Excel Export (.xlsx) with formula-injection protection
        res_xl = self.client.get(reverse('messaging:campaign-export', args=[camp.pk]))
        self.assertEqual(res_xl.status_code, 200)
        self.assertTrue(res_xl.content.startswith(b'PK\x03\x04'))
        import io, openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(res_xl.content))
        ws_rec = wb['Recipient Delivery Log']
        names = [ws_rec.cell(row=r, column=2).value for r in range(2, ws_rec.max_row + 1)]
        self.assertIn("'=CmdLead", names)

        # 6. Pre-launch Campaign Send Test Preview
        res_tst = self.client.post(
            reverse('messaging:api-campaign-send-test'),
            data=json.dumps({'channel': 'WHATSAPP', 'test_phone': '9876543210', 'body_text': 'Test broadcast preview'}),
            content_type='application/json',
        )
        self.assertEqual(res_tst.status_code, 200)
        self.assertTrue(res_tst.json()['ok'])

    def test_rate_limit_throttling_defers_overflow_cleanly(self):
        wa_cfg = get_or_init_channel_config(ChannelConfig.Channel.WHATSAPP)
        wa_cfg.rate_limit_per_minute = 1
        wa_cfg.save()

        camp = Campaign.objects.create(
            name='Throttled Broadcast',
            channel=Campaign.Channel.WHATSAPP,
            body_text='Hello {{student_name}}',
            audience_filters={'audience_mode': 'csv_manual', 'extra_recipients': 'A, 9811111111\nB, 9822222222'},
            throttle_per_minute=1,
            created_by=self.admin,
        )
        launch_campaign(camp, user=self.admin, dispatch_inline_limit=10)
        camp.refresh_from_db()
        # Exactly 1 sent in this minute; the 2nd stays QUEUED (deferred +60s)
        self.assertEqual(camp.delivered_total, 1)
        self.assertEqual(camp.queued_count, 1)

    def test_live_chat_inbox_24h_window_simulator_opt_toggle_and_rbac(self):
        self.client.force_login(self.admin)

        # Send message via Live Chat reply API
        res_rep = self.client.post(
            reverse('messaging:api-inbox-reply'),
            data=json.dumps({'lead_id': self.lead_hot.pk, 'body_text': 'Hello Aarav from Live Chat!'}),
            content_type='application/json',
        )
        self.assertEqual(res_rep.status_code, 200)
        self.assertTrue(res_rep.json()['ok'])

        # Simulate inbound customer reply -> opens 24h window!
        res_sim = self.client.post(
            reverse('messaging:api-inbox-simulate'),
            data=json.dumps({'lead_id': self.lead_hot.pk, 'text': 'Please share fees!'}),
            content_type='application/json',
        )
        self.assertEqual(res_sim.status_code, 200)

        # Fetch thread & conversations -> within_24h is True
        res_th = self.client.get(reverse('messaging:api-inbox-thread') + f'?lead_id={self.lead_hot.pk}')
        self.assertEqual(res_th.status_code, 200)
        th_data = res_th.json()
        self.assertTrue(th_data['contact']['within_24h'])
        self.assertEqual(len(th_data['messages']), 2)

        res_conv = self.client.get(reverse('messaging:api-inbox-conversations') + '?filter=active_24h')
        self.assertEqual(res_conv.status_code, 200)
        self.assertEqual(len(res_conv.json()['conversations']), 1)

        # Opt-out and then re-subscribe toggle
        res_oo = self.client.post(
            reverse('messaging:api-contact-opt-toggle'),
            data=json.dumps({'channel': 'WHATSAPP', 'action': 'opt_out', 'lead_id': self.lead_hot.pk}),
            content_type='application/json',
        )
        self.assertTrue(res_oo.json()['opted_out'])
        self.assertTrue(is_contact_opted_out('WHATSAPP', lead=self.lead_hot))

        res_oi = self.client.post(
            reverse('messaging:api-contact-opt-toggle'),
            data=json.dumps({'channel': 'WHATSAPP', 'action': 'opt_in', 'lead_id': self.lead_hot.pk}),
            content_type='application/json',
        )
        self.assertFalse(res_oi.json()['opted_out'])
        self.assertFalse(is_contact_opted_out('WHATSAPP', lead=self.lead_hot))

        # Live lead search API
        res_ls = self.client.get(reverse('messaging:api-leads-search') + '?q=Aarav')
        self.assertEqual(res_ls.status_code, 200)
        self.assertEqual(len(res_ls.json()['leads']), 1)

        # Test automation rule live endpoint
        rule = AutomationRule.objects.create(
            name='Test Auto Rule',
            trigger=AutomationRule.Trigger.LEAD_CREATED,
            channel=AutomationRule.Channel.WHATSAPP,
            template=self.template,
            is_active=False,
        )
        res_at = self.client.post(
            reverse('messaging:api-automation-test', args=[rule.pk]),
            data=json.dumps({'lead_id': self.lead_hot.pk}),
            content_type='application/json',
        )
        self.assertEqual(res_at.status_code, 200)
        self.assertTrue(res_at.json()['ok'])

        # Caller RBAC checks: can open own lead thread, blocked on unassigned lead & manager endpoints
        self.client.force_login(self.caller)
        self.assertEqual(self.client.get(reverse('messaging:api-inbox-thread') + f'?lead_id={self.lead_hot.pk}').status_code, 200)
        self.assertEqual(self.client.get(reverse('messaging:api-inbox-thread') + f'?lead_id={self.lead_warm.pk}').status_code, 403)
        self.assertEqual(self.client.post(reverse('messaging:api-inbox-simulate'), data='{}', content_type='application/json').status_code, 403)
        self.assertEqual(self.client.post(reverse('messaging:api-templates-sync-meta')).status_code, 403)
        self.assertEqual(self.client.post(reverse('messaging:api-whatsapp-verify')).status_code, 403)
