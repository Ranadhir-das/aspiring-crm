import base64
import io

from datetime import timedelta
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.accounts.models import CallerSession, User
from apps.notifications.models import Notification
from .importers import build_csv_template, build_xlsx_template, parse_quiz_questions_file
from .models import (
    Quiz,
    QuizAnswer,
    QuizAssignment,
    QuizAttempt,
    QuizProctorEvent,
    QuizQuestion,
)


def _make_tiny_jpeg_b64(brightness=128) -> str:
    from PIL import Image
    img = Image.new('RGB', (120, 90), (brightness, brightness, brightness))
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=75)
    return base64.b64encode(buf.getvalue()).decode('ascii')


class EmployeeQuizEndToEndTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='quiz_admin',
            password='Password123!',
            role=User.Role.ADMIN,
            first_name='Admin',
            last_name='Boss',
        )
        self.emp1 = User.objects.create_user(
            username='emp_fast',
            password='Password123!',
            role=User.Role.CALLER,
            first_name='Aarav',
            last_name='Sharma',
        )
        self.emp2 = User.objects.create_user(
            username='emp_slow',
            password='Password123!',
            role=User.Role.IT,
            first_name='Priya',
            last_name='Sen',
        )
        self.emp3 = User.objects.create_user(
            username='emp_unassigned',
            password='Password123!',
            role=User.Role.EMPLOYEE,
            first_name='Other',
            last_name='User',
        )
        self.client = Client()

    def _mobile_api(self, user):
        token, _ = Token.objects.get_or_create(user=user)
        CallerSession.objects.create(
            caller=user,
            verified_at=timezone.now(),
            expires_at=timezone.now() + timedelta(hours=8),
        )
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')
        return api

    # 1. Excel & CSV Templates + Importer
    def test_xlsx_and_csv_templates_parse_cleanly(self):
        xlsx_bytes = build_xlsx_template()
        xlsx_file = SimpleUploadedFile('sample.xlsx', xlsx_bytes)
        rows, errors = parse_quiz_questions_file(xlsx_file)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]['question_type'], 'MCQ')
        self.assertEqual(rows[0]['correct_option'], 'A')
        self.assertEqual(rows[1]['question_type'], 'TRUE_FALSE')
        self.assertEqual(rows[1]['option_a'], 'True')

        csv_bytes = build_csv_template()
        csv_file = SimpleUploadedFile('sample.csv', csv_bytes)
        c_rows, c_errors = parse_quiz_questions_file(csv_file)
        self.assertEqual(c_errors, [])
        self.assertEqual(len(c_rows), 3)

    # 2. Admin Web Flow: Create with Excel Import + Camera Proctoring ON + Assign + Publish
    def test_admin_create_import_assign_publish_and_notify(self):
        self.client.force_login(self.admin)
        xlsx_file = SimpleUploadedFile(
            'sop_quiz.xlsx',
            build_xlsx_template(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(
                reverse('quizzes:create'),
                {
                    'title': 'SOP & Sales Readiness Quiz',
                    'description': 'Monthly verification',
                    'pass_percentage': '60',
                    'camera_proctoring_enabled': 'on',
                    'max_warnings': '3',
                    'auto_submit_on_max_warnings': 'on',
                    'show_leaderboard_to_employees': 'on',
                    'submit_action': 'publish',
                    'employee_ids': [str(self.emp1.pk), str(self.emp2.pk)],
                    'questions_file': xlsx_file,
                },
            )
        self.assertEqual(resp.status_code, 302)
        quiz = Quiz.objects.get(title='SOP & Sales Readiness Quiz')
        self.assertEqual(quiz.status, Quiz.Status.PUBLISHED)
        self.assertTrue(quiz.camera_proctoring_enabled)
        self.assertEqual(quiz.max_warnings, 3)
        self.assertEqual(quiz.questions.count(), 3)
        self.assertEqual(quiz.assignments.count(), 2)
        self.assertTrue(Notification.objects.filter(recipient=self.emp1, type=Notification.Type.QUIZ_ASSIGNED).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.emp2, type=Notification.Type.QUIZ_ASSIGNED).exists())
        self.assertFalse(Notification.objects.filter(recipient=self.emp3, type=Notification.Type.QUIZ_ASSIGNED).exists())

        # Admin web pages load cleanly
        self.assertEqual(self.client.get(reverse('quizzes:hub')).status_code, 200)
        self.assertEqual(self.client.get(reverse('quizzes:manage', args=[quiz.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('quizzes:analytics', args=[quiz.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('quizzes:export-xlsx', args=[quiz.pk])).status_code, 200)

        # Employee web hub loads cleanly (no admin access)
        self.client.force_login(self.emp1)
        self.assertEqual(self.client.get(reverse('quizzes:hub')).status_code, 200)
        self.assertEqual(self.client.get(reverse('quizzes:create')).status_code, 403)
        self.assertEqual(self.client.get(reverse('quizzes:analytics', args=[quiz.pk])).status_code, 403)

    # 3. Full Mobile APK Flow: Start, Back/Next Answer Timing, AI Proctoring Snapshots,
    #    Auto-Submit Trigger, Leaderboard Tie-Breaker & Reveal Answers Toggle
    def test_mobile_quiz_flow_proctoring_timing_and_leaderboard(self):
        quiz = Quiz.objects.create(
            title='Product & Policy Quiz',
            status=Quiz.Status.PUBLISHED,
            camera_proctoring_enabled=True,
            max_warnings=2,
            auto_submit_on_max_warnings=True,
            reveal_answers_after_submit=False,
            show_leaderboard_to_employees=True,
            pass_percentage=50,
            created_by=self.admin,
        )
        q1 = QuizQuestion.objects.create(
            quiz=quiz, order=1, question_type='MCQ',
            question_text='Capital of India?',
            option_a='New Delhi', option_b='Mumbai', option_c='Kolkata', option_d='Chennai',
            correct_option='A', points=1, explanation='New Delhi is the capital.',
        )
        q2 = QuizQuestion.objects.create(
            quiz=quiz, order=2, question_type='TRUE_FALSE',
            question_text='Vaani records shift durations automatically.',
            option_a='True', option_b='False',
            correct_option='A', points=1,
        )
        QuizAssignment.objects.create(quiz=quiz, employee=self.emp1, assigned_by=self.admin)
        QuizAssignment.objects.create(quiz=quiz, employee=self.emp2, assigned_by=self.admin)

        # Unassigned employee cannot see or start quiz
        api3 = self._mobile_api(self.emp3)
        self.assertEqual(api3.get('/api/v1/mobile/quizzes/').data['quizzes'], [])
        self.assertEqual(api3.post(f'/api/v1/mobile/quizzes/{quiz.pk}/start/').status_code, 404)

        # emp1 starts quiz -> gets questions WITHOUT correct_option
        api1 = self._mobile_api(self.emp1)
        list_resp = api1.get('/api/v1/mobile/quizzes/')
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list_resp.data['pending_count'], 1)

        start1 = api1.post(f'/api/v1/mobile/quizzes/{quiz.pk}/start/')
        self.assertEqual(start1.status_code, 200)
        self.assertTrue(start1.data['camera_proctoring_enabled'])
        self.assertNotIn('correct_option', start1.data['questions'][0])

        # emp1 logs baseline snapshot + face movement snapshot (movement must NOT trigger warning/auto-submit)
        snap_b64 = _make_tiny_jpeg_b64(140)
        base_ev = api1.post(
            f'/api/v1/mobile/quizzes/{quiz.pk}/proctor-event/',
            {'event_type': 'BASELINE', 'face_count': 1, 'snapshot_base64': snap_b64},
            format='json',
        )
        self.assertEqual(base_ev.status_code, 200)
        self.assertEqual(base_ev.data['warning_count'], 0)
        self.assertEqual(base_ev.data['integrity_score'], 100)

        move_ev = api1.post(
            f'/api/v1/mobile/quizzes/{quiz.pk}/proctor-event/',
            {
                'event_type': 'FACE_MOVEMENT',
                'face_count': 1,
                'head_yaw': 17.5,
                'head_pitch': -8.0,
                'details': 'Head turned / gaze shift captured',
                'snapshot_base64': snap_b64,
            },
            format='json',
        )
        self.assertEqual(move_ev.status_code, 200)
        self.assertEqual(move_ev.data['warning_count'], 0)
        self.assertFalse(move_ev.data['should_auto_submit'])
        self.assertEqual(move_ev.data['integrity_score'], 98)

        api1.post(
            f'/api/v1/mobile/quizzes/{quiz.pk}/answer/',
            {'question_id': q1.pk, 'selected_option': 'B', 'duration_seconds': 10},
            format='json',
        )
        api1.post(
            f'/api/v1/mobile/quizzes/{quiz.pk}/answer/',
            {'question_id': q2.pk, 'selected_option': 'A', 'duration_seconds': 8},
            format='json',
        )
        # User went Back to Q1 and changed answer to A (+4s -> total 14s)
        api1.post(
            f'/api/v1/mobile/quizzes/{quiz.pk}/answer/',
            {'question_id': q1.pk, 'selected_option': 'A', 'duration_seconds': 14},
            format='json',
        )
        sub1 = api1.post(
            f'/api/v1/mobile/quizzes/{quiz.pk}/submit/',
            {'total_duration_seconds': 22},
            format='json',
        )
        self.assertEqual(sub1.status_code, 200)
        self.assertEqual(sub1.data['attempt']['score_percentage'], 100.0)
        self.assertEqual(sub1.data['attempt']['correct_count'], 2)
        self.assertEqual(sub1.data['attempt']['total_duration_seconds'], 22)
        self.assertEqual(sub1.data['attempt']['integrity_score'], 98)
        # reveal_answers_after_submit is False -> correct_option NOT exposed!
        self.assertNotIn('correct_option', sub1.data['questions'][0])

        # emp2 also gets 100%, but takes 45s AND triggers 2 proctor warnings (auto-submit!)
        api2 = self._mobile_api(self.emp2)
        api2.post(f'/api/v1/mobile/quizzes/{quiz.pk}/start/')
        ev1 = api2.post(
            f'/api/v1/mobile/quizzes/{quiz.pk}/proctor-event/',
            {'event_type': 'NO_FACE', 'face_count': 0, 'question_id': q1.pk, 'snapshot_base64': _make_tiny_jpeg_b64(10)},
            format='json',
        )
        self.assertEqual(ev1.data['warning_count'], 1)
        self.assertFalse(ev1.data['should_auto_submit'])

        ev2 = api2.post(
            f'/api/v1/mobile/quizzes/{quiz.pk}/proctor-event/',
            {'event_type': 'MULTIPLE_FACES', 'face_count': 2, 'question_id': q2.pk, 'snapshot_base64': snap_b64},
            format='json',
        )
        self.assertEqual(ev2.data['warning_count'], 2)
        self.assertTrue(ev2.data['should_auto_submit'])
        self.assertLess(ev2.data['integrity_score'], 70)

        sub2 = api2.post(
            f'/api/v1/mobile/quizzes/{quiz.pk}/submit/',
            {
                'submission_reason': QuizAttempt.SubmissionReason.MAX_WARNINGS_AUTO_SUBMIT,
                'total_duration_seconds': 45,
                'answers': [
                    {'question_id': q1.pk, 'selected_option': 'A', 'duration_seconds': 25},
                    {'question_id': q2.pk, 'selected_option': 'A', 'duration_seconds': 20},
                ],
            },
            format='json',
        )
        self.assertEqual(sub2.status_code, 200)
        # Both got 100%, but emp1 was faster (22s < 45s) -> emp1 is Rank #1, emp2 is Rank #2!
        self.assertEqual(sub2.data['attempt']['rank'], 2)
        self.assertEqual(sub2.data['leaderboard'][0]['employee_id'], self.emp1.pk)
        self.assertEqual(sub2.data['leaderboard'][1]['employee_id'], self.emp2.pk)

        # Toggle reveal_answers_after_submit ON -> correct_option now returned in result endpoint!
        quiz.reveal_answers_after_submit = True
        quiz.save(update_fields=['reveal_answers_after_submit'])
        res1 = api1.get(f'/api/v1/mobile/quizzes/{quiz.pk}/result/')
        self.assertEqual(res1.data['questions'][0]['correct_option'], 'A')
        self.assertEqual(res1.data['questions'][0]['explanation'], 'New Delhi is the capital.')

        # Admin inspects emp2's attempt audit & snapshot image
        self.client.force_login(self.admin)
        att2 = QuizAttempt.objects.get(quiz=quiz, employee=self.emp2)
        audit_resp = self.client.get(reverse('quizzes:attempt-detail', args=[quiz.pk, att2.pk]))
        self.assertEqual(audit_resp.status_code, 200)
        self.assertIn('Multiple Faces Detected', audit_resp.content.decode('utf-8'))

        snap_ev = QuizProctorEvent.objects.filter(attempt=att2, snapshot__isnull=False).first()
        self.assertIsNotNone(snap_ev)
        img_resp = self.client.get(reverse('quizzes:proctor-snapshot', args=[snap_ev.pk]))
        self.assertEqual(img_resp.status_code, 200)
        self.assertEqual(img_resp['Content-Type'], 'image/jpeg')
