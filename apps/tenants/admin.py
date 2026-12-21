from django.contrib import admin
from .models import Organization, TenantMembership, TenantSettings


@admin.register(Organization)
class OrganizationAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug', 'industry_preset', 'status', 'is_demo', 'is_active', 'trial_ends_at', 'created_at')
    list_filter = ('status', 'industry_preset', 'is_demo', 'is_active')
    search_fields = ('name', 'slug', 'owner_email', 'gstin')
    readonly_fields = ('id', 'created_at', 'updated_at')


@admin.register(TenantSettings)
class TenantSettingsAdmin(admin.ModelAdmin):
    list_display = ('organization', 'company_display_name', 'geofence_enabled', 'updated_at')
    readonly_fields = ('encrypted_secrets', 'updated_at')


@admin.register(TenantMembership)
class TenantMembershipAdmin(admin.ModelAdmin):
    list_display = ('organization', 'user', 'role', 'is_default', 'is_active', 'joined_at')
    list_filter = ('role', 'is_active')
    search_fields = ('organization__slug', 'user__username', 'user__email')
