from django.conf import settings
from django.db import models
from apps.tenants.scoping import TenantScopedModelMixin


class Notification(TenantScopedModelMixin):
    organization = models.ForeignKey(
        'tenants.Organization', null=True, blank=True, on_delete=models.CASCADE,
        related_name='notifications', db_index=True,
    )
    class Type(models.TextChoices):
        LEAD_ASSIGNED = 'LEAD_ASSIGNED', 'Lead assigned'
        TEAM_CHAT = 'TEAM_CHAT', 'Team chat message'
        NOTICE = 'NOTICE', 'Notice published'
        FOLLOWUP_DUE = 'FOLLOWUP_DUE', 'Follow-up due'
        COUNSELOR_LEAD_FORWARDED = 'COUNSELOR_LEAD_FORWARDED', 'Lead forwarded to counselor'
        ADMISSION_REQUESTED = 'ADMISSION_REQUESTED', 'Admission requested'
        ATTENDANCE_REMINDER = 'ATTENDANCE_REMINDER', 'Attendance reminder'
        LEAVE_REQUEST = 'LEAVE_REQUEST', 'Leave request'
        PENDING_LEADS = 'PENDING_LEADS', 'Pending leads alert'
        ATTENDANCE_CORRECTION = 'ATTENDANCE_CORRECTION', 'Attendance correction request'
        WORK_REPORT_REMINDER = 'WORK_REPORT_REMINDER', 'Work report reminder'
        PROJECT_DUE_DATE = 'PROJECT_DUE_DATE', 'Project due date update'
        PROJECT_ASSIGNED = 'PROJECT_ASSIGNED', 'Project assigned'
        PROJECT_COMPLETION = 'PROJECT_COMPLETION', 'Project completion update'
        QUIZ_ASSIGNED = 'QUIZ_ASSIGNED', 'Quiz assigned'

    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                                  related_name='notifications')
    type = models.CharField(max_length=40, choices=Type.choices)
    title = models.CharField(max_length=255)
    body = models.TextField()
    data = models.JSONField(default=dict)
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['recipient', 'is_read'], name='notification_owner_unread'),
            models.Index(fields=['recipient', '-created_at', '-id'], name='notification_owner_recent'),
        ]

    def __str__(self):
        return f'{self.type} #{self.pk}'
