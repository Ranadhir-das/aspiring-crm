from django.conf import settings
from django.db import models
from apps.tenants.scoping import TenantScopedModelMixin
from .recording_storage import recording_storage


class Call(TenantScopedModelMixin):
    organization = models.ForeignKey(
        'tenants.Organization', null=True, blank=True, on_delete=models.CASCADE,
        related_name='calls', db_index=True,
    )
    from apps.leads.courses import Course
    whatsapp_message = models.TextField(blank=True, max_length=4000)
    whatsapp_template = models.ForeignKey('leads.WhatsAppTemplate', null=True, blank=True,
                                         on_delete=models.SET_NULL, related_name='outcome_calls')
    selected_course = models.CharField(max_length=20, choices=Course.choices, null=True, blank=True)
    selected_course_custom = models.CharField(max_length=150, blank=True)
    expected_admission_year = models.PositiveSmallIntegerField(null=True, blank=True)
    course_classification = models.CharField(max_length=7, blank=True, editable=False,
        choices=[('OWN', 'Own course'), ('OTHER', 'Other course'), ('UNKNOWN', 'Unknown preferred course')])

    @property
    def selected_course_label(self):
        from apps.leads.courses import course_label
        return course_label(self.selected_course, self.selected_course_custom)

    @property
    def outcome_points(self):
        if hasattr(self, '_prefetched_objects_cache') and 'points_entries' in self._prefetched_objects_cache:
            return sum(p.points for p in self.points_entries.all() if p.event in ['INTERESTED_LEAD', 'INTERESTED'])
        return sum(self.points_entries.filter(event__in=['INTERESTED_LEAD', 'INTERESTED']).values_list('points', flat=True))

    client_event_id = models.UUIDField(null=True, blank=True, help_text="Optional idempotency key supplied by the caller app.")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["caller", "client_event_id"], condition=models.Q(client_event_id__isnull=False), name="unique_caller_call_event")]
        indexes = [
            models.Index(fields=["caller", "started_at"]),
            models.Index(fields=["caller", "direction", "started_at"]),
            models.Index(fields=["started_at"], name="idx_call_started_at"),
            models.Index(fields=["submission_fingerprint"], name="idx_call_sub_fp"),
            models.Index(fields=["organization", "phone_identity"], name="idx_call_org_phone_id"),
            models.Index(fields=["organization", "started_at"], name="idx_call_org_started"),
        ]


    class Direction(models.TextChoices):
        OUTBOUND = "OUTBOUND", "Outgoing"
        INBOUND = "INBOUND", "Incoming"

    class Outcome(models.TextChoices):
        INTERESTED = "INTERESTED", "Interested"
        NOT_INTERESTED = "NOT_INTERESTED", "Not Interested"
        NO_ANSWER = "NO_ANSWER", "No Answer"
        BUSY = "BUSY", "Busy"
        CALL_BACK = "CALL_BACK", "Call Back"
        WRONG_NUMBER = "WRONG_NUMBER", "Wrong Number"
        FORWARDED_CALLS = "FORWARDED_CALLS", "Forwarded Calls"
        NO_CANDIDATE = "NO_CANDIDATE", "No Candidate"
        DISCONNECTED = "DISCONNECTED", "Disconnected"
        ADMISSION_DONE = "ADMISSION_DONE", "Admission Done"
        ALL_WAITING = "ALL_WAITING", "Call Waiting"
        NOT_REACHABLE = "NOT_REACHABLE", "Not Reachable"
        RINGING = "RINGING", "Ringing"
        ADMISSION_DONE_BY_OTHER_CONSULTANCY = "ADMISSION_DONE_BY_OTHER_CONSULTANCY", "Admission done by other consultancy"
        B2B = "B2B", "B2B"
        CONVERTED = "CONVERTED", "Converted"
        FOLLOW_UP_REQUIRED = "FOLLOW_UP_REQUIRED", "Follow-up Required"

    phone_number = models.CharField(max_length=30, blank=True, db_index=True)
    phone_identity = models.CharField(max_length=24, blank=True, default='', db_index=True, editable=False)
    direction = models.CharField(
        max_length=10,
        choices=Direction.choices,
        default=Direction.OUTBOUND,
        db_index=True,
    )
    submission_fingerprint = models.CharField(max_length=64, blank=True, editable=False)

    lead = models.ForeignKey(
        "leads.Lead",
        on_delete=models.CASCADE,
        related_name="calls",
        null=True, blank=True,
    )

    caller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="calls_made",
        limit_choices_to={
            "role": "CALLER",
        },
    )

    started_at = models.DateTimeField()

    ended_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    duration_seconds = models.PositiveIntegerField(
        default=0,
    )

    outcome = models.CharField(
        max_length=50,
        choices=Outcome.choices,
        blank=True,
    )

    notes = models.TextField(
        blank=True,
    )

    created_at = models.DateTimeField(
        auto_now_add=True,
    )

    def save(self, *args, **kwargs):
        from .phone import phone_identity as _compute_phone_identity
        computed = _compute_phone_identity(self.phone_number or (self.lead.phone if self.lead_id else ''))[:24]
        if computed != self.phone_identity:
            self.phone_identity = computed
            if kwargs.get('update_fields') is not None:
                uf = set(kwargs['update_fields'])
                uf.add('phone_identity')
                kwargs['update_fields'] = list(uf)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.lead.name if self.lead_id else self.phone_number} - {self.get_outcome_display() or 'Call'}"


class CallRecording(models.Model):
    class SourceType(models.TextChoices):
        OEM_AUTO_SYNC = 'OEM_AUTO_SYNC', 'Auto-Synced (Device Recorder)'
        MANUAL_ATTACH = 'MANUAL_ATTACH', 'Manual Attach / Share'
        DEVICE_MIC = 'DEVICE_MIC', 'Legacy App Recorder'

    class TranscriptStatus(models.TextChoices):
        NONE = 'NONE', 'Not Requested'
        PENDING = 'PENDING', 'Pending'
        PROCESSING = 'PROCESSING', 'Processing'
        COMPLETED = 'COMPLETED', 'Completed'
        FAILED = 'FAILED', 'Failed'

    class Sentiment(models.TextChoices):
        POSITIVE = 'POSITIVE', 'Positive'
        NEUTRAL = 'NEUTRAL', 'Neutral'
        HESITANT = 'HESITANT', 'Hesitant'
        NEGATIVE = 'NEGATIVE', 'Negative'

    call = models.OneToOneField(Call, on_delete=models.CASCADE, related_name='recording')
    file = models.FileField(storage=recording_storage, upload_to='call-recordings/%Y/%m/%d/')
    duration_seconds = models.PositiveIntegerField(default=0)
    file_size = models.PositiveBigIntegerField(default=0)
    # Distinguish an identical retry after a lost response from a replacement.
    sha256 = models.CharField(max_length=64, editable=False)
    source_sha256 = models.CharField(max_length=64, blank=True, default='', db_index=True, editable=False)
    source_type = models.CharField(max_length=24, choices=SourceType.choices, default=SourceType.OEM_AUTO_SYNC)
    original_filename = models.CharField(max_length=255, blank=True, default='')
    original_format = models.CharField(max_length=16, blank=True, default='')
    content_type = models.CharField(max_length=64, default='audio/mp4')
    # AI transcript (Hindi, English, Hinglish) & structured summary (Key Points + Objections)
    transcript_status = models.CharField(
        max_length=20,
        choices=TranscriptStatus.choices,
        default=TranscriptStatus.NONE,
        db_index=True,
    )
    transcript_text = models.TextField(blank=True, default='')
    transcript_segments = models.JSONField(default=list, blank=True)
    transcript_variants = models.JSONField(default=dict, blank=True)
    ai_summary = models.TextField(blank=True, default='')
    ai_key_points = models.JSONField(default=list, blank=True)
    ai_objections = models.JSONField(default=list, blank=True)
    ai_language = models.CharField(max_length=24, blank=True, default='')
    ai_sentiment = models.CharField(max_length=16, choices=Sentiment.choices, blank=True, default='')
    ai_next_action = models.CharField(max_length=255, blank=True, default='')
    ai_provider = models.CharField(max_length=64, blank=True, default='')
    transcript_error = models.TextField(blank=True, default='')
    transcript_attempts = models.PositiveSmallIntegerField(default=0)
    transcript_priority = models.PositiveSmallIntegerField(default=0, db_index=True)
    transcribed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def duration_display(self):
        return f'{self.duration_seconds // 60:02d}:{self.duration_seconds % 60:02d}'

    @property
    def download_extension(self):
        from pathlib import Path
        ext = Path(self.file.name).suffix.lower() if self.file and self.file.name else '.m4a'
        return ext or '.m4a'

    @property
    def has_ai_insights(self):
        return self.transcript_status == self.TranscriptStatus.COMPLETED and bool(
            self.ai_summary or self.transcript_text
        )

    @property
    def objections_count(self):
        return len(self.ai_objections) if isinstance(self.ai_objections, list) else 0


class IncomingEnquiryCall(TenantScopedModelMixin):
    """Unmatched incoming or missed device calls captured as caller enquiries.

    Numbers already present as CRM Leads continue to sync directly into `Call`
    under the existing lead workflow. New incoming/missed numbers land here so
    callers can listen to recordings, call back (once or multiple times), record
    an outcome & notes, and optionally convert them into CRM leads — with full
    admin visibility.
    """
    organization = models.ForeignKey(
        'tenants.Organization', null=True, blank=True, on_delete=models.CASCADE,
        related_name='enquiry_calls', db_index=True,
    )
    from apps.leads.courses import Course

    class CallType(models.TextChoices):
        RECEIVED = 'RECEIVED', 'Received'
        MISSED = 'MISSED', 'Missed'

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        CALLED_BACK = 'CALLED_BACK', 'Called Back'
        RESOLVED = 'RESOLVED', 'Saved'
        IGNORED = 'IGNORED', 'Ignored'

    caller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='enquiry_calls',
    )
    phone_number = models.CharField(max_length=30, db_index=True)
    phone_identity = models.CharField(max_length=20, db_index=True)
    caller_contact_name = models.CharField(max_length=200, blank=True, default='')
    student_name = models.CharField(max_length=200, blank=True, default='')

    call_type = models.CharField(
        max_length=12,
        choices=CallType.choices,
        default=CallType.RECEIVED,
        db_index=True,
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )

    started_at = models.DateTimeField(db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.PositiveIntegerField(default=0)
    device_call_log_id = models.CharField(max_length=64, blank=True, default='')
    client_event_id = models.UUIDField(null=True, blank=True)
    source = models.CharField(max_length=24, default='CALL_LOG')

    # Audio recording attached directly to this incoming enquiry call
    recording_file = models.FileField(
        storage=recording_storage,
        upload_to='enquiry-recordings/%Y/%m/%d/',
        blank=True,
        null=True,
    )
    recording_duration_seconds = models.PositiveIntegerField(default=0)
    recording_file_size = models.PositiveBigIntegerField(default=0)
    recording_sha256 = models.CharField(max_length=64, blank=True, default='', editable=False)
    recording_source_sha256 = models.CharField(max_length=64, blank=True, default='', db_index=True, editable=False)
    recording_source_type = models.CharField(
        max_length=24,
        choices=CallRecording.SourceType.choices,
        default=CallRecording.SourceType.OEM_AUTO_SYNC,
    )
    recording_original_filename = models.CharField(max_length=255, blank=True, default='')
    recording_original_format = models.CharField(max_length=16, blank=True, default='')
    recording_content_type = models.CharField(max_length=64, blank=True, default='audio/mp4')
    recording_uploaded_at = models.DateTimeField(null=True, blank=True)

    # Callback & Outcome fields
    outcome = models.CharField(max_length=50, choices=Call.Outcome.choices, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    selected_course = models.CharField(max_length=20, choices=Course.choices, null=True, blank=True)
    selected_course_custom = models.CharField(max_length=150, blank=True, default='')
    expected_admission_year = models.PositiveSmallIntegerField(null=True, blank=True)
    callback_at = models.DateTimeField(null=True, blank=True)
    callback_attempts = models.PositiveSmallIntegerField(default=0)
    last_called_back_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    ignored_reason = models.CharField(max_length=120, blank=True, default='')

    # Links to CRM entities once saved/converted
    created_lead = models.ForeignKey(
        'leads.Lead',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='origin_enquiry_calls',
    )
    linked_call = models.ForeignKey(
        Call,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='enquiry_origins',
    )
    followup = models.ForeignKey(
        'followups.FollowUp',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='origin_enquiry_calls',
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-started_at', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['caller', 'client_event_id'],
                condition=models.Q(client_event_id__isnull=False),
                name='unique_caller_enquiry_call_event',
            ),
        ]
        indexes = [
            models.Index(fields=['caller', 'status', 'started_at']),
            models.Index(fields=['caller', 'call_type', 'started_at']),
            models.Index(fields=['phone_identity', 'started_at']),
        ]

    @property
    def display_name(self):
        if self.student_name:
            return self.student_name
        if self.created_lead_id:
            try:
                if self.created_lead and self.created_lead.name:
                    return self.created_lead.name
            except Exception:
                pass
        if self.caller_contact_name:
            return self.caller_contact_name
        return self.phone_number

    @property
    def selected_course_label(self):
        from apps.leads.courses import course_label
        return course_label(self.selected_course, self.selected_course_custom)

    @property
    def has_own_recording(self):
        return bool(self.recording_file and self.recording_file.name)

    @property
    def has_recording(self):
        if self.has_own_recording:
            return True
        if self.linked_call_id:
            try:
                return getattr(self.linked_call, 'recording', None) is not None
            except Exception:
                return False
        return False

    @property
    def effective_recording_duration(self):
        if self.has_own_recording:
            return self.recording_duration_seconds or self.duration_seconds
        if self.linked_call_id:
            try:
                rec = getattr(self.linked_call, 'recording', None)
                if rec is not None:
                    return rec.duration_seconds
            except Exception:
                pass
        return 0

    @property
    def duration_display(self):
        return f'{self.duration_seconds // 60:02d}:{self.duration_seconds % 60:02d}'

    @property
    def recording_duration_display(self):
        sec = self.effective_recording_duration
        return f'{sec // 60:02d}:{sec % 60:02d}'

    @property
    def download_extension(self):
        from pathlib import Path
        if self.recording_file and self.recording_file.name:
            return Path(self.recording_file.name).suffix.lower() or '.m4a'
        if self.linked_call_id:
            try:
                rec = getattr(self.linked_call, 'recording', None)
                if rec is not None:
                    return rec.download_extension
            except Exception:
                pass
        return '.m4a'

    def __str__(self):
        return f"{self.display_name} ({self.get_call_type_display()}) - {self.get_status_display()}"
