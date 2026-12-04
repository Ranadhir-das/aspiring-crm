from django.urls import path
from . import api_views, views

app_name = 'messaging'

urlpatterns = [
    # Main CRM Messaging & Campaigns Studio
    path('messaging/', views.messaging_hub, name='hub'),
    path('messaging/send/', views.direct_send_submit, name='direct-send'),
    path('messaging/campaigns/create/', views.campaign_create_submit, name='campaign-create'),
    path('messaging/campaigns/<int:pk>/export/', api_views.campaign_export_excel, name='campaign-export'),
    path('messaging/automations/create/', views.automation_create_submit, name='automation-create'),
    path('messaging/automations/<int:pk>/delete/', views.automation_delete_submit, name='automation-delete'),
    path('messaging/templates/save/', views.template_save_submit, name='template-save'),
    path('messaging/templates/<int:pk>/delete/', views.template_delete_submit, name='template-delete'),
    path('messaging/media/upload/', views.media_upload_submit, name='media-upload'),
    path('messaging/media/<int:pk>/delete/', views.media_delete_submit, name='media-delete'),
    path('messaging/settings/save/', views.provider_settings_save, name='settings-save'),

    # Authenticated JSON APIs — Live Chat Inbox, Lead Search & Opt-Out Compliance
    path('api/v1/messaging/leads/search/', api_views.leads_search_api, name='api-leads-search'),
    path('api/v1/messaging/inbox/conversations/', api_views.inbox_conversations_api, name='api-inbox-conversations'),
    path('api/v1/messaging/inbox/thread/', api_views.inbox_thread_api, name='api-inbox-thread'),
    path('api/v1/messaging/inbox/reply/', api_views.inbox_reply_api, name='api-inbox-reply'),
    path('api/v1/messaging/inbox/simulate/', api_views.inbox_simulate_api, name='api-inbox-simulate'),
    path('api/v1/messaging/contacts/opt-toggle/', api_views.contact_opt_toggle_api, name='api-contact-opt-toggle'),

    # Authenticated JSON APIs — Broadcasts, Analytics, Retargeting, Meta Sync & Diagnostics
    path('api/v1/messaging/audience-preview/', api_views.audience_preview_api, name='api-audience-preview'),
    path('api/v1/messaging/render-preview/', api_views.live_render_preview_api, name='api-render-preview'),
    path('api/v1/messaging/messages/<int:pk>/', api_views.message_detail_api, name='api-message-detail'),
    path('api/v1/messaging/messages/<int:pk>/retry/', api_views.retry_message_api, name='api-message-retry'),
    path('api/v1/messaging/queue/process/', api_views.process_queue_api, name='api-process-queue'),
    path('api/v1/messaging/test/', api_views.test_channel_api, name='api-test-channel'),
    path('api/v1/messaging/whatsapp/verify/', api_views.whatsapp_verify_api, name='api-whatsapp-verify'),
    path('api/v1/messaging/templates/sync-meta/', api_views.templates_sync_meta_api, name='api-templates-sync-meta'),
    path('api/v1/messaging/templates/<int:pk>/submit-meta/', api_views.template_submit_meta_api, name='api-template-submit-meta'),
    path('api/v1/messaging/campaigns/send-test/', api_views.campaign_send_test_api, name='api-campaign-send-test'),
    path('api/v1/messaging/campaigns/<int:pk>/action/', api_views.campaign_action_api, name='api-campaign-action'),
    path('api/v1/messaging/campaigns/<int:pk>/analytics/', api_views.campaign_analytics_api, name='api-campaign-analytics'),
    path('api/v1/messaging/campaigns/<int:pk>/retarget/', api_views.campaign_retarget_api, name='api-campaign-retarget'),
    path('api/v1/messaging/automations/<int:pk>/toggle/', api_views.automation_toggle_api, name='api-automation-toggle'),
    path('api/v1/messaging/automations/<int:pk>/test/', api_views.automation_test_api, name='api-automation-test'),
    path('api/v1/messaging/leads/<int:lead_id>/send/', api_views.lead_quick_send_api, name='api-lead-quick-send'),

    # Official Meta Cloud API Webhook & Email Tracking / Unsubscribe Endpoints
    path('api/v1/messaging/webhooks/whatsapp/', api_views.meta_whatsapp_webhook, name='webhook-whatsapp'),
    path('m/o/<uuid:token>.gif', api_views.email_open_pixel, name='track-open'),
    path('m/c/<uuid:token>/', api_views.email_click_redirect, name='track-click'),
    path('m/unsubscribe/<uuid:token>/', api_views.public_unsubscribe, name='unsubscribe'),
]
