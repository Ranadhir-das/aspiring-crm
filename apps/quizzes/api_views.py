"""Mobile REST API views for Vaani APK Employee Quizzes & AI Camera Proctoring."""
from __future__ import annotations

from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.api.authentication import VerifiedSessionAuthentication
from .models import Quiz, QuizAnswer, QuizAssignment, QuizAttempt, QuizQuestion
from .services import (
    build_quiz_leaderboard,
    format_duration_compact,
    record_proctor_event,
    save_quiz_answer,
    start_or_resume_attempt,
    submit_quiz_attempt,
)


def _serialize_quiz_summary(assignment: QuizAssignment, leaderboard_rank_map=None) -> dict:
    quiz = assignment.quiz
    attempt = getattr(assignment, 'attempt', None)
    q_count = getattr(quiz, 'question_count', None)
    if q_count is None:
        q_count = quiz.questions.count()

    data = {
        'id': quiz.pk,
        'assignment_id': assignment.pk,
        'title': quiz.title,
        'description': quiz.description,
        'instructions': quiz.instructions,
        'question_count': q_count,
        'camera_proctoring_enabled': quiz.camera_proctoring_enabled,
        'max_warnings': quiz.max_warnings,
        'auto_submit_on_max_warnings': quiz.auto_submit_on_max_warnings,
        'reveal_answers_after_submit': quiz.reveal_answers_after_submit,
        'show_leaderboard_to_employees': quiz.show_leaderboard_to_employees,
        'pass_percentage': quiz.pass_percentage,
        'due_at': quiz.due_at.isoformat() if quiz.due_at else None,
        'is_overdue': quiz.is_overdue,
        'assignment_status': assignment.status,
        'assignment_status_display': assignment.get_status_display(),
        'assigned_at': assignment.assigned_at.isoformat() if assignment.assigned_at else None,
        'attempt': None,
    }

    if attempt is not None:
        rank = None
        total_participants = None
        if attempt.is_submitted and leaderboard_rank_map is not None:
            info = leaderboard_rank_map.get(quiz.pk, {})
            rank = info.get('ranks', {}).get(attempt.pk)
            total_participants = info.get('total')
        data['attempt'] = {
            'id': attempt.pk,
            'is_submitted': attempt.is_submitted,
            'started_at': attempt.started_at.isoformat() if attempt.started_at else None,
            'submitted_at': attempt.submitted_at.isoformat() if attempt.submitted_at else None,
            'total_duration_seconds': attempt.total_duration_seconds,
            'total_duration_display': format_duration_compact(attempt.total_duration_seconds),
            'total_questions': attempt.total_questions,
            'answered_count': attempt.answered_count,
            'correct_count': attempt.correct_count,
            'wrong_count': attempt.wrong_count,
            'skipped_count': attempt.skipped_count,
            'score_points': attempt.score_points,
            'max_points': attempt.max_points,
            'score_percentage': float(attempt.score_percentage),
            'passed': attempt.passed,
            'submission_reason': attempt.submission_reason,
            'warning_count': attempt.warning_count,
            'integrity_score': attempt.integrity_score,
            'proctor_status': attempt.proctor_status,
            'proctor_status_display': attempt.get_proctor_status_display(),
            'rank': rank,
            'total_participants': total_participants,
        }
    return data


def _serialize_attempt_questions(attempt: QuizAttempt):
    """Returns ordered questions WITHOUT revealing correct_option, plus saved answers & durations."""
    q_map = {q.pk: q for q in attempt.quiz.questions.all()}
    ordered_ids = [qid for qid in (attempt.question_order or []) if qid in q_map]
    if not ordered_ids:
        ordered_ids = list(q_map.keys())

    ans_map = {a.question_id: a for a in attempt.answers.all()}
    opt_orders = attempt.option_orders or {}

    items = []
    for idx, qid in enumerate(ordered_ids, start=1):
        q = q_map[qid]
        raw_opts = {o['key']: o for o in q.options_list()}
        order_keys = opt_orders.get(str(q.pk)) or list(raw_opts.keys())
        options = [raw_opts[k] for k in order_keys if k in raw_opts]
        # Append any missing keys defensively
        for k, o in raw_opts.items():
            if k not in order_keys:
                options.append(o)

        saved = ans_map.get(q.pk)
        items.append({
            'number': idx,
            'id': q.pk,
            'question_type': q.question_type,
            'question_text': q.question_text,
            'points': q.points,
            'options': options,
            'selected_option': saved.selected_option if saved else '',
            'duration_seconds': saved.duration_seconds if saved else 0,
        })
    return items


class MobileQuizBaseView(APIView):
    authentication_classes = [VerifiedSessionAuthentication]
    permission_classes = [IsAuthenticated]


class MobileQuizListView(MobileQuizBaseView):

    def get(self, request):
        assignments = list(
            QuizAssignment.objects.filter(
                employee=request.user,
                quiz__status=Quiz.Status.PUBLISHED,
            )
            .select_related('quiz')
            .prefetch_related('quiz__questions')
            .order_by('-assigned_at', '-id')
        )
        # Attach attempts in one query
        attempt_map = {
            a.assignment_id: a
            for a in QuizAttempt.objects.filter(assignment__in=assignments)
        }
        completed_quiz_ids = set()
        for asgn in assignments:
            att = attempt_map.get(asgn.pk)
            asgn.attempt = att
            if att and att.is_submitted:
                completed_quiz_ids.add(asgn.quiz_id)

        rank_map = {}
        for qid in completed_quiz_ids:
            sub_ids = list(
                QuizAttempt.objects.filter(quiz_id=qid, submitted_at__isnull=False)
                .order_by('-score_percentage', '-correct_count', 'total_duration_seconds', '-integrity_score', 'submitted_at')
                .values_list('pk', flat=True)
            )
            rank_map[qid] = {
                'total': len(sub_ids),
                'ranks': {aid: idx for idx, aid in enumerate(sub_ids, start=1)},
            }

        serialized = [_serialize_quiz_summary(a, rank_map) for a in assignments]
        pending_count = sum(
            1 for a in assignments if a.status in {QuizAssignment.Status.ASSIGNED, QuizAssignment.Status.IN_PROGRESS}
        )
        return Response({
            'quizzes': serialized,
            'pending_count': pending_count,
            'completed_count': len(serialized) - pending_count,
        })


class MobileQuizDetailView(MobileQuizBaseView):

    def get(self, request, quiz_id):
        assignment = get_object_or_404(
            QuizAssignment.objects.select_related('quiz'),
            quiz_id=quiz_id,
            employee=request.user,
            quiz__status=Quiz.Status.PUBLISHED,
        )
        assignment.attempt = QuizAttempt.objects.filter(assignment=assignment).first()
        return Response({'quiz': _serialize_quiz_summary(assignment)})


class MobileQuizStartView(MobileQuizBaseView):

    def post(self, request, quiz_id):
        assignment = get_object_or_404(
            QuizAssignment.objects.select_related('quiz'),
            quiz_id=quiz_id,
            employee=request.user,
            quiz__status=Quiz.Status.PUBLISHED,
        )
        try:
            attempt = start_or_resume_attempt(assignment)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if attempt.is_submitted:
            return Response(
                {'detail': 'You have already completed this quiz.', 'already_submitted': True},
                status=status.HTTP_409_CONFLICT,
            )

        questions = _serialize_attempt_questions(attempt)
        total_recorded_seconds = sum(q['duration_seconds'] for q in questions)
        return Response({
            'attempt_id': attempt.pk,
            'quiz_id': attempt.quiz_id,
            'title': attempt.quiz.title,
            'instructions': attempt.quiz.instructions,
            'camera_proctoring_enabled': attempt.proctoring_enabled,
            'max_warnings': attempt.quiz.max_warnings,
            'auto_submit_on_max_warnings': attempt.quiz.auto_submit_on_max_warnings,
            'warning_count': attempt.warning_count,
            'integrity_score': attempt.integrity_score,
            'started_at': attempt.started_at.isoformat(),
            'total_recorded_seconds': total_recorded_seconds,
            'questions': questions,
        })


class MobileQuizAnswerView(MobileQuizBaseView):

    def post(self, request, quiz_id):
        assignment = get_object_or_404(
            QuizAssignment.objects.select_related('quiz'),
            quiz_id=quiz_id,
            employee=request.user,
        )
        attempt = get_object_or_404(QuizAttempt, assignment=assignment)
        question_id = request.data.get('question_id')
        if not question_id:
            return Response({'detail': 'question_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            ans = save_quiz_answer(
                attempt,
                question_id=int(question_id),
                selected_option=str(request.data.get('selected_option') or ''),
                duration_seconds_delta=int(request.data.get('duration_seconds_delta') or 0),
                duration_seconds_total=(
                    int(request.data['duration_seconds'])
                    if request.data.get('duration_seconds') is not None
                    else None
                ),
            )
        except (ValueError, TypeError) as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            'ok': True,
            'question_id': ans.question_id,
            'selected_option': ans.selected_option,
            'duration_seconds': ans.duration_seconds,
        })


class MobileQuizProctorEventView(MobileQuizBaseView):

    def post(self, request, quiz_id):
        assignment = get_object_or_404(
            QuizAssignment.objects.select_related('quiz'),
            quiz_id=quiz_id,
            employee=request.user,
        )
        attempt = get_object_or_404(QuizAttempt, assignment=assignment)
        if not attempt.proctoring_enabled:
            return Response({'recorded': False, 'should_auto_submit': False})

        def _float_or_none(val):
            try:
                return float(val) if val is not None and val != '' else None
            except (ValueError, TypeError):
                return None

        qid = request.data.get('question_id')
        result = record_proctor_event(
            attempt,
            event_type=str(request.data.get('event_type') or 'CHECKPOINT'),
            question_id=int(qid) if qid and str(qid).isdigit() else None,
            face_count_client=int(request.data.get('face_count') or -1),
            head_yaw=_float_or_none(request.data.get('head_yaw')),
            head_pitch=_float_or_none(request.data.get('head_pitch')),
            details=str(request.data.get('details') or ''),
            snapshot_base64=request.data.get('snapshot_base64'),
        )
        return Response(result)


class MobileQuizSubmitView(MobileQuizBaseView):

    def post(self, request, quiz_id):
        assignment = get_object_or_404(
            QuizAssignment.objects.select_related('quiz'),
            quiz_id=quiz_id,
            employee=request.user,
        )
        attempt = get_object_or_404(QuizAttempt, assignment=assignment)

        answers_batch = request.data.get('answers')
        if not isinstance(answers_batch, list):
            answers_batch = None
        total_dur = request.data.get('total_duration_seconds')
        reason = str(request.data.get('submission_reason') or QuizAttempt.SubmissionReason.USER_SUBMIT)

        attempt = submit_quiz_attempt(
            attempt,
            answers_batch=answers_batch,
            total_duration_seconds=int(total_dur) if total_dur is not None and str(total_dur).isdigit() else None,
            submission_reason=reason,
        )
        return Response(_build_result_payload(attempt, request.user))


class MobileQuizResultView(MobileQuizBaseView):

    def get(self, request, quiz_id):
        assignment = get_object_or_404(
            QuizAssignment.objects.select_related('quiz'),
            quiz_id=quiz_id,
            employee=request.user,
        )
        attempt = get_object_or_404(QuizAttempt, assignment=assignment)
        if not attempt.is_submitted:
            return Response({'detail': 'Quiz has not been submitted yet.'}, status=status.HTTP_400_BAD_REQUEST)
        return Response(_build_result_payload(attempt, request.user))


def _build_result_payload(attempt: QuizAttempt, current_user) -> dict:
    quiz = attempt.quiz
    leaderboard = build_quiz_leaderboard(quiz)
    my_rank = next((r['rank'] for r in leaderboard if r['attempt_id'] == attempt.pk), None)

    # Answer breakdown (ALWAYS shows employee's choice + time taken; reveals correct_option &
    # explanation ONLY when Admin toggled reveal_answers_after_submit=True!)
    q_map = {q.pk: q for q in quiz.questions.order_by('order', 'id')}
    ordered_ids = [qid for qid in (attempt.question_order or []) if qid in q_map] or list(q_map.keys())
    ans_map = {a.question_id: a for a in attempt.answers.all()}

    reveal = bool(quiz.reveal_answers_after_submit)
    question_breakdown = []
    for idx, qid in enumerate(ordered_ids, start=1):
        q = q_map[qid]
        ans = ans_map.get(q.pk)
        sel = ans.selected_option if ans else ''
        item = {
            'number': idx,
            'id': q.pk,
            'question_text': q.question_text,
            'selected_option': sel,
            'selected_text': q.option_text(sel) if sel else '',
            'is_correct': bool(ans and ans.is_correct) if reveal else None,
            'duration_seconds': ans.duration_seconds if ans else 0,
            'duration_display': format_duration_compact(ans.duration_seconds if ans else 0),
            'points': q.points,
            'points_earned': (ans.points_earned if ans else 0) if reveal else None,
        }
        if reveal:
            item['correct_option'] = q.correct_option
            item['correct_text'] = q.option_text(q.correct_option)
            item['explanation'] = q.explanation
        question_breakdown.append(item)

    public_leaderboard = []
    if quiz.show_leaderboard_to_employees:
        for row in leaderboard[:50]:
            public_leaderboard.append({
                'rank': row['rank'],
                'employee_id': row['employee_id'],
                'employee_name': row['employee_name'],
                'employee_role': row['employee_role'],
                'is_me': row['employee_id'] == current_user.pk,
                'score_percentage': row['score_percentage'],
                'correct_count': row['correct_count'],
                'total_questions': row['total_questions'],
                'total_duration_seconds': row['total_duration_seconds'],
                'total_duration_display': row['total_duration_display'],
                'passed': row['passed'],
            })

    avg_q_sec = round(attempt.total_duration_seconds / attempt.total_questions, 1) if attempt.total_questions else 0
    return {
        'quiz_id': quiz.pk,
        'title': quiz.title,
        'pass_percentage': quiz.pass_percentage,
        'reveal_answers_after_submit': reveal,
        'show_leaderboard_to_employees': quiz.show_leaderboard_to_employees,
        'attempt': {
            'id': attempt.pk,
            'rank': my_rank,
            'total_participants': len(leaderboard),
            'total_questions': attempt.total_questions,
            'answered_count': attempt.answered_count,
            'correct_count': attempt.correct_count,
            'wrong_count': attempt.wrong_count,
            'skipped_count': attempt.skipped_count,
            'score_points': attempt.score_points,
            'max_points': attempt.max_points,
            'score_percentage': float(attempt.score_percentage),
            'passed': attempt.passed,
            'total_duration_seconds': attempt.total_duration_seconds,
            'total_duration_display': format_duration_compact(attempt.total_duration_seconds),
            'avg_seconds_per_question': avg_q_sec,
            'submission_reason': attempt.submission_reason,
            'proctoring_enabled': attempt.proctoring_enabled,
            'warning_count': attempt.warning_count,
            'integrity_score': attempt.integrity_score,
            'proctor_status': attempt.proctor_status,
            'proctor_status_display': attempt.get_proctor_status_display(),
            'submitted_at': attempt.submitted_at.isoformat() if attempt.submitted_at else None,
        },
        'questions': question_breakdown,
        'leaderboard': public_leaderboard,
    }
