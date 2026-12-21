"""CRM Web Views for Employee Quizzes & AI Proctoring Hub."""
from __future__ import annotations

from datetime import datetime
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounts.capabilities import is_management_user
from apps.accounts.models import User
from apps.web.models import AuditEvent
from apps.web.views import workspace
from .importers import build_csv_template, build_xlsx_template, parse_quiz_questions_file
from .models import (
    Quiz,
    QuizAssignment,
    QuizAttempt,
    QuizProctorEvent,
    QuizQuestion,
)
from .services import (
    assign_employees_to_quiz,
    build_quiz_analytics,
    employee_display_name,
    export_quiz_results_xlsx,
    format_duration_compact,
)


def _require_quiz_admin(user):
    if not is_management_user(user):
        raise PermissionDenied('Only Super Admins, Admins, and Managers can manage quizzes.')


def _quiz_page(request, template, **context):
    from apps.accounts.capabilities import (
        can_assign_projects,
        is_caller_capable,
        is_it_team_lead,
        is_management_user as is_mgmt,
    )
    user = request.user
    can_manage = is_mgmt(user)
    base_ctx = {
        'section': 'quizzes',
        'can_manage': can_manage,
        'can_manage_employees': user.role in {'SUPER_ADMIN', 'ADMIN'},
        'can_call': can_manage or is_caller_capable(user),
        'can_finance': user.role in {'SUPER_ADMIN', 'ADMIN', 'ACCOUNTANT'},
        'is_it_team_lead': is_it_team_lead(user),
        'can_assign_projects': can_assign_projects(user),
        'display_name': employee_display_name(user),
        'current_time': timezone.localtime(),
        'workspace_timezone': timezone.get_current_timezone_name(),
    }
    base_ctx.update(context)
    return render(request, f'quizzes/{template}.html', base_ctx)


def _parse_due_at(raw_val: str):
    text = (raw_val or '').strip()
    if not text:
        return None
    for fmt in ('%Y-%m-%dT%H:%M', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            dt = datetime.strptime(text, fmt)
            if fmt == '%Y-%m-%d':
                dt = dt.replace(hour=23, minute=59)
            return timezone.make_aware(dt, timezone.get_current_timezone())
        except ValueError:
            continue
    return None


@workspace(employee=True)
def quiz_hub(request):
    user = request.user
    is_admin = is_management_user(user)

    if not is_admin:
        assignments = list(
            QuizAssignment.objects.filter(
                employee=user,
                quiz__status=Quiz.Status.PUBLISHED,
            )
            .select_related('quiz')
            .prefetch_related('quiz__questions')
            .order_by('-assigned_at')
        )
        attempt_map = {a.assignment_id: a for a in QuizAttempt.objects.filter(assignment__in=assignments)}
        for asgn in assignments:
            asgn.attempt_obj = attempt_map.get(asgn.pk)
            if asgn.attempt_obj and asgn.attempt_obj.is_submitted:
                asgn.attempt_obj.duration_display = format_duration_compact(asgn.attempt_obj.total_duration_seconds)
        return _quiz_page(
            request,
            'employee_hub',
            assignments=assignments,
        )

    status_filter = (request.GET.get('status') or '').strip().upper()
    q_search = (request.GET.get('q') or '').strip()

    quizzes_qs = Quiz.objects.select_related('created_by').annotate(
        question_count=Count('questions', distinct=True),
        assigned_count=Count('assignments', distinct=True),
        completed_count=Count(
            'attempts',
            filter=Q(attempts__submitted_at__isnull=False),
            distinct=True,
        ),
        flagged_count=Count(
            'attempts',
            filter=Q(attempts__submitted_at__isnull=False, attempts__proctor_status__in=['FLAGGED', 'HIGH_RISK']),
            distinct=True,
        ),
    )

    if status_filter in Quiz.Status.values:
        quizzes_qs = quizzes_qs.filter(status=status_filter)
    if q_search:
        quizzes_qs = quizzes_qs.filter(Q(title__icontains=q_search) | Q(description__icontains=q_search))

    quizzes = list(quizzes_qs.order_by('-created_at', '-id'))

    all_quizzes = Quiz.objects.all()
    all_submitted = QuizAttempt.objects.filter(submitted_at__isnull=False)
    total_submitted = all_submitted.count()
    avg_accuracy = 0.0
    if total_submitted:
        scores = list(all_submitted.values_list('score_percentage', flat=True))
        avg_accuracy = round(sum(float(s) for s in scores) / total_submitted, 1)

    metrics = {
        'total_quizzes': all_quizzes.count(),
        'published_quizzes': all_quizzes.filter(status=Quiz.Status.PUBLISHED).count(),
        'proctored_quizzes': all_quizzes.filter(camera_proctoring_enabled=True).count(),
        'total_completions': total_submitted,
        'avg_accuracy': avg_accuracy,
        'flagged_attempts': all_submitted.filter(proctor_status__in=['FLAGGED', 'HIGH_RISK']).count(),
    }

    return _quiz_page(
        request,
        'hub',
        quizzes=quizzes,
        metrics=metrics,
        status_filter=status_filter,
        q_search=q_search,
    )


@workspace(employee=True)
def quiz_create(request):
    _require_quiz_admin(request.user)
    active_employees = list(User.objects.filter(is_active=True).order_by('role', 'first_name', 'username'))

    if request.method == 'POST':
        title = (request.POST.get('title') or '').strip()
        if not title:
            messages.error(request, 'Quiz title is required.')
        else:
            description = (request.POST.get('description') or '').strip()
            instructions = (request.POST.get('instructions') or '').strip()
            camera_proctoring = request.POST.get('camera_proctoring_enabled') == 'on'
            try:
                max_warnings = max(0, min(20, int(request.POST.get('max_warnings') or 5)))
            except ValueError:
                max_warnings = 5
            auto_submit = request.POST.get('auto_submit_on_max_warnings') == 'on'
            shuffle_q = request.POST.get('shuffle_questions') == 'on'
            shuffle_o = request.POST.get('shuffle_options') == 'on'
            reveal_ans = request.POST.get('reveal_answers_after_submit') == 'on'
            show_lb = request.POST.get('show_leaderboard_to_employees', 'on') == 'on'
            try:
                pass_pct = max(1, min(100, int(request.POST.get('pass_percentage') or 60)))
            except ValueError:
                pass_pct = 60
            due_at = _parse_due_at(request.POST.get('due_at') or '')
            action = (request.POST.get('submit_action') or 'draft').strip().lower()
            selected_emp_ids = request.POST.getlist('employee_ids')
            uploaded_file = request.FILES.get('questions_file')

            imported_rows = []
            import_errors = []
            if uploaded_file:
                imported_rows, import_errors = parse_quiz_questions_file(uploaded_file)
                if import_errors:
                    for err in import_errors[:8]:
                        messages.error(request, err)
                    return _quiz_page(
                        request,
                        'create',
                        active_employees=active_employees,
                        role_choices=User.Role.choices,
                        posted=request.POST,
                        selected_emp_ids=set(selected_emp_ids),
                    )

            with transaction.atomic():
                quiz = Quiz.objects.create(
                    title=title[:200],
                    description=description,
                    instructions=instructions,
                    camera_proctoring_enabled=camera_proctoring,
                    max_warnings=max_warnings if camera_proctoring else 0,
                    auto_submit_on_max_warnings=auto_submit if camera_proctoring else False,
                    shuffle_questions=shuffle_q,
                    shuffle_options=shuffle_o,
                    reveal_answers_after_submit=reveal_ans,
                    show_leaderboard_to_employees=show_lb,
                    pass_percentage=pass_pct,
                    due_at=due_at,
                    created_by=request.user,
                )
                for idx, item in enumerate(imported_rows, start=1):
                    QuizQuestion.objects.create(quiz=quiz, order=idx, **item)

                want_publish = action == 'publish'
                if want_publish and not imported_rows:
                    want_publish = False
                    messages.warning(request, 'Quiz saved as Draft — add or import at least 1 question before publishing.')

                if selected_emp_ids or want_publish:
                    assign_employees_to_quiz(
                        quiz,
                        selected_emp_ids,
                        assigned_by=request.user,
                        publish=want_publish,
                    )

                AuditEvent.objects.create(
                    actor=request.user,
                    category='QUIZ',
                    description=(
                        f'Created quiz #{quiz.pk} "{quiz.title}" '
                        f'({len(imported_rows)} Qs, {len(selected_emp_ids)} assigned, '
                        f'proctoring={"ON" if camera_proctoring else "OFF"})'
                    )[:500],
                )

            if want_publish:
                messages.success(
                    request,
                    f'Quiz "{quiz.title}" published with {len(imported_rows)} question(s) and assigned to {len(selected_emp_ids)} employee(s)!',
                )
                return redirect('quizzes:analytics', pk=quiz.pk)

            messages.success(
                request,
                f'Quiz "{quiz.title}" created ({len(imported_rows)} question(s) imported). Review questions or assign employees below.',
            )
            return redirect('quizzes:manage', pk=quiz.pk)

    return _quiz_page(
        request,
        'create',
        active_employees=active_employees,
        role_choices=User.Role.choices,
        posted={},
        selected_emp_ids=set(),
    )


@workspace(employee=True)
def quiz_manage(request, pk):
    _require_quiz_admin(request.user)
    quiz = get_object_or_404(Quiz.objects.select_related('created_by'), pk=pk)

    if request.method == 'POST' and request.POST.get('form_kind') == 'settings':
        title = (request.POST.get('title') or '').strip()
        if not title:
            messages.error(request, 'Quiz title cannot be empty.')
        else:
            quiz.title = title[:200]
            quiz.description = (request.POST.get('description') or '').strip()
            quiz.instructions = (request.POST.get('instructions') or '').strip()
            quiz.camera_proctoring_enabled = request.POST.get('camera_proctoring_enabled') == 'on'
            try:
                quiz.max_warnings = max(0, min(20, int(request.POST.get('max_warnings') or 5)))
            except ValueError:
                quiz.max_warnings = 5
            quiz.auto_submit_on_max_warnings = request.POST.get('auto_submit_on_max_warnings') == 'on'
            quiz.shuffle_questions = request.POST.get('shuffle_questions') == 'on'
            quiz.shuffle_options = request.POST.get('shuffle_options') == 'on'
            quiz.reveal_answers_after_submit = request.POST.get('reveal_answers_after_submit') == 'on'
            quiz.show_leaderboard_to_employees = request.POST.get('show_leaderboard_to_employees') == 'on'
            try:
                quiz.pass_percentage = max(1, min(100, int(request.POST.get('pass_percentage') or 60)))
            except ValueError:
                quiz.pass_percentage = 60
            quiz.due_at = _parse_due_at(request.POST.get('due_at') or '')
            quiz.save()
            messages.success(request, 'Quiz settings updated.')
        return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=settings')

    questions = list(quiz.questions.order_by('order', 'id'))
    active_employees = list(User.objects.filter(is_active=True).order_by('role', 'first_name', 'username'))
    assignments = list(quiz.assignments.select_related('employee'))
    assigned_emp_ids = {a.employee_id for a in assignments}
    locked_emp_ids = {
        a.employee_id for a in assignments if a.status != QuizAssignment.Status.ASSIGNED
    }
    has_attempts = quiz.attempts.exists()
    active_tab = (request.GET.get('tab') or 'questions').strip().lower()
    if active_tab not in {'questions', 'assign', 'settings'}:
        active_tab = 'questions'

    return _quiz_page(
        request,
        'manage',
        quiz=quiz,
        questions=questions,
        active_employees=active_employees,
        assigned_emp_ids=assigned_emp_ids,
        locked_emp_ids=locked_emp_ids,
        role_choices=User.Role.choices,
        has_attempts=has_attempts,
        active_tab=active_tab,
    )


@require_POST
@workspace(employee=True)
def quiz_import_questions(request, pk):
    _require_quiz_admin(request.user)
    quiz = get_object_or_404(Quiz, pk=pk)
    uploaded = request.FILES.get('questions_file')
    replace_existing = request.POST.get('import_mode') == 'replace'

    if not uploaded:
        messages.error(request, 'Please select an Excel (.xlsx) or CSV (.csv) file to import.')
        return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=questions')

    if replace_existing and quiz.attempts.exists():
        messages.error(request, 'Cannot replace existing questions because employees have already started this quiz. You can still append new questions.')
        return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=questions')

    rows, errors = parse_quiz_questions_file(uploaded)
    if errors:
        for err in errors[:10]:
            messages.error(request, err)
        if len(errors) > 10:
            messages.error(request, f'...and {len(errors) - 10} more row error(s).')
        return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=questions')

    with transaction.atomic():
        if replace_existing:
            quiz.questions.all().delete()
            start_order = 1
        else:
            last = quiz.questions.order_by('-order').first()
            start_order = (last.order + 1) if last else 1

        for offset, item in enumerate(rows):
            QuizQuestion.objects.create(quiz=quiz, order=start_order + offset, **item)

    messages.success(
        request,
        f'Successfully imported {len(rows)} question{"s" if len(rows) != 1 else ""} into "{quiz.title}".',
    )
    return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=questions')


@require_POST
@workspace(employee=True)
def quiz_question_add(request, pk):
    _require_quiz_admin(request.user)
    quiz = get_object_or_404(Quiz, pk=pk)

    q_text = (request.POST.get('question_text') or '').strip()
    q_type = (request.POST.get('question_type') or 'MCQ').strip().upper()
    if q_type not in QuizQuestion.QuestionType.values:
        q_type = QuizQuestion.QuestionType.MCQ

    opt_a = (request.POST.get('option_a') or '').strip()
    opt_b = (request.POST.get('option_b') or '').strip()
    opt_c = (request.POST.get('option_c') or '').strip() if q_type == 'MCQ' else ''
    opt_d = (request.POST.get('option_d') or '').strip() if q_type == 'MCQ' else ''

    if q_type == QuizQuestion.QuestionType.TRUE_FALSE:
        opt_a = opt_a or 'True'
        opt_b = opt_b or 'False'

    correct = (request.POST.get('correct_option') or 'A').strip().upper()
    try:
        points = max(1, min(100, int(request.POST.get('points') or 1)))
    except ValueError:
        points = 1
    explanation = (request.POST.get('explanation') or '').strip()

    valid_keys = {'A', 'B'}
    if q_type == 'MCQ':
        if opt_c:
            valid_keys.add('C')
        if opt_d:
            valid_keys.add('D')

    if not q_text or not opt_a or not opt_b or correct not in valid_keys:
        messages.error(request, 'Please fill Question, Option A, Option B, and select a valid Correct Answer.')
        return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=questions')

    last = quiz.questions.order_by('-order').first()
    next_order = (last.order + 1) if last else 1
    QuizQuestion.objects.create(
        quiz=quiz,
        order=next_order,
        question_type=q_type,
        question_text=q_text,
        option_a=opt_a[:500],
        option_b=opt_b[:500],
        option_c=opt_c[:500],
        option_d=opt_d[:500],
        correct_option=correct,
        points=points,
        explanation=explanation,
    )
    messages.success(request, f'Added Question #{next_order}.')
    return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=questions')


@require_POST
@workspace(employee=True)
def quiz_question_edit(request, pk, qid):
    _require_quiz_admin(request.user)
    quiz = get_object_or_404(Quiz, pk=pk)
    question = get_object_or_404(QuizQuestion, quiz=quiz, pk=qid)

    q_text = (request.POST.get('question_text') or '').strip()
    q_type = (request.POST.get('question_type') or question.question_type).strip().upper()
    if q_type not in QuizQuestion.QuestionType.values:
        q_type = QuizQuestion.QuestionType.MCQ

    opt_a = (request.POST.get('option_a') or '').strip()
    opt_b = (request.POST.get('option_b') or '').strip()
    opt_c = (request.POST.get('option_c') or '').strip() if q_type == 'MCQ' else ''
    opt_d = (request.POST.get('option_d') or '').strip() if q_type == 'MCQ' else ''
    if q_type == QuizQuestion.QuestionType.TRUE_FALSE:
        opt_a = opt_a or 'True'
        opt_b = opt_b or 'False'

    correct = (request.POST.get('correct_option') or question.correct_option).strip().upper()
    valid_keys = {'A', 'B'}
    if q_type == 'MCQ':
        if opt_c:
            valid_keys.add('C')
        if opt_d:
            valid_keys.add('D')

    if not q_text or not opt_a or not opt_b or correct not in valid_keys:
        messages.error(request, 'Invalid question edit. Ensure Question, options, and Correct Answer are valid.')
        return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=questions')

    try:
        points = max(1, min(100, int(request.POST.get('points') or question.points)))
    except ValueError:
        points = question.points

    question.question_type = q_type
    question.question_text = q_text
    question.option_a = opt_a[:500]
    question.option_b = opt_b[:500]
    question.option_c = opt_c[:500]
    question.option_d = opt_d[:500]
    question.correct_option = correct
    question.points = points
    question.explanation = (request.POST.get('explanation') or '').strip()
    question.save()
    messages.success(request, f'Updated Question #{question.order}.')
    return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=questions')


@require_POST
@workspace(employee=True)
def quiz_question_delete(request, pk, qid):
    _require_quiz_admin(request.user)
    quiz = get_object_or_404(Quiz, pk=pk)
    if quiz.attempts.exists():
        messages.error(request, 'Cannot delete questions after employees have started answering.')
        return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=questions')
    question = get_object_or_404(QuizQuestion, quiz=quiz, pk=qid)
    question.delete()
    # Re-sequence orders cleanly
    for idx, q in enumerate(quiz.questions.order_by('order', 'id'), start=1):
        if q.order != idx:
            q.order = idx
            q.save(update_fields=['order'])
    messages.success(request, 'Question deleted.')
    return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=questions')


@require_POST
@workspace(employee=True)
def quiz_assign(request, pk):
    _require_quiz_admin(request.user)
    quiz = get_object_or_404(Quiz, pk=pk)
    employee_ids = request.POST.getlist('employee_ids')
    publish = request.POST.get('publish_now') == '1'

    if publish and not quiz.questions.exists():
        messages.error(request, 'Add or import at least 1 question before publishing this quiz.')
        return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=questions')

    res = assign_employees_to_quiz(
        quiz,
        employee_ids,
        assigned_by=request.user,
        publish=publish,
        remove_unselected=True,
    )

    AuditEvent.objects.create(
        actor=request.user,
        category='QUIZ',
        description=(
            f'Updated quiz #{quiz.pk} assignments (total={res["total_assigned"]}, '
            f'notified={res["notified"]}, status={quiz.status})'
        )[:500],
    )

    if publish:
        messages.success(
            request,
            f'Quiz "{quiz.title}" is LIVE! Assigned to {res["total_assigned"]} employee(s) ({res["notified"]} notification(s) sent).',
        )
        return redirect('quizzes:analytics', pk=quiz.pk)

    messages.success(
        request,
        f'Saved employee selection ({res["total_assigned"]} assigned, {res["notified"]} notified).',
    )
    return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=assign')


@require_POST
@workspace(employee=True)
def quiz_toggle_status(request, pk):
    _require_quiz_admin(request.user)
    quiz = get_object_or_404(Quiz, pk=pk)
    target = (request.POST.get('status') or '').strip().upper()
    if target not in Quiz.Status.values:
        messages.error(request, 'Invalid quiz status.')
        return redirect('quizzes:manage', pk=quiz.pk)

    if target == Quiz.Status.PUBLISHED:
        if not quiz.questions.exists():
            messages.error(request, 'Add or import at least 1 question before publishing.')
            return redirect(reverse('quizzes:manage', args=[quiz.pk]) + '?tab=questions')
        emp_ids = list(quiz.assignments.values_list('employee_id', flat=True))
        res = assign_employees_to_quiz(quiz, emp_ids, assigned_by=request.user, publish=True)
        messages.success(request, f'Quiz published! {res["notified"]} employee notification(s) dispatched.')
    else:
        quiz.status = target
        quiz.save(update_fields=['status', 'updated_at'])
        messages.success(request, f'Quiz status updated to {quiz.get_status_display()}.')
    return redirect('quizzes:manage', pk=quiz.pk)


@require_POST
@workspace(employee=True)
def quiz_delete(request, pk):
    _require_quiz_admin(request.user)
    quiz = get_object_or_404(Quiz, pk=pk)
    title = quiz.title
    quiz.delete()
    messages.success(request, f'Deleted quiz "{title}".')
    return redirect('quizzes:hub')


@workspace(employee=True)
def quiz_analytics(request, pk):
    _require_quiz_admin(request.user)
    quiz = get_object_or_404(Quiz.objects.select_related('created_by'), pk=pk)
    analytics = build_quiz_analytics(quiz)
    return _quiz_page(
        request,
        'analytics',
        quiz=quiz,
        analytics=analytics,
        podium=analytics['leaderboard'][:3],
    )


@workspace(employee=True)
def quiz_export_xlsx(request, pk):
    _require_quiz_admin(request.user)
    quiz = get_object_or_404(Quiz, pk=pk)
    data = export_quiz_results_xlsx(quiz)
    safe_name = ''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in quiz.title)[:48] or f'quiz_{quiz.pk}'
    resp = HttpResponse(
        data,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = f'attachment; filename="{safe_name}_results.xlsx"'
    return resp


@workspace(employee=True)
def quiz_attempt_detail(request, pk, attempt_id):
    _require_quiz_admin(request.user)
    quiz = get_object_or_404(Quiz, pk=pk)
    attempt = get_object_or_404(
        QuizAttempt.objects.select_related('employee', 'assignment'),
        pk=attempt_id,
        quiz=quiz,
    )

    q_map = {q.pk: q for q in quiz.questions.order_by('order', 'id')}
    ordered_ids = [qid for qid in (attempt.question_order or []) if qid in q_map] or list(q_map.keys())
    ans_map = {a.question_id: a for a in attempt.answers.all()}

    answer_rows = []
    for idx, qid in enumerate(ordered_ids, start=1):
        q = q_map[qid]
        ans = ans_map.get(q.pk)
        sel = ans.selected_option if ans else ''
        answer_rows.append({
            'number': idx,
            'question': q,
            'selected_option': sel,
            'selected_text': q.option_text(sel) if sel else '—',
            'correct_option': q.correct_option,
            'correct_text': q.option_text(q.correct_option),
            'is_correct': bool(ans and ans.is_correct),
            'skipped': not sel,
            'points_earned': ans.points_earned if ans else 0,
            'duration_seconds': ans.duration_seconds if ans else 0,
            'duration_display': format_duration_compact(ans.duration_seconds if ans else 0),
        })

    from django.db.models import BooleanField, Case, Value, When

    proctor_events = list(
        attempt.proctor_events.select_related('question')
        .defer('snapshot')
        .annotate(
            has_snapshot=Case(
                When(snapshot__isnull=True, then=Value(False)),
                When(snapshot=b'', then=Value(False)),
                default=Value(True),
                output_field=BooleanField(),
            )
        )
        .order_by('created_at', 'id')
    )
    snapshot_events = [ev for ev in proctor_events if ev.has_snapshot]
    violation_types = {'NO_FACE', 'MULTIPLE_FACES', 'LOOKING_AWAY', 'CAMERA_COVERED', 'APP_SWITCH', 'CAMERA_DENIED'}
    for ev in snapshot_events:
        if ev.event_type in violation_types:
            ev.filter_group = 'violation'
        elif ev.event_type == 'FACE_MOVEMENT':
            ev.filter_group = 'movement'
        else:
            ev.filter_group = 'checkpoint'

    violation_snapshot_count = sum(1 for ev in snapshot_events if ev.filter_group == 'violation')
    movement_snapshot_count = sum(1 for ev in snapshot_events if ev.filter_group == 'movement')
    checkpoint_snapshot_count = sum(1 for ev in snapshot_events if ev.filter_group == 'checkpoint')

    return _quiz_page(
        request,
        'attempt_detail',
        quiz=quiz,
        attempt=attempt,
        attempt_duration_display=format_duration_compact(attempt.total_duration_seconds),
        avg_seconds_per_q=(
            round(attempt.total_duration_seconds / attempt.total_questions, 1)
            if attempt.total_questions else 0
        ),
        answer_rows=answer_rows,
        proctor_events=proctor_events,
        snapshot_events=snapshot_events,
        violation_snapshot_count=violation_snapshot_count,
        movement_snapshot_count=movement_snapshot_count,
        checkpoint_snapshot_count=checkpoint_snapshot_count,
    )


@workspace(employee=True)
def proctor_snapshot_image(request, event_id):
    _require_quiz_admin(request.user)
    ev = get_object_or_404(QuizProctorEvent, pk=event_id)
    if not ev.snapshot:
        return HttpResponse(status=404)
    resp = HttpResponse(bytes(ev.snapshot), content_type=ev.snapshot_mime or 'image/jpeg')
    resp['Cache-Control'] = 'private, max-age=300'
    return resp


@workspace(employee=True)
def quiz_template_xlsx(request):
    _require_quiz_admin(request.user)
    resp = HttpResponse(
        build_xlsx_template(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = 'attachment; filename="vaani_quiz_questions_template.xlsx"'
    return resp


@workspace(employee=True)
def quiz_template_csv(request):
    _require_quiz_admin(request.user)
    resp = HttpResponse(build_csv_template(), content_type='text/csv; charset=utf-8')
    resp['Content-Disposition'] = 'attachment; filename="vaani_quiz_questions_template.csv"'
    return resp
