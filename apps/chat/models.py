from django.conf import settings
from django.db import models
from apps.tenants.scoping import TenantScopedModelMixin

USER = settings.AUTH_USER_MODEL


def sender_name(user):
    return user.get_full_name() or user.username


class ChatChannel(TenantScopedModelMixin):
    class Kind(models.TextChoices):
        GENERAL = 'GENERAL', 'General'
        GROUP = 'GROUP', 'Group'

    organization = models.ForeignKey(
        'tenants.Organization', null=True, blank=True, on_delete=models.CASCADE,
        related_name='chat_channels', db_index=True,
    )
    name = models.CharField(max_length=100)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.GROUP)
    description = models.CharField(max_length=255, blank=True)
    # Membership only matters for GROUP channels — GENERAL is implicitly everyone
    # (see ChatChannel.visible_to) so it never needs syncing when employees join.
    members = models.ManyToManyField(USER, related_name='chat_channels', blank=True)
    created_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['organization', 'name'], name='unique_org_chat_channel_name'),
        ]

    def __str__(self):
        return self.name

    @staticmethod
    def visible_to(user):
        qs = ChatChannel.objects.filter(
            models.Q(kind=ChatChannel.Kind.GENERAL) | models.Q(members=user)
        )
        org_id = getattr(user, 'organization_id', None)
        if org_id is not None:
            qs = qs.filter(organization_id=org_id)
        return qs.distinct()

    def is_member(self, user):
        org_id = getattr(user, 'organization_id', None)
        if org_id is not None and self.organization_id is not None and self.organization_id != org_id:
            return False
        return self.kind == self.Kind.GENERAL or self.members.filter(pk=user.pk).exists()


class ChatMessage(models.Model):
    channel = models.ForeignKey(ChatChannel, on_delete=models.CASCADE, related_name='messages')
    sender = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='chat_messages')
    text = models.TextField(max_length=4000, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def as_payload(self):
        return {
            'id': self.pk,
            'channel': self.channel_id,
            'sender_id': self.sender_id,
            'sender_name': sender_name(self.sender),
            'text': self.text,
            'attachments': [
                {
                    'id': a.pk,
                    'original_name': a.original_name,
                    'mime_type': a.mime_type,
                    'file_size': a.file_size,
                    'file_url': f'/api/v1/mobile/chat/attachments/{a.pk}/download/',
                    'created_at': a.created_at.isoformat(),
                }
                for a in self.attachments.all()
            ],
            'created_at': self.created_at.isoformat(),
        }


class ChatAttachment(models.Model):
    message = models.ForeignKey(ChatMessage, on_delete=models.CASCADE, related_name='attachments')
    file = models.FileField(upload_to='chat_attachments/%Y/%m/')
    original_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=100)
    file_size = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"{self.original_name} (Msg #{self.message_id})"

