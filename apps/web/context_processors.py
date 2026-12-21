from django.urls import reverse

from apps.accounts.models import User
from .forms import MANAGEMENT
from .models import AttendancePhotoRequest, LeaveRequest, Project, ProjectDueDateExtensionRequest


def employee_name(user):
    return user.get_full_name() or user.username


def _notification_icon_and_url(notif):
    """Maps an in-app Notification row to a clean icon + deep-link URL inside the CRM."""
    ntype = getattr(notif, 'type', '')
    data = notif.data if isinstance(notif.data, dict) else {}
    project_id = data.get('project_id')

    if ntype == 'PROJECT_DUE_DATE':
        if project_id:
            suffix = '#due-date-review' if data.get('extension_request_id') and not data.get('decision') else '#due-date-history'
            return '📅', reverse('web:project-detail', args=[project_id]) + suffix
        return '📅', reverse('web:projects')

    if ntype == 'PROJECT_COMPLETION':
        if project_id:
            suffix = '#review' if data.get('event') == 'REQUESTED' else ''
            return '⚡' if data.get('event') == 'REQUESTED' else '✅', reverse('web:project-detail', args=[project_id]) + suffix
        return '📁', reverse('web:projects')

    if ntype == 'PROJECT_ASSIGNED':
        if project_id:
            return '📁', reverse('web:project-detail', args=[project_id])
        return '📁', reverse('web:projects')

    if ntype == 'LEAVE_REQUEST':
        return '🗓', reverse('web:leaves')

    if ntype == 'NOTICE':
        return '📢', reverse('web:notices')

    if ntype == 'TEAM_CHAT':
        channel_id = data.get('channel_id')
        if channel_id:
            return '💬', reverse('web:chat-channel', args=[channel_id])
        return '💬', reverse('web:chat-home')

    if ntype == 'ATTENDANCE_CORRECTION':
        return '🕒', reverse('web:attendance-corrections')

    if ntype in {'ATTENDANCE_REMINDER', 'WORK_REPORT_REMINDER'}:
        return '📝', reverse('web:employee-home')

    if ntype in {'LEAD_ASSIGNED', 'PENDING_LEADS', 'COUNSELOR_LEAD_FORWARDED'}:
        lead_id = data.get('lead_id')
        if lead_id:
            return '🎯', reverse('web:lead-detail', args=[lead_id])
        return '🎯', reverse('web:leads')

    if ntype == 'FOLLOWUP_DUE':
        return '⏰', reverse('web:followups')

    if ntype == 'ADMISSION_REQUESTED':
        return '🎓', reverse('web:admission-requests')

    if ntype == 'QUIZ_ASSIGNED':
        return '🧠', reverse('quizzes:hub')

    return '🔔', reverse('web:employee-home')


def notifications(request):
    """Aggregates actionable alerts and unread in-app notifications into the
    topbar bell menu for Management, IT Team Leads, and all active employees."""
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return {}

    from apps.accounts.capabilities import is_it_team_lead, is_management_user
    from apps.notifications.models import Notification

    items = []
    is_mgmt = is_management_user(user)
    is_lead = is_it_team_lead(user)

    live_due_project_ids = {}
    live_completion_project_ids = {}

    if is_mgmt:
        leave_url = reverse('web:leaves') + '?status=PENDING'
        for leave in (LeaveRequest.objects.filter(status=LeaveRequest.Status.PENDING)
                      .select_related('employee').order_by('-created_at')[:20]):
            items.append({
                'icon': '🗓',
                'title': f'{employee_name(leave.employee)} requested leave',
                'detail': f'{leave.start_date:%d %b} – {leave.end_date:%d %b}',
                'url': leave_url,
                'created_at': leave.created_at,
                'tag': 'Leave',
                'urgent': False,
            })

        # Photo review (enrollment/signup) and account activation are restricted to
        # ADMIN/SUPER_ADMIN elsewhere (see photo_views.queue, employees()) — match
        # that here so MANAGERs don't see a notification they'd hit a 403 clicking into.
        if user.role in {'ADMIN', 'SUPER_ADMIN'}:
            photo_url = reverse('web:photo-attendance')
            for req in (AttendancePhotoRequest.objects.filter(action='ENROLL', status='PENDING')
                        .select_related('employee').defer('photo').order_by('-created_at')[:20]):
                is_signup = req.employee.registration_pending
                items.append({
                    'icon': '🆕' if is_signup else '📷',
                    'title': f'{employee_name(req.employee)} {"signed up" if is_signup else "submitted an enrollment photo"}',
                    'detail': 'Awaiting photo approval',
                    'url': photo_url,
                    'created_at': req.created_at,
                    'tag': 'Photo',
                    'urgent': False,
                })

            accounts_url = reverse('web:employees') + '?status=inactive'
            account_requests = User.objects.filter(is_active=False).exclude(pk=user.pk)
            if user.role != 'SUPER_ADMIN':
                account_requests = account_requests.exclude(role__in=['SUPER_ADMIN', 'ADMIN'])
            for account in account_requests.order_by('-date_joined')[:20]:
                items.append({
                    'icon': '👤',
                    'title': f'{employee_name(account)} needs an account review',
                    'detail': 'New signup or deactivated account awaiting activation',
                    'url': accounts_url,
                    'created_at': account.date_joined,
                    'tag': 'Account',
                    'urgent': False,
                })

        # Open Caller Workload Alerts (for all MANAGEMENT roles)
        from apps.leads.models import CallerWorkloadAlert
        from apps.accounts.capabilities import eligible_callers_qs
        for alert in (CallerWorkloadAlert.objects.filter(
                          status=CallerWorkloadAlert.Status.OPEN,
                          caller__in=eligible_callers_qs(),
                      ).select_related('caller').order_by('pending_count', '-created_at')[:20]):
            c = alert.caller
            items.append({
                'icon': '⚠️',
                'title': f'{employee_name(c)} has only {alert.pending_count} pending lead{"s" if alert.pending_count != 1 else ""}',
                'detail': f'Target: {alert.target_count} · Consider assigning {alert.suggested_count} more',
                'url': reverse('web:caller-detail', args=[c.pk]),
                'created_at': alert.created_at,
                'tag': 'Leads',
                'urgent': True,
            })

    # Live actionable Project Completion Reviews & Due-Date Extension Requests
    # for both Management (org-wide) and IT Team Leads (their assigned IT team)
    if is_mgmt or is_lead:
        pending_completion_qs = Project.objects.filter(
            status=Project.Status.PENDING_REVIEW,
        ).select_related('employee')
        pending_ext_qs = ProjectDueDateExtensionRequest.objects.filter(
            status=ProjectDueDateExtensionRequest.Status.PENDING,
        ).select_related('project', 'requested_by')

        if is_lead and not is_mgmt:
            pending_completion_qs = pending_completion_qs.filter(
                employee__role=User.Role.IT,
                employee__manager=user,
            ).exclude(employee=user)
            pending_ext_qs = pending_ext_qs.filter(
                project__employee__role=User.Role.IT,
                project__employee__manager=user,
            ).exclude(requested_by=user)
        elif user.role != User.Role.SUPER_ADMIN:
            pending_completion_qs = pending_completion_qs.exclude(employee=user)
            pending_ext_qs = pending_ext_qs.exclude(requested_by=user)

        for proj in pending_completion_qs.order_by('-completion_requested_at', '-updated_at')[:15]:
            entry = {
                'icon': '⚡',
                'title': f'Approve completion: {proj.title}',
                'detail': f'{employee_name(proj.employee)} requested completion review',
                'url': reverse('web:project-detail', args=[proj.pk]) + '#review',
                'created_at': proj.completion_requested_at or proj.updated_at,
                'tag': 'Review',
                'urgent': True,
                'notif_id': None,
            }
            live_completion_project_ids[proj.pk] = entry
            items.append(entry)

        for req in pending_ext_qs.order_by('-created_at')[:15]:
            entry = {
                'icon': '📅',
                'title': f'Due-date extension: {req.project.title}',
                'detail': f'{employee_name(req.requested_by)} requested → {req.requested_due_date:%d %b %Y}',
                'url': reverse('web:project-detail', args=[req.project_id]) + '#due-date-review',
                'created_at': req.created_at,
                'tag': 'Due Date',
                'urgent': True,
                'notif_id': None,
            }
            live_due_project_ids[req.project_id] = entry
            items.append(entry)

    # Personal unread in-app Notifications (for IT Team Leads, employees, AND management)
    unread_qs = Notification.objects.filter(recipient=user, is_read=False).order_by('-created_at', '-id')
    unread_inapp_count = unread_qs.count()
    for notif in unread_qs[:20]:
        data = notif.data if isinstance(notif.data, dict) else {}
        pid = data.get('project_id')
        if notif.type == Notification.Type.PROJECT_DUE_DATE and pid in live_due_project_ids and not data.get('decision'):
            live_due_project_ids[pid]['notif_id'] = notif.pk
            continue
        if notif.type == Notification.Type.PROJECT_COMPLETION and pid in live_completion_project_ids and data.get('event') == 'REQUESTED':
            live_completion_project_ids[pid]['notif_id'] = notif.pk
            continue

        icon, url = _notification_icon_and_url(notif)
        items.append({
            'icon': icon,
            'title': notif.title,
            'detail': notif.body,
            'url': url,
            'created_at': notif.created_at,
            'tag': 'Update',
            'urgent': notif.type in {
                Notification.Type.PROJECT_DUE_DATE,
                Notification.Type.PROJECT_COMPLETION,
                Notification.Type.PROJECT_ASSIGNED,
            },
            'notif_id': notif.pk,
        })

    items.sort(key=lambda item: item['created_at'], reverse=True)

    return {
        'show_notifications': True,
        'header_notifications': items[:30],
        'header_notifications_count': len(items),
        'unread_inapp_notifications_count': unread_inapp_count,
    }


def user_shift(request):
    """Provides current shift state and policy information for the authenticated user."""
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return {}

    from apps.activity.models import WorkSession
    from apps.activity.policy_services import is_employee_geofence_enforced
    from apps.web.models import Attendance
    from django.utils import timezone

    now = timezone.now()
    today = timezone.localdate(now)

    active_session = (
        WorkSession.objects.filter(
            user=user,
            status__in=[WorkSession.Status.ACTIVE, WorkSession.Status.PAUSED],
        )
        .prefetch_related('segments__category', 'breaks__reason_config')
        .first()
    )

    last_completed = None
    if not active_session:
        last_completed = (
            WorkSession.objects.filter(
                user=user,
                date=today,
                status=WorkSession.Status.COMPLETED,
            )
            .order_by('-ended_at')
            .first()
        )

    today_attendance = Attendance.objects.filter(employee=user, date=today).first()

    return {
        'user_active_shift': active_session,
        'user_completed_shift': last_completed,
        'user_today_attendance': today_attendance,
        'user_geofence_enforced': is_employee_geofence_enforced(user),
        'user_shift_workflow_enabled': getattr(user, 'shift_workflow_enabled', False),
    }


def seo_context(request):
    """Provides clean query-free canonical URLs plus DEMO_MODE banner/flag context on every page."""
    from django.conf import settings
    demo_mode = bool(getattr(settings, 'DEMO_MODE', False))
    user = getattr(request, 'user', None)
    demo_ctx = {
        'DEMO_MODE': demo_mode,
        'is_demo_mode': demo_mode,
        'demo_banner_text': getattr(settings, 'DEMO_BANNER_TEXT', 'VAANI DEMO ENVIRONMENT — Fictional sample data only.'),
        'demo_banner_subtext': getattr(settings, 'DEMO_BANNER_SUBTEXT', 'Evaluation environment with synthetic records.'),
        'user_is_authenticated': bool(user and getattr(user, 'is_authenticated', False)),
        'desktop_tracker_enabled': bool(getattr(settings, 'DESKTOP_TRACKER_ENABLED', True)),
    }
    try:
        scheme = 'https' if request.is_secure() else request.scheme
        host = request.get_host()
        base = f'{scheme}://{host}'
        path = request.path or '/'
        return {
            'canonical_base': base,
            'default_canonical_url': f'{base}{path}',
            **demo_ctx,
        }
    except Exception:
        return {
            'canonical_base': '',
            'default_canonical_url': '',
            **demo_ctx,
        }
