from django.urls import path
from . import api_views

urlpatterns = [
    path('quizzes/', api_views.MobileQuizListView.as_view(), name='mobile-quiz-list'),
    path('quizzes/<int:quiz_id>/', api_views.MobileQuizDetailView.as_view(), name='mobile-quiz-detail'),
    path('quizzes/<int:quiz_id>/start/', api_views.MobileQuizStartView.as_view(), name='mobile-quiz-start'),
    path('quizzes/<int:quiz_id>/answer/', api_views.MobileQuizAnswerView.as_view(), name='mobile-quiz-answer'),
    path('quizzes/<int:quiz_id>/proctor-event/', api_views.MobileQuizProctorEventView.as_view(), name='mobile-quiz-proctor-event'),
    path('quizzes/<int:quiz_id>/submit/', api_views.MobileQuizSubmitView.as_view(), name='mobile-quiz-submit'),
    path('quizzes/<int:quiz_id>/result/', api_views.MobileQuizResultView.as_view(), name='mobile-quiz-result'),
]
