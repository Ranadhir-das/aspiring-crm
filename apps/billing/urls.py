from django.urls import path
from . import views

app_name = 'billing'

urlpatterns = [
    # Public commercial pricing & 14-day self-serve trial signup
    path('pricing/', views.pricing_page, name='pricing'),
    path('signup/', views.workspace_signup_page, name='signup'),

    # Tenant Workspace Billing & GST Tax Invoices
    path('billing/', views.workspace_billing_dashboard, name='workspace-billing'),
    path('billing/request-upgrade/', views.submit_upgrade_request, name='request-upgrade'),
    path('billing/invoices/<int:pk>/', views.invoice_detail_view, name='invoice-detail'),

    # Platform Super-Admin Console (strict is_superuser only)
    path('platform-admin/', views.platform_admin_dashboard, name='platform-admin'),
    path('platform-admin/orgs/create/', views.platform_admin_create_org, name='platform-create-org'),
    path('platform-admin/orgs/<uuid:org_id>/', views.platform_admin_org_detail, name='platform-org-detail'),
    path('platform-admin/orgs/<uuid:org_id>/activate/', views.platform_admin_activate_plan, name='platform-activate-plan'),
    path('platform-admin/orgs/<uuid:org_id>/extend-trial/', views.platform_admin_extend_trial, name='platform-extend-trial'),
    path('platform-admin/orgs/<uuid:org_id>/status/', views.platform_admin_toggle_status, name='platform-toggle-status'),
    path('platform-admin/upgrade-requests/<int:req_id>/review/', views.platform_admin_review_upgrade_request, name='platform-review-upgrade'),
]
