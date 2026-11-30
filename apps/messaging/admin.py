from django.contrib import admin
from .models import (
    AutomationRule,
    Campaign,
    ChannelConfig,
    ContactPreference,
    MediaAsset,
    MessageLog,
    MessageTemplate,
)


@admin.register(ChannelConfig)
class ChannelConfigAdmin(admin.ModelAdmin):
    list_display = ('channel', 'provider', 'is_enabled', 'rate_limit_per_minute', 'daily_limit', 'last_test_ok', 'updated_at')


@admin.register(MediaAsset)
class MediaAssetAdmin(admin.ModelAdmin):
    list_display = ('title', 'asset_type', 'file_size', 'is_active', 'created_at')
    list_filter = ('asset_type', 'is_active')
    search_fields = ('title', 'external_url')


@admin.register(MessageTemplate)
class MessageTemplateAdmin(admin.ModelAdmin):
    list_display = ('name', 'channel', 'category', 'wa_meta_template_name', 'is_active', 'updated_at')
    list_filter = ('channel', 'category', 'is_active')
    search_fields = ('name', 'slug', 'subject', 'body_text')


@admin.register(Campaign)
class CampaignAdmin(admin.ModelAdmin):
    list_display = ('name', 'channel', 'status', 'total_recipients', 'sent_count', 'delivered_count', 'failed_count', 'created_at')
    list_filter = ('channel', 'status')
    search_fields = ('name', 'subject')


@admin.register(AutomationRule)
class AutomationRuleAdmin(admin.ModelAdmin):
    list_display = ('name', 'trigger', 'channel', 'delay_minutes', 'cooldown_hours', 'is_active', 'triggered_count', 'sent_count')
    list_filter = ('trigger', 'channel', 'is_active')


@admin.register(ContactPreference)
class ContactPreferenceAdmin(admin.ModelAdmin):
    list_display = ('lead', 'phone_normalized', 'email_normalized', 'whatsapp_opted_out', 'email_opted_out', 'updated_at')
    list_filter = ('whatsapp_opted_out', 'email_opted_out')


@admin.register(MessageLog)
class MessageLogAdmin(admin.ModelAdmin):
    list_display = ('pk', 'channel', 'direction', 'mode', 'recipient_name', 'status', 'provider_name', 'created_at')
    list_filter = ('channel', 'direction', 'mode', 'status')
    search_fields = ('recipient_name', 'recipient_phone', 'recipient_email', 'subject', 'provider_message_id')
