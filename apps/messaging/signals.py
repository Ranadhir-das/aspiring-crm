"""Domain event signal hooks for Vaani Omnichannel Auto-Messages (AutomationRule).

All evaluations execute strictly inside transaction.on_commit() and fail safely so
messaging never blocks or breaks core CRM lead/call/counselling/admission saves.
"""
import logging
from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from apps.calls.models import Call
from apps.followups.models import FollowUp
from apps.leads.models import Admission, Counselling, Lead
from .models import AutomationRule

logger = logging.getLogger(__name__)


def _dispatch_event_on_commit(trigger: str, lead_id: int, extra: dict | None = None):
    if not lead_id:
        return

    def _run():
        try:
            # Fast bailout when no active rules exist for this trigger (1 lightweight EXISTS query)
            if not AutomationRule.objects.filter(trigger=trigger, is_active=True).exists():
                return
            lead = Lead.objects.select_related('assigned_caller', 'service_type').filter(pk=lead_id).first()
            if not lead:
                return
            from .services import trigger_automations_for_event
            trigger_automations_for_event(trigger, lead, context_extra=extra or {})
        except Exception:
            logger.exception('Automation trigger %s failed for lead_id=%s', trigger, lead_id)

    transaction.on_commit(_run)


@receiver(pre_save, sender=Lead, dispatch_uid='messaging_lead_pre_save')
def messaging_lead_pre_save(sender, instance, **kwargs):
    if not instance.pk:
        instance._msg_prev_status = None
        instance._msg_prev_temp = None
        return
    prev = Lead.objects.filter(pk=instance.pk).values('status', 'ai_temperature').first()
    if prev:
        instance._msg_prev_status = prev['status']
        instance._msg_prev_temp = prev['ai_temperature']
    else:
        instance._msg_prev_status = None
        instance._msg_prev_temp = None


@receiver(post_save, sender=Lead, dispatch_uid='messaging_lead_post_save')
def messaging_lead_post_save(sender, instance, created, **kwargs):
    if created:
        _dispatch_event_on_commit(AutomationRule.Trigger.LEAD_CREATED, instance.pk)
        return

    prev_status = getattr(instance, '_msg_prev_status', None)
    prev_temp = getattr(instance, '_msg_prev_temp', None)

    if prev_status is not None and prev_status != instance.status:
        _dispatch_event_on_commit(
            AutomationRule.Trigger.LEAD_STATUS_CHANGED,
            instance.pk,
            {'previous_status': prev_status, 'new_status': instance.status},
        )

    if prev_temp is not None and prev_temp != instance.ai_temperature:
        if instance.ai_temperature == Lead.Temperature.HOT:
            _dispatch_event_on_commit(AutomationRule.Trigger.LEAD_TEMP_HOT, instance.pk)
        elif instance.ai_temperature == Lead.Temperature.WARM:
            _dispatch_event_on_commit(AutomationRule.Trigger.LEAD_TEMP_WARM, instance.pk)


@receiver(post_save, sender=Call, dispatch_uid='messaging_call_post_save')
def messaging_call_post_save(sender, instance, created, **kwargs):
    if created and instance.lead_id and instance.outcome:
        _dispatch_event_on_commit(
            AutomationRule.Trigger.CALL_OUTCOME,
            instance.lead_id,
            {'outcome': instance.outcome, 'call_id': instance.pk},
        )


@receiver(post_save, sender=Counselling, dispatch_uid='messaging_counselling_post_save')
def messaging_counselling_post_save(sender, instance, created, **kwargs):
    if created and instance.lead_id:
        extra = {}
        if getattr(instance, 'google_meet_link', ''):
            extra['cta_url'] = instance.google_meet_link
            extra['video_url'] = instance.google_meet_link
        _dispatch_event_on_commit(AutomationRule.Trigger.COUNSELLING_BOOKED, instance.lead_id, extra)


@receiver(post_save, sender=Admission, dispatch_uid='messaging_admission_post_save')
def messaging_admission_post_save(sender, instance, created, **kwargs):
    if created and instance.lead_id:
        _dispatch_event_on_commit(AutomationRule.Trigger.ADMISSION_CREATED, instance.lead_id)


@receiver(post_save, sender=FollowUp, dispatch_uid='messaging_followup_post_save')
def messaging_followup_post_save(sender, instance, created, **kwargs):
    if created and instance.lead_id:
        _dispatch_event_on_commit(AutomationRule.Trigger.FOLLOWUP_SCHEDULED, instance.lead_id)
