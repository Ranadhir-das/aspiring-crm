from django.contrib import admin
from .models import BillingAuditLog, Plan, PlanUpgradeRequest, Subscription, SubscriptionInvoice, UsageCounter


@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'monthly_price_inr', 'annual_price_inr', 'max_active_users', 'monthly_ai_minutes', 'is_public', 'sort_order')
    list_filter = ('is_public', 'is_active')


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ('organization', 'plan', 'status', 'billing_cycle', 'payment_mode', 'current_period_end', 'updated_at')
    list_filter = ('status', 'billing_cycle', 'payment_mode', 'plan')
    search_fields = ('organization__name', 'organization__slug')


@admin.register(SubscriptionInvoice)
class SubscriptionInvoiceAdmin(admin.ModelAdmin):
    list_display = ('invoice_number', 'organization', 'plan_name_snapshot', 'total_inr', 'status', 'payment_reference', 'paid_at')
    list_filter = ('status', 'payment_mode')
    search_fields = ('invoice_number', 'organization__name', 'payment_reference')


@admin.register(PlanUpgradeRequest)
class PlanUpgradeRequestAdmin(admin.ModelAdmin):
    list_display = ('organization', 'requested_plan', 'billing_cycle', 'status', 'payment_reference', 'created_at')
    list_filter = ('status', 'billing_cycle')


@admin.register(UsageCounter)
class UsageCounterAdmin(admin.ModelAdmin):
    list_display = ('organization', 'month', 'ai_minutes_used', 'whatsapp_messages_sent', 'storage_bytes_used')


@admin.register(BillingAuditLog)
class BillingAuditLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'organization', 'action', 'actor', 'summary')
    list_filter = ('action',)
