from django.conf import settings
from django.db import models
from apps.tenants.scoping import TenantScopedModelMixin


class FollowUp(TenantScopedModelMixin):
    organization = models.ForeignKey(
        'tenants.Organization', null=True, blank=True, on_delete=models.CASCADE,
        related_name='followups', db_index=True,
    )
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        COMPLETED = "COMPLETED", "Completed"
        CANCELLED = "CANCELLED", "Cancelled"

    call = models.OneToOneField("calls.Call", null=True, blank=True, on_delete=models.SET_NULL, related_name="followup")
    phone_number = models.CharField(max_length=30, blank=True)

    lead = models.ForeignKey(
        "leads.Lead",
        on_delete=models.CASCADE,
        related_name="followups",
        null=True, blank=True,
    )

    caller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="followups",
        limit_choices_to={"role": "CALLER"},
    )

    scheduled_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True, editable=False)
    alert_sent_at = models.DateTimeField(null=True, blank=True, db_index=True)

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )

    notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['status', 'scheduled_at'], name='idx_fu_status_sched'),
            models.Index(fields=['caller', 'status', 'scheduled_at'], name='idx_fu_caller_status_sched'),
            models.Index(fields=['organization', 'status', 'scheduled_at'], name='idx_fu_org_status_sched'),
        ]

    def save(self, *args, **kwargs):
        from django.utils import timezone
        update_fields = kwargs.get("update_fields")
        update_fields = set(update_fields) if update_fields is not None else None
        if self.status == self.Status.COMPLETED and not self.completed_at:
            self.completed_at = timezone.now()
            if update_fields is not None:
                update_fields.add("completed_at")
        if self.pk and self.status == self.Status.PENDING and self.alert_sent_at:
            old_scheduled_at = (
                FollowUp.objects.filter(pk=self.pk)
                .values_list("scheduled_at", flat=True)
                .first()
            )
            if (
                old_scheduled_at is not None
                and self.scheduled_at != old_scheduled_at
                and self.scheduled_at > timezone.now()
            ):
                self.alert_sent_at = None
                if update_fields is not None:
                    update_fields.add("alert_sent_at")
        if update_fields is not None:
            kwargs["update_fields"] = update_fields
        super().save(**kwargs)

    def __str__(self):
        return f"{self.lead.name if self.lead_id else self.phone_number} - {self.scheduled_at}"