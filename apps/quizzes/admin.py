from django.contrib import admin
from .models import Quiz, QuizAnswer, QuizAssignment, QuizAttempt, QuizProctorEvent, QuizQuestion


@admin.register(Quiz)
class QuizAdmin(admin.ModelAdmin):
    list_display = ('title', 'status', 'camera_proctoring_enabled', 'pass_percentage', 'created_by', 'created_at')
    list_filter = ('status', 'camera_proctoring_enabled')
    search_fields = ('title', 'description')


@admin.register(QuizQuestion)
class QuizQuestionAdmin(admin.ModelAdmin):
    list_display = ('quiz', 'order', 'question_type', 'correct_option', 'points')
    list_filter = ('question_type',)


@admin.register(QuizAssignment)
class QuizAssignmentAdmin(admin.ModelAdmin):
    list_display = ('quiz', 'employee', 'status', 'assigned_at')
    list_filter = ('status',)


@admin.register(QuizAttempt)
class QuizAttemptAdmin(admin.ModelAdmin):
    list_display = ('quiz', 'employee', 'score_percentage', 'total_duration_seconds', 'integrity_score', 'proctor_status', 'submitted_at')
    list_filter = ('proctor_status', 'passed')


@admin.register(QuizAnswer)
class QuizAnswerAdmin(admin.ModelAdmin):
    list_display = ('attempt', 'question', 'selected_option', 'is_correct', 'duration_seconds')


@admin.register(QuizProctorEvent)
class QuizProctorEventAdmin(admin.ModelAdmin):
    list_display = ('attempt', 'event_type', 'severity', 'face_count_client', 'face_count_server', 'created_at')
    list_filter = ('event_type', 'severity')
