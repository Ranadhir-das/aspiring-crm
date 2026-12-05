from django.contrib import admin

from .models import Call, IncomingEnquiryCall


@admin.register(Call)
class CallAdmin(admin.ModelAdmin):

    list_display = (
        "lead",
        "phone_number",
        "direction",
        "caller",
        "started_at",
        "duration_seconds",
        "outcome",
        "created_at",
    )

    list_filter = (
        "direction",
        "outcome",
        "caller",
        "started_at",
    )

    search_fields = (
        "lead__name",
        "lead__phone",
        "caller__username",
        "caller__email",
    )

    readonly_fields = (
        "created_at",
    )

    ordering = (
        "-started_at",
    )


@admin.register(IncomingEnquiryCall)
class IncomingEnquiryCallAdmin(admin.ModelAdmin):
    list_display = (
        "phone_number",
        "display_name",
        "call_type",
        "status",
        "caller",
        "started_at",
        "duration_seconds",
        "callback_attempts",
        "outcome",
        "created_lead",
    )
    list_filter = ("call_type", "status", "outcome", "caller", "started_at")
    search_fields = ("phone_number", "phone_identity", "student_name", "caller_contact_name", "notes")
    readonly_fields = ("created_at", "updated_at")
    ordering = ("-started_at",)