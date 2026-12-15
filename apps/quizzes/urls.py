from django.urls import path
from . import web_views

app_name = 'quizzes'

urlpatterns = [
    path('quizzes/', web_views.quiz_hub, name='hub'),
    path('quizzes/new/', web_views.quiz_create, name='create'),
    path('quizzes/template.xlsx', web_views.quiz_template_xlsx, name='template-xlsx'),
    path('quizzes/template.csv', web_views.quiz_template_csv, name='template-csv'),
    path('quizzes/proctor-snapshot/<int:event_id>/', web_views.proctor_snapshot_image, name='proctor-snapshot'),
    path('quizzes/<int:pk>/manage/', web_views.quiz_manage, name='manage'),
    path('quizzes/<int:pk>/import/', web_views.quiz_import_questions, name='import-questions'),
    path('quizzes/<int:pk>/questions/add/', web_views.quiz_question_add, name='question-add'),
    path('quizzes/<int:pk>/questions/<int:qid>/edit/', web_views.quiz_question_edit, name='question-edit'),
    path('quizzes/<int:pk>/questions/<int:qid>/delete/', web_views.quiz_question_delete, name='question-delete'),
    path('quizzes/<int:pk>/assign/', web_views.quiz_assign, name='assign'),
    path('quizzes/<int:pk>/status/', web_views.quiz_toggle_status, name='toggle-status'),
    path('quizzes/<int:pk>/delete/', web_views.quiz_delete, name='delete'),
    path('quizzes/<int:pk>/analytics/', web_views.quiz_analytics, name='analytics'),
    path('quizzes/<int:pk>/export.xlsx', web_views.quiz_export_xlsx, name='export-xlsx'),
    path('quizzes/<int:pk>/attempts/<int:attempt_id>/', web_views.quiz_attempt_detail, name='attempt-detail'),
]
