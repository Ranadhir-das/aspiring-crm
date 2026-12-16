"""Core domain services for Vaani Employee Quizzes:
- Assignment & push/in-app notifications
- Attempt start/resume, answer saving with per-question duration tracking
- Server-side grading & final submission
- Leaderboard ranking & per-question analytics
- Excel (.xlsx) results & leaderboard export
"""
from __future__ import annotations

import io
import random
from decimal import Decimal
from typing import Any, Dict, List, Optional

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from .models import (
    Quiz,
    QuizAnswer,
    QuizAssignment,
    QuizAttempt,
    QuizProctorEvent,
    QuizQuestion,
)
from .proctor_ai import (
    WARNING_EVENT_TYPES,
    analyze_snapshot_server,
    decode_snapshot_base64,
    recompute_attempt_proctor_metrics,
    severity_for_event,
)


def format_duration_compact(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    if sec >= 3600:
        h = sec // 3600
        m = (sec % 3600) // 60
        s = sec % 60
        return f'{h}h {m:02d}m {s:02d}s'
    if sec >= 60:
        m = sec // 60
        s = sec % 60
        return f'{m}m {s:02d}s'
    return f'{sec}s'


def employee_display_name(user) -> str:
    if not user:
        return '—'
    return user.get_full_name() or user.username


def notify_quiz_assigned(quiz: Quiz, employees: List[User], *, assigned_by=None):
    """Creates in-app Notifications and sends push alerts for newly assigned employees."""
    from apps.notifications.models import Notification
    from apps.notifications.services import create_notification, send_push_to_user

    q_count = quiz.questions.count()
    proctor_tag = ' · Camera & AI Monitored' if quiz.camera_proctoring_enabled else ''
    title = f'New Quiz Assigned: {quiz.title[:60]}'
    body = f'{q_count} question{"s" if q_count != 1 else ""}{proctor_tag}. Open Vaani app to start your quiz.'
    data = {
        'type': Notification.Type.QUIZ_ASSIGNED,
        'quiz_id': quiz.pk,
        'camera_proctoring_enabled': quiz.camera_proctoring_enabled,
        'assigned_by_id': assigned_by.pk if assigned_by else None,
    }
    for emp in employees:
        if not emp or not emp.is_active:
            continue
        create_notification(
            recipient=emp,
            notification_type=Notification.Type.QUIZ_ASSIGNED,
            title=title,
            body=body,
            data=data,
        )
        send_push_to_user(user=emp, title=title, body=body, data=data)


@transaction.atomic
def assign_employees_to_quiz(
    quiz: Quiz,
    employee_ids: List[int],
    *,
    assigned_by: User,
    publish: bool = False,
    remove_unselected: bool = False,
) -> Dict[str, int]:
    """Assigns selected active employees to a quiz. Optionally publishes & sends notifications."""
    clean_ids = {int(eid) for eid in employee_ids if str(eid).isdigit()}
    target_users = list(User.objects.filter(pk__in=clean_ids, is_active=True))

    existing_map = {
        a.employee_id: a
        for a in QuizAssignment.objects.filter(quiz=quiz).select_related('employee')
    }

    created_assignments = []
    for emp in target_users:
        if emp.pk not in existing_map:
            created_assignments.append(
                QuizAssignment.objects.create(
                    quiz=quiz,
                    employee=emp,
                    assigned_by=assigned_by,
                    status=QuizAssignment.Status.ASSIGNED,
                )
            )

    removed_count = 0
    if remove_unselected:
        # Never delete assignments that already have an in-progress or completed attempt
        to_remove = QuizAssignment.objects.filter(
            quiz=quiz,
            status=QuizAssignment.Status.ASSIGNED,
        ).exclude(employee_id__in=clean_ids)
        removed_count, _ = to_remove.delete()

    if publish and quiz.status != Quiz.Status.PUBLISHED:
        quiz.status = Quiz.Status.PUBLISHED
        quiz.published_at = timezone.now()
        quiz.save(update_fields=['status', 'published_at', 'updated_at'])

    # Notify everyone assigned who hasn't been notified yet once the quiz is PUBLISHED
    to_notify_users: List[User] = []
    if quiz.status == Quiz.Status.PUBLISHED:
        now = timezone.now()
        unnotified = list(
            QuizAssignment.objects.filter(quiz=quiz, notified_at__isnull=True)
            .select_related('employee')
        )
        if unnotified:
            QuizAssignment.objects.filter(pk__in=[a.pk for a in unnotified]).update(notified_at=now)
            to_notify_users = [a.employee for a in unnotified]

    if to_notify_users:
        quiz_pk = quiz.pk
        assigner_pk = assigned_by.pk if assigned_by else None
        user_pks = [u.pk for u in to_notify_users]

        def _dispatch():
            fresh_quiz = Quiz.objects.filter(pk=quiz_pk).first()
            fresh_assigner = User.objects.filter(pk=assigner_pk).first() if assigner_pk else None
            fresh_users = list(User.objects.filter(pk__in=user_pks, is_active=True))
            if fresh_quiz and fresh_users:
                notify_quiz_assigned(fresh_quiz, fresh_users, assigned_by=fresh_assigner)

        transaction.on_commit(_dispatch)

    return {
        'created': len(created_assignments),
        'removed': removed_count,
        'notified': len(to_notify_users),
        'total_assigned': QuizAssignment.objects.filter(quiz=quiz).count(),
    }


@transaction.atomic
def start_or_resume_attempt(assignment: QuizAssignment) -> QuizAttempt:
    """Starts a new QuizAttempt for the employee or resumes an active unsubmitted attempt."""
    quiz = assignment.quiz
    attempt = QuizAttempt.objects.filter(assignment=assignment).first()
    if attempt is not None:
        return attempt

    questions = list(quiz.questions.order_by('order', 'id'))
    if not questions:
        raise ValueError('This quiz has no questions yet.')

    q_ids = [q.pk for q in questions]
    if quiz.shuffle_questions:
        random.shuffle(q_ids)

    opt_orders: Dict[str, List[str]] = {}
    for q in questions:
        keys = [o['key'] for o in q.options_list()]
        if quiz.shuffle_options and q.question_type == QuizQuestion.QuestionType.MCQ:
            random.shuffle(keys)
        opt_orders[str(q.pk)] = keys

    max_pts = sum(q.points for q in questions)
    attempt = QuizAttempt.objects.create(
        assignment=assignment,
        quiz=quiz,
        employee=assignment.employee,
        question_order=q_ids,
        option_orders=opt_orders,
        started_at=timezone.now(),
        total_questions=len(questions),
        max_points=max_pts,
        proctoring_enabled=quiz.camera_proctoring_enabled,
        integrity_score=100,
        proctor_status=(
            QuizAttempt.ProctorStatus.CLEAN
            if quiz.camera_proctoring_enabled
            else QuizAttempt.ProctorStatus.NOT_REQUIRED
        ),
    )

    if assignment.status == QuizAssignment.Status.ASSIGNED:
        assignment.status = QuizAssignment.Status.IN_PROGRESS
        assignment.save(update_fields=['status'])

    return attempt


@transaction.atomic
def save_quiz_answer(
    attempt: QuizAttempt,
    *,
    question_id: int,
    selected_option: str = '',
    duration_seconds_delta: int = 0,
    duration_seconds_total: Optional[int] = None,
) -> QuizAnswer:
    """Saves or updates an employee's answer & accumulates per-question duration."""
    if attempt.is_submitted:
        raise ValueError('This quiz attempt has already been submitted.')

    question = QuizQuestion.objects.filter(quiz_id=attempt.quiz_id, pk=question_id).first()
    if not question:
        raise ValueError('Question does not belong to this quiz.')

    clean_opt = (selected_option or '').strip().upper()
    valid_keys = {o['key'] for o in question.options_list()}
    if clean_opt and clean_opt not in valid_keys:
        raise ValueError(f'Invalid option "{clean_opt}" for this question.')

    ans, _ = QuizAnswer.objects.get_or_create(attempt=attempt, question=question)
    if clean_opt:
        ans.selected_option = clean_opt
        ans.answered_at = timezone.now()

    if duration_seconds_total is not None:
        # Never shrink recorded time on retry/out-of-order sync
        ans.duration_seconds = max(ans.duration_seconds, max(0, min(86400, int(duration_seconds_total))))
    elif duration_seconds_delta:
        ans.duration_seconds = min(86400, ans.duration_seconds + max(0, int(duration_seconds_delta)))

    ans.visit_count = min(999, ans.visit_count + 1)
    ans.is_correct = bool(ans.selected_option and ans.selected_option == question.correct_option)
    ans.points_earned = question.points if ans.is_correct else 0
    ans.save()
    return ans


@transaction.atomic
def record_proctor_event(
    attempt: QuizAttempt,
    *,
    event_type: str,
    question_id: Optional[int] = None,
    face_count_client: int = -1,
    head_yaw: Optional[float] = None,
    head_pitch: Optional[float] = None,
    details: str = '',
    snapshot_base64: Optional[str] = None,
) -> Dict[str, Any]:
    """Stores an AI proctoring event + optional snapshot, runs server-side OpenCV check,
    recomputes integrity score, and signals if max warnings auto-submit should fire."""
    if attempt.is_submitted:
        return {
            'recorded': False,
            'warning_count': attempt.warning_count,
            'max_warnings': attempt.quiz.max_warnings,
            'integrity_score': attempt.integrity_score,
            'proctor_status': attempt.proctor_status,
            'should_auto_submit': False,
        }

    etype = (event_type or 'CHECKPOINT').strip().upper()
    valid_types = set(QuizProctorEvent.EventType.values)
    if etype not in valid_types:
        etype = QuizProctorEvent.EventType.CHECKPOINT

    blob, mime = decode_snapshot_base64(snapshot_base64)
    # Always store violation snapshots; cap routine movement/checkpoint snapshots at 80 per attempt
    if blob and etype not in WARNING_EVENT_TYPES:
        existing_snaps = attempt.proctor_events.filter(snapshot__isnull=False).count()
        if existing_snaps >= 80:
            blob = None
    ai_info = analyze_snapshot_server(blob) if blob else {'server_face_count': -1, 'analyzer': 'none'}

    question_obj = None
    if question_id:
        question_obj = QuizQuestion.objects.filter(quiz_id=attempt.quiz_id, pk=question_id).first()

    # If client sent a regular CHECKPOINT but OpenCV detected 0 or >=2 faces or obstructed camera,
    # record it in ai_analysis (keep client event_type accurate while enriching audit data)
    ev = QuizProctorEvent.objects.create(
        attempt=attempt,
        question=question_obj,
        event_type=etype,
        severity=severity_for_event(etype),
        face_count_client=int(face_count_client) if face_count_client is not None else -1,
        face_count_server=int(ai_info.get('server_face_count', -1)),
        head_yaw=head_yaw,
        head_pitch=head_pitch,
        details=(details or '')[:300],
        snapshot=blob,
        snapshot_mime=mime,
        ai_analysis=ai_info,
    )

    metrics = recompute_attempt_proctor_metrics(attempt)
    quiz = attempt.quiz
    should_auto_submit = bool(
        quiz.camera_proctoring_enabled
        and quiz.auto_submit_on_max_warnings
        and quiz.max_warnings > 0
        and metrics['warning_count'] >= quiz.max_warnings
        and etype in WARNING_EVENT_TYPES
    )

    return {
        'recorded': True,
        'event_id': ev.pk,
        'event_type': ev.event_type,
        'severity': ev.severity,
        'warning_count': metrics['warning_count'],
        'max_warnings': quiz.max_warnings,
        'integrity_score': metrics['integrity_score'],
        'proctor_status': metrics['proctor_status'],
        'should_auto_submit': should_auto_submit,
    }


@transaction.atomic
def submit_quiz_attempt(
    attempt: QuizAttempt,
    *,
    answers_batch: Optional[List[Dict[str, Any]]] = None,
    total_duration_seconds: Optional[int] = None,
    submission_reason: str = QuizAttempt.SubmissionReason.USER_SUBMIT,
) -> QuizAttempt:
    """Applies any final unsynced answers, grades all questions server-side,
    locks the attempt, and updates the assignment status."""
    if attempt.is_submitted:
        return attempt

    if answers_batch:
        for item in answers_batch:
            qid = item.get('question_id')
            if not qid:
                continue
            try:
                save_quiz_answer(
                    attempt,
                    question_id=int(qid),
                    selected_option=str(item.get('selected_option') or ''),
                    duration_seconds_total=(
                        int(item['duration_seconds'])
                        if item.get('duration_seconds') is not None
                        else None
                    ),
                )
            except ValueError:
                continue

    questions = list(attempt.quiz.questions.order_by('order', 'id'))
    ans_map = {a.question_id: a for a in attempt.answers.select_related('question')}

    total_q = len(questions)
    answered = 0
    correct = 0
    wrong = 0
    skipped = 0
    score_pts = 0
    max_pts = 0
    sum_q_duration = 0

    for q in questions:
        max_pts += q.points
        ans = ans_map.get(q.pk)
        if not ans or not ans.selected_option:
            skipped += 1
            if ans:
                sum_q_duration += ans.duration_seconds
            continue
        answered += 1
        sum_q_duration += ans.duration_seconds
        is_right = ans.selected_option.upper() == q.correct_option.upper()
        pts = q.points if is_right else 0
        if ans.is_correct != is_right or ans.points_earned != pts:
            ans.is_correct = is_right
            ans.points_earned = pts
            ans.save(update_fields=['is_correct', 'points_earned', 'updated_at'])
        if is_right:
            correct += 1
            score_pts += pts
        else:
            wrong += 1

    now = timezone.now()
    wall_elapsed = max(1, int((now - attempt.started_at).total_seconds()))
    if total_duration_seconds is not None and int(total_duration_seconds) > 0:
        final_duration = min(max(int(total_duration_seconds), sum_q_duration), wall_elapsed + 30)
    else:
        final_duration = sum_q_duration if sum_q_duration > 0 else wall_elapsed

    pct = Decimal('0.00')
    if max_pts > 0:
        pct = (Decimal(score_pts) * Decimal('100') / Decimal(max_pts)).quantize(Decimal('0.01'))

    norm_reason = (
        QuizAttempt.SubmissionReason.MAX_WARNINGS_AUTO_SUBMIT
        if submission_reason == QuizAttempt.SubmissionReason.MAX_WARNINGS_AUTO_SUBMIT
        else QuizAttempt.SubmissionReason.USER_SUBMIT
    )

    attempt.submitted_at = now
    attempt.total_duration_seconds = max(1, int(final_duration))
    attempt.total_questions = total_q
    attempt.answered_count = answered
    attempt.correct_count = correct
    attempt.wrong_count = wrong
    attempt.skipped_count = skipped
    attempt.score_points = score_pts
    attempt.max_points = max_pts
    attempt.score_percentage = pct
    attempt.passed = pct >= Decimal(attempt.quiz.pass_percentage)
    attempt.submission_reason = norm_reason
    attempt.save()

    recompute_attempt_proctor_metrics(attempt)

    assignment = attempt.assignment
    assignment.status = (
        QuizAssignment.Status.AUTO_SUBMITTED
        if norm_reason == QuizAttempt.SubmissionReason.MAX_WARNINGS_AUTO_SUBMIT
        else QuizAssignment.Status.COMPLETED
    )
    assignment.save(update_fields=['status'])
    return attempt


def build_quiz_leaderboard(quiz: Quiz) -> List[Dict[str, Any]]:
    """Returns the ranked leaderboard for all submitted attempts of a quiz.
    Ranking priority:
      1. Highest score_percentage
      2. Highest correct_count
      3. Fastest total_duration_seconds
      4. Highest integrity_score
    """
    from django.db.models import Count, Q
    attempts = list(
        QuizAttempt.objects.filter(quiz=quiz, submitted_at__isnull=False)
        .select_related('employee')
        .annotate(
            snapshot_count=Count('proctor_events', filter=Q(proctor_events__snapshot__isnull=False)),
            movement_count=Count('proctor_events', filter=Q(proctor_events__event_type='FACE_MOVEMENT')),
        )
        .order_by(
            '-score_percentage',
            '-correct_count',
            'total_duration_seconds',
            '-integrity_score',
            'submitted_at',
        )
    )
    rows = []
    for idx, att in enumerate(attempts, start=1):
        avg_per_q = round(att.total_duration_seconds / att.total_questions, 1) if att.total_questions else 0
        rows.append({
            'rank': idx,
            'attempt_id': att.pk,
            'employee_id': att.employee_id,
            'employee_name': employee_display_name(att.employee),
            'employee_username': att.employee.username,
            'employee_role': att.employee.get_role_display(),
            'score_percentage': float(att.score_percentage),
            'score_points': att.score_points,
            'max_points': att.max_points,
            'correct_count': att.correct_count,
            'wrong_count': att.wrong_count,
            'skipped_count': att.skipped_count,
            'total_questions': att.total_questions,
            'passed': att.passed,
            'total_duration_seconds': att.total_duration_seconds,
            'total_duration_display': format_duration_compact(att.total_duration_seconds),
            'avg_seconds_per_question': avg_per_q,
            'proctoring_enabled': att.proctoring_enabled,
            'warning_count': att.warning_count,
            'snapshot_count': getattr(att, 'snapshot_count', 0),
            'movement_count': getattr(att, 'movement_count', 0),
            'integrity_score': att.integrity_score,
            'proctor_status': att.proctor_status,
            'proctor_status_display': att.get_proctor_status_display(),
            'submission_reason': att.submission_reason,
            'submitted_at': att.submitted_at,
        })
    return rows


def build_quiz_analytics(quiz: Quiz) -> Dict[str, Any]:
    """Computes full quiz-level KPIs, leaderboard, pending employees, and per-question analytics."""
    assignments = list(
        QuizAssignment.objects.filter(quiz=quiz)
        .select_related('employee')
        .order_by('employee__first_name', 'employee__username')
    )
    leaderboard = build_quiz_leaderboard(quiz)
    completed_emp_ids = {r['employee_id'] for r in leaderboard}

    pending_employees = [
        {
            'employee_id': a.employee_id,
            'employee_name': employee_display_name(a.employee),
            'employee_role': a.employee.get_role_display(),
            'status': a.status,
            'status_display': a.get_status_display(),
            'assigned_at': a.assigned_at,
        }
        for a in assignments
        if a.employee_id not in completed_emp_ids
    ]

    total_assigned = len(assignments)
    completed_count = len(leaderboard)
    completion_rate = round((completed_count / total_assigned) * 100, 1) if total_assigned else 0.0
    avg_score = round(sum(r['score_percentage'] for r in leaderboard) / completed_count, 1) if completed_count else 0.0
    passed_count = sum(1 for r in leaderboard if r['passed'])
    pass_rate = round((passed_count / completed_count) * 100, 1) if completed_count else 0.0
    avg_duration = int(round(sum(r['total_duration_seconds'] for r in leaderboard) / completed_count)) if completed_count else 0
    fastest_duration = min((r['total_duration_seconds'] for r in leaderboard), default=0)
    flagged_count = sum(1 for r in leaderboard if r['proctor_status'] in {'FLAGGED', 'HIGH_RISK'})
    avg_integrity = int(round(sum(r['integrity_score'] for r in leaderboard) / completed_count)) if completed_count else 100

    # Per-question accuracy & average time taken
    questions = list(quiz.questions.order_by('order', 'id'))
    submitted_attempt_ids = [r['attempt_id'] for r in leaderboard]
    answers_by_q: Dict[int, List[QuizAnswer]] = {q.pk: [] for q in questions}
    if submitted_attempt_ids:
        for ans in QuizAnswer.objects.filter(attempt_id__in=submitted_attempt_ids):
            if ans.question_id in answers_by_q:
                answers_by_q[ans.question_id].append(ans)

    question_stats = []
    for idx, q in enumerate(questions, start=1):
        q_ans = answers_by_q.get(q.pk, [])
        right_n = sum(1 for a in q_ans if a.selected_option and a.is_correct)
        wrong_n = sum(1 for a in q_ans if a.selected_option and not a.is_correct)
        skipped_n = max(0, completed_count - right_n - wrong_n)
        acc = round((right_n / completed_count) * 100, 1) if completed_count else 0.0
        durations = [a.duration_seconds for a in q_ans if a.duration_seconds > 0]
        avg_sec = round(sum(durations) / len(durations), 1) if durations else 0.0
        question_stats.append({
            'number': idx,
            'id': q.pk,
            'question_text': q.question_text,
            'question_type': q.get_question_type_display(),
            'correct_option': q.correct_option,
            'correct_text': q.option_text(q.correct_option),
            'points': q.points,
            'right_count': right_n,
            'wrong_count': wrong_n,
            'skipped_count': skipped_n,
            'accuracy_pct': acc,
            'avg_seconds': avg_sec,
            'avg_seconds_display': format_duration_compact(int(round(avg_sec))),
        })

    return {
        'total_assigned': total_assigned,
        'completed_count': completed_count,
        'pending_count': len(pending_employees),
        'completion_rate': completion_rate,
        'avg_score': avg_score,
        'passed_count': passed_count,
        'pass_rate': pass_rate,
        'avg_duration_seconds': avg_duration,
        'avg_duration_display': format_duration_compact(avg_duration),
        'fastest_duration_display': format_duration_compact(fastest_duration) if fastest_duration else '—',
        'flagged_count': flagged_count,
        'avg_integrity': avg_integrity,
        'leaderboard': leaderboard,
        'pending_employees': pending_employees,
        'question_stats': question_stats,
    }


def export_quiz_results_xlsx(quiz: Quiz) -> bytes:
    """Exports full Quiz Leaderboard + Per-Question Analytics as a 2-sheet Excel (.xlsx) workbook."""
    analytics = build_quiz_analytics(quiz)
    wb = openpyxl.Workbook()

    # Sheet 1: Leaderboard & Results
    ws = wb.active
    ws.title = 'Leaderboard & Results'
    headers = [
        'Rank',
        'Employee',
        'Username',
        'Role',
        'Score %',
        'Points',
        'Right',
        'Wrong',
        'Skipped',
        'Result',
        'Total Time',
        'Avg Time / Q (s)',
        'Integrity Score %',
        'Warnings',
        'Proctor Status',
        'Submitted At',
    ]
    ws.append(headers)
    fill = PatternFill(start_color='4F46E5', end_color='4F46E5', fill_type='solid')
    font = Font(bold=True, color='FFFFFF')
    for idx in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=idx)
        c.fill = fill
        c.font = font
        c.alignment = Alignment(horizontal='center', vertical='center')

    for row in analytics['leaderboard']:
        ws.append([
            row['rank'],
            row['employee_name'],
            row['employee_username'],
            row['employee_role'],
            row['score_percentage'],
            f"{row['score_points']} / {row['max_points']}",
            row['correct_count'],
            row['wrong_count'],
            row['skipped_count'],
            'PASS' if row['passed'] else 'FAIL',
            row['total_duration_display'],
            row['avg_seconds_per_question'],
            row['integrity_score'] if row['proctoring_enabled'] else 'N/A',
            row['warning_count'] if row['proctoring_enabled'] else 0,
            row['proctor_status_display'],
            timezone.localtime(row['submitted_at']).strftime('%Y-%m-%d %H:%M') if row['submitted_at'] else '',
        ])
    ws.freeze_panes = 'A2'

    # Sheet 2: Question Analytics
    ws2 = wb.create_sheet('Question Analytics')
    q_headers = ['#', 'Question', 'Type', 'Correct Option', 'Points', 'Right', 'Wrong', 'Skipped', 'Accuracy %', 'Avg Time (s)']
    ws2.append(q_headers)
    for idx in range(1, len(q_headers) + 1):
        c = ws2.cell(row=1, column=idx)
        c.fill = fill
        c.font = font
    for qs in analytics['question_stats']:
        ws2.append([
            qs['number'],
            qs['question_text'],
            qs['question_type'],
            f"{qs['correct_option']} — {qs['correct_text']}",
            qs['points'],
            qs['right_count'],
            qs['wrong_count'],
            qs['skipped_count'],
            qs['accuracy_pct'],
            qs['avg_seconds'],
        ])
    ws2.freeze_panes = 'A2'

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
