from django.urls import path
from .whatsapp import CallWhatsAppView
from .recordings import CallRecordingTranscriptView, CallRecordingView
from .enquiries import (
    IncomingEnquiryCallbackAttemptView,
    IncomingEnquiryCallbackCompleteView,
    IncomingEnquiryDetailView,
    IncomingEnquiryListView,
    IncomingEnquiryOutcomeView,
    IncomingEnquiryRecordingView,
    IncomingEnquiryStatusView,
    IncomingEnquirySyncView,
)

from .views import (
    CallCreateView,
    IncomingCallsSyncView,
    LeadCallHistoryView,
    MyCallHistoryView,
    ResolvePhoneView,
)


urlpatterns = [
    path("<int:call_id>/whatsapp/initiate/", CallWhatsAppView.as_view(), name="call-whatsapp-initiate"),
    path('<int:call_id>/recording/', CallRecordingView.as_view(), name='call-recording'),
    path('<int:call_id>/transcript/', CallRecordingTranscriptView.as_view(), name='call-recording-transcript'),
    path("incoming/sync/", IncomingCallsSyncView.as_view(), name="call-incoming-sync"),
    path("enquiries/sync/", IncomingEnquirySyncView.as_view(), name="enquiry-calls-sync"),
    path("enquiries/", IncomingEnquiryListView.as_view(), name="enquiry-calls-list"),
    path("enquiries/<int:enquiry_id>/", IncomingEnquiryDetailView.as_view(), name="enquiry-call-detail"),
    path("enquiries/<int:enquiry_id>/recording/", IncomingEnquiryRecordingView.as_view(), name="enquiry-call-recording"),
    path("enquiries/<int:enquiry_id>/callback-attempt/", IncomingEnquiryCallbackAttemptView.as_view(), name="enquiry-call-callback-attempt"),
    path("enquiries/<int:enquiry_id>/callback-complete/", IncomingEnquiryCallbackCompleteView.as_view(), name="enquiry-call-callback-complete"),
    path("enquiries/<int:enquiry_id>/outcome/", IncomingEnquiryOutcomeView.as_view(), name="enquiry-call-outcome"),
    path("enquiries/<int:enquiry_id>/status/", IncomingEnquiryStatusView.as_view(), name="enquiry-call-status"),
    path("resolve/", ResolvePhoneView.as_view(), name="call-resolve"),
    path("mine/", MyCallHistoryView.as_view(), name="my-call-history"),
    path("", CallCreateView.as_view(), name="call-create"),

    path(
        "lead/<int:lead_id>/",
        LeadCallHistoryView.as_view(),
        name="lead-call-history",
    ),
]
