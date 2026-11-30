"""Idempotently seeds starter ChannelConfigs, WhatsApp/Email templates, and safe default AutomationRules."""
from django.core.management.base import BaseCommand

from apps.messaging.models import AutomationRule, ChannelConfig, MessageTemplate
from apps.messaging.services import get_or_init_channel_config


STARTER_TEMPLATES = [
    {
        'slug': 'welcome-new-enquiry',
        'name': 'Welcome New Lead + Intro Video',
        'channel': MessageTemplate.Channel.BOTH,
        'category': MessageTemplate.Category.ONBOARDING,
        'subject': 'Welcome {{student_name}} — Your {{course}} Admission Guide',
        'body_text': (
            'Hello {{student_name}},\n\n'
            'Thank you for enquiring about {{course}} with Vaani Admissions! '
            'Our senior counsellor {{caller_name}} will connect with you shortly to guide you on eligibility, fees, and scholarships.\n\n'
            'Meanwhile, watch our short campus & admissions walkthrough video below.'
        ),
        'cta_label': 'Book Free Counselling',
        'wa_meta_template_name': 'vaani_welcome_guide',
        'wa_meta_body_vars': ['student_name', 'course', 'caller_name'],
    },
    {
        'slug': 'hot-lead-priority-offer',
        'name': 'Hot Lead Priority Seat & Fee Brochure',
        'channel': MessageTemplate.Channel.BOTH,
        'category': MessageTemplate.Category.MARKETING,
        'subject': 'Priority Counselling & Fee Structure for {{course}} — {{student_name}}',
        'body_text': (
            'Hi {{student_name}},\n\n'
            'Great speaking with you about {{course}}! As discussed, admissions for the upcoming {{intake}} batch are filling fast. '
            'Reply to this message or click below to lock your priority counselling slot and receive the complete fee breakdown.'
        ),
        'cta_label': 'View Fee Structure & Seats',
        'wa_meta_template_name': 'vaani_hot_lead_priority',
        'wa_meta_body_vars': ['student_name', 'course'],
    },
    {
        'slug': 'missed-call-followup',
        'name': 'Missed Call / No Answer Instant Follow-up',
        'channel': MessageTemplate.Channel.WHATSAPP,
        'category': MessageTemplate.Category.FOLLOWUP,
        'subject': 'We tried reaching you regarding {{course}}',
        'body_text': (
            'Hi {{student_name}}, {{caller_name}} from Vaani Admissions just tried calling you regarding {{course}}.\n\n'
            'Please reply with a convenient time for a quick 2-minute call, or ask any question right here on WhatsApp!'
        ),
        'wa_meta_template_name': 'vaani_missed_call_followup',
        'wa_meta_body_vars': ['student_name', 'caller_name', 'course'],
    },
    {
        'slug': 'counselling-booked-confirmation',
        'name': 'Counselling / Demo Session Confirmation',
        'channel': MessageTemplate.Channel.BOTH,
        'category': MessageTemplate.Category.COUNSELLING,
        'subject': 'Confirmed: Your 1-on-1 {{course}} Counselling Session',
        'body_text': (
            'Hello {{student_name}},\n\n'
            'Your 1-on-1 counselling session for {{course}} with {{caller_name}} is confirmed! '
            'Please keep your academic marksheets/NEET details handy so we can shortlist the best colleges within your budget.'
        ),
        'cta_label': 'Join Counselling Session',
        'wa_meta_template_name': 'vaani_counselling_confirmed',
        'wa_meta_body_vars': ['student_name', 'course', 'caller_name'],
    },
    {
        'slug': 'admission-congratulations',
        'name': 'Admission Confirmed Congratulations',
        'channel': MessageTemplate.Channel.BOTH,
        'category': MessageTemplate.Category.UTILITY,
        'subject': 'Congratulations {{student_name}}! Your {{course}} Admission is Confirmed',
        'body_text': (
            'Congratulations {{student_name}}!\n\n'
            'We are thrilled to confirm your {{course}} admission milestone with Vaani Admissions. '
            'Our onboarding desk will guide you through document verification, apostille/visa formalities, and travel briefings.'
        ),
        'wa_meta_template_name': 'vaani_admission_congrats',
        'wa_meta_body_vars': ['student_name', 'course'],
    },
]

STARTER_RULES = [
    {
        'name': 'Instant Welcome on New Lead',
        'description': 'Automatically welcomes every new enquiry via WhatsApp & Email with intro video/guide.',
        'trigger': AutomationRule.Trigger.LEAD_CREATED,
        'channel': AutomationRule.Channel.BOTH,
        'template_slug': 'welcome-new-enquiry',
        'conditions': {},
        'delay_minutes': 0,
        'cooldown_hours': 72,
    },
    {
        'name': 'Priority Brochure When Lead Becomes Hot (80+)',
        'description': 'Fires automatically when AI Lead Score reaches Hot (80–100) to accelerate conversion.',
        'trigger': AutomationRule.Trigger.LEAD_TEMP_HOT,
        'channel': AutomationRule.Channel.BOTH,
        'template_slug': 'hot-lead-priority-offer',
        'conditions': {},
        'delay_minutes': 2,
        'cooldown_hours': 168,
    },
    {
        'name': 'Auto WhatsApp on No-Answer Call',
        'description': 'Sends a polite WhatsApp check-in immediately when a call ends as No Answer.',
        'trigger': AutomationRule.Trigger.CALL_OUTCOME,
        'channel': AutomationRule.Channel.WHATSAPP,
        'template_slug': 'missed-call-followup',
        'conditions': {'target_outcome': 'NO_ANSWER'},
        'delay_minutes': 1,
        'cooldown_hours': 24,
    },
    {
        'name': 'Counselling Confirmation & Meeting Link',
        'description': 'Sends confirmation details + Google Meet link whenever Counselling is booked.',
        'trigger': AutomationRule.Trigger.COUNSELLING_BOOKED,
        'channel': AutomationRule.Channel.BOTH,
        'template_slug': 'counselling-booked-confirmation',
        'conditions': {},
        'delay_minutes': 0,
        'cooldown_hours': 12,
    },
    {
        'name': 'Admission Confirmation Celebration',
        'description': 'Sends official congratulations on WhatsApp & Email when Admission is recorded.',
        'trigger': AutomationRule.Trigger.ADMISSION_CREATED,
        'channel': AutomationRule.Channel.BOTH,
        'template_slug': 'admission-congratulations',
        'conditions': {},
        'delay_minutes': 0,
        'cooldown_hours': 720,
    },
]


class Command(BaseCommand):
    help = 'Creates default ChannelConfigs, omnichannel templates, and starter AutomationRules (disabled by default).'

    def handle(self, *args, **options):
        get_or_init_channel_config(ChannelConfig.Channel.WHATSAPP)
        get_or_init_channel_config(ChannelConfig.Channel.EMAIL)

        tpl_map = {}
        created_tpls = 0
        for item in STARTER_TEMPLATES:
            tpl, created = MessageTemplate.objects.get_or_create(
                slug=item['slug'],
                defaults={k: v for k, v in item.items() if k != 'slug'},
            )
            tpl_map[item['slug']] = tpl
            if created:
                created_tpls += 1

        created_rules = 0
        for r in STARTER_RULES:
            tpl = tpl_map[r['template_slug']]
            _, created = AutomationRule.objects.get_or_create(
                name=r['name'],
                defaults={
                    'description': r['description'],
                    'trigger': r['trigger'],
                    'channel': r['channel'],
                    'template': tpl,
                    'conditions': r['conditions'],
                    'delay_minutes': r['delay_minutes'],
                    'cooldown_hours': r['cooldown_hours'],
                    'is_active': False,  # Safe by default until admin enables!
                },
            )
            if created:
                created_rules += 1

        self.stdout.write(
            self.style.SUCCESS(
                f'Messaging defaults ready: 2 channels initialized, {created_tpls} new templates, {created_rules} new auto-rules.'
            )
        )
