from django.conf import settings
from django.db import models
from django.utils import timezone
from apps.tenants.scoping import TenantScopedModelMixin


USER = settings.AUTH_USER_MODEL


class Quiz(TenantScopedModelMixin):
    organization = models.ForeignKey(
        'tenants.Organization', null=True, blank=True, on_delete=models.CASCADE,
        related_name='quizzes', db_index=True,
    )
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        PUBLISHED = 'PUBLISHED', 'Published'
        ARCHIVED = 'ARCHIVED', 'Archived'

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    instructions = models.TextField(blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )

    # AI Camera Proctoring controls (per quiz — only enforced when toggled ON)
    camera_proctoring_enabled = models.BooleanField(default=False)
    max_warnings = models.PositiveSmallIntegerField(
        default=5,
        help_text='Number of proctoring warnings before auto-submitting (0 = flag only, never auto-submit).',
    )
    auto_submit_on_max_warnings = models.BooleanField(default=True)

    # Quiz behavior & visibility toggles
    shuffle_questions = models.BooleanField(default=False)
    shuffle_options = models.BooleanField(default=False)
    reveal_answers_after_submit = models.BooleanField(default=False)
    show_leaderboard_to_employees = models.BooleanField(default=True)
    pass_percentage = models.PositiveSmallIntegerField(default=60)
    due_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        USER,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_quizzes',
    )
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['status', '-created_at']),
            models.Index(fields=['organization', 'status', '-created_at'], name='idx_quiz_org_status'),
        ]

    def __str__(self):
        return f'{self.title} ({self.get_status_display()})'

    @property
    def is_overdue(self):
        return bool(self.due_at and self.due_at < timezone.now())


class QuizQuestion(models.Model):
    class QuestionType(models.TextChoices):
        MCQ = 'MCQ', 'Multiple Choice (4 Options)'
        TRUE_FALSE = 'TRUE_FALSE', 'True / False'

    class OptionKey(models.TextChoices):
        A = 'A', 'Option A'
        B = 'B', 'Option B'
        C = 'C', 'Option C'
        D = 'D', 'Option D'

    quiz = models.ForeignKey(Quiz, on_delete=models.CASCADE, related_name='questions')
    order = models.PositiveIntegerField(default=1)
    question_type = models.CharField(
        max_length=16,
        choices=QuestionType.choices,
        default=QuestionType.MCQ,
    )
    question_text = models.TextField()
    option_a = models.CharField(max_length=500)
    option_b = models.CharField(max_length=500)
    option_c = models.CharField(max_length=500, blank=True, default='')
    option_d = models.CharField(max_length=500, blank=True, default='')
    correct_option = models.CharField(max_length=1, choices=OptionKey.choices)
    points = models.PositiveSmallIntegerField(default=1)
    explanation = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'id']
        indexes = [
            models.Index(fields=['quiz', 'order']),
        ]

    def __str__(self):
        return f'Q{self.order}: {self.question_text[:60]}'

    def options_list(self):
        opts = [
            {'key': 'A', 'text': self.option_a},
            {'key': 'B', 'text': self.option_b},
        ]
        if self.question_type == self.QuestionType.MCQ:
            if self.option_c:
                opts.append({'key': 'C', 'text': self.option_c})
            if self.option_d:
                opts.append({'key': 'D', 'text': self.option_d})
        return opts

    def option_text(self, key):
        mapping = {
            'A': self.option_a,
            'B': self.option_b,
            'C': self.option_c,
            'D': self.option_d,
        }
        return mapping.get((key or '').upper(), '')


class QuizAssignment(models.Model):
    class Status(models.TextChoices):
        ASSIGNED = 'ASSIGNED', 'Assigned'
        IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
        COMPLETED = 'COMPLETED', 'Completed'
        AUTO_SUBMITTED = 'AUTO_SUBMITTED', 'Auto-Submitted'

    quiz = models.ForeignKey(Quiz, on_delete=models.CASCADE, related_name='assignments')
    employee = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='quiz_assignments')
    assigned_by = models.ForeignKey(
        USER,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_quizzes',
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ASSIGNED,
        db_index=True,
    )
    notified_at = models.DateTimeField(null=True, blank=True)
    assigned_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('quiz', 'employee')]
        ordering = ['-assigned_at', '-id']
        indexes = [
            models.Index(fields=['employee', 'status']),
            models.Index(fields=['quiz', 'status']),
        ]

    def __str__(self):
        return f'{self.quiz_id} -> {self.employee_id} ({self.status})'


class QuizAttempt(models.Model):
    class SubmissionReason(models.TextChoices):
        USER_SUBMIT = 'USER_SUBMIT', 'Submitted by employee'
        MAX_WARNINGS_AUTO_SUBMIT = 'MAX_WARNINGS_AUTO_SUBMIT', 'Auto-submitted (proctoring warnings)'

    class ProctorStatus(models.TextChoices):
        NOT_REQUIRED = 'NOT_REQUIRED', 'Camera Not Required'
        CLEAN = 'CLEAN', 'Verified Clean'
        FLAGGED = 'FLAGGED', 'Flagged for Review'
        HIGH_RISK = 'HIGH_RISK', 'High Risk'

    assignment = models.OneToOneField(
        QuizAssignment,
        on_delete=models.CASCADE,
        related_name='attempt',
    )
    quiz = models.ForeignKey(Quiz, on_delete=models.CASCADE, related_name='attempts')
    employee = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='quiz_attempts')
    question_order = models.JSONField(default=list)
    option_orders = models.JSONField(default=dict)

    started_at = models.DateTimeField(default=timezone.now)
    submitted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    total_duration_seconds = models.PositiveIntegerField(default=0)

    total_questions = models.PositiveSmallIntegerField(default=0)
    answered_count = models.PositiveSmallIntegerField(default=0)
    correct_count = models.PositiveSmallIntegerField(default=0)
    wrong_count = models.PositiveSmallIntegerField(default=0)
    skipped_count = models.PositiveSmallIntegerField(default=0)
    score_points = models.PositiveIntegerField(default=0)
    max_points = models.PositiveIntegerField(default=0)
    score_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    passed = models.BooleanField(default=False)

    submission_reason = models.CharField(
        max_length=32,
        choices=SubmissionReason.choices,
        default=SubmissionReason.USER_SUBMIT,
    )

    # AI Camera Proctoring audit fields
    proctoring_enabled = models.BooleanField(default=False)
    warning_count = models.PositiveSmallIntegerField(default=0)
    integrity_score = models.PositiveSmallIntegerField(default=100)
    proctor_status = models.CharField(
        max_length=16,
        choices=ProctorStatus.choices,
        default=ProctorStatus.NOT_REQUIRED,
    )
    proctor_summary = models.JSONField(default=dict)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-submitted_at', '-started_at']
        indexes = [
            models.Index(fields=['quiz', 'submitted_at']),
            models.Index(fields=['quiz', '-score_percentage', 'total_duration_seconds']),
        ]

    def __str__(self):
        return f'Attempt #{self.pk} ({self.employee_id} on quiz #{self.quiz_id})'

    @property
    def is_submitted(self):
        return self.submitted_at is not None


class QuizAnswer(models.Model):
    attempt = models.ForeignKey(QuizAttempt, on_delete=models.CASCADE, related_name='answers')
    question = models.ForeignKey(QuizQuestion, on_delete=models.CASCADE, related_name='answers')
    selected_option = models.CharField(max_length=1, blank=True, default='')
    is_correct = models.BooleanField(default=False)
    points_earned = models.PositiveSmallIntegerField(default=0)
    duration_seconds = models.PositiveIntegerField(default=0)
    visit_count = models.PositiveSmallIntegerField(default=0)
    answered_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('attempt', 'question')]
        ordering = ['question__order', 'id']

    def __str__(self):
        return f'Ans #{self.pk} Q{self.question_id}={self.selected_option or "-"}'


class QuizProctorEvent(models.Model):
    class EventType(models.TextChoices):
        BASELINE = 'BASELINE', 'Session Start Photo'
        CHECKPOINT = 'CHECKPOINT', 'Periodic Checkpoint'
        NO_FACE = 'NO_FACE', 'Face Not Visible'
        MULTIPLE_FACES = 'MULTIPLE_FACES', 'Multiple Faces Detected'
        LOOKING_AWAY = 'LOOKING_AWAY', 'Looking Away / Head Turned'
        FACE_MOVEMENT = 'FACE_MOVEMENT', 'Face Movement / Gaze Shift'
        CAMERA_COVERED = 'CAMERA_COVERED', 'Camera Blocked / Dark'
        APP_SWITCH = 'APP_SWITCH', 'Switched App / Backgrounded'
        CAMERA_DENIED = 'CAMERA_DENIED', 'Camera Permission Denied'

    class Severity(models.TextChoices):
        INFO = 'INFO', 'Info'
        WARNING = 'WARNING', 'Warning'
        CRITICAL = 'CRITICAL', 'Critical'

    attempt = models.ForeignKey(QuizAttempt, on_delete=models.CASCADE, related_name='proctor_events')
    question = models.ForeignKey(QuizQuestion, null=True, blank=True, on_delete=models.SET_NULL)
    event_type = models.CharField(max_length=24, choices=EventType.choices, db_index=True)
    severity = models.CharField(max_length=12, choices=Severity.choices, default=Severity.INFO)
    face_count_client = models.SmallIntegerField(default=-1)
    face_count_server = models.SmallIntegerField(default=-1)
    head_yaw = models.FloatField(null=True, blank=True)
    head_pitch = models.FloatField(null=True, blank=True)
    details = models.CharField(max_length=300, blank=True, default='')
    snapshot = models.BinaryField(null=True, blank=True)
    snapshot_mime = models.CharField(max_length=32, blank=True, default='image/jpeg')
    ai_analysis = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']
        indexes = [
            models.Index(fields=['attempt', 'event_type']),
        ]

    def __str__(self):
        return f'Proctor #{self.pk} {self.event_type} ({self.severity})'
