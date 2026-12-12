from apps.accounts.push_notifications import (
    send_expo_push_notification,
    send_push_to_user,
    notify_caller_about_assigned_leads,
    notify_callers_about_new_website_lead,
    check_push_receipts,
)

__all__ = [
    'create_notification',
    'send_expo_push_notification',
    'send_push_to_user',
    'notify_caller_about_assigned_leads',
    'notify_callers_about_new_website_lead',
    'notify_admins_about_leave_request',
    'notify_admins_about_pending_leads',
    'notify_admins_about_pending_lead',
    'notify_admins_about_attendance_correction',
    'notify_admins_about_project_due_date_request',
    'notify_employee_about_project_due_date_update',
    'check_push_receipts',
]


def create_notification(recipient, notification_type, title, body, data):
    """Persist one event; callers invoke this only after assignment commit."""
    from .models import Notification
    if notification_type not in Notification.Type.values:
        raise ValueError('Unsupported notification type.')
    return Notification.objects.create(
        recipient=recipient, type=notification_type, title=title, body=body, data=data,
    )


def notify_admins_about_leave_request(leave):
    """
    Notifies active administrators and managers about an employee leave request.
    Dispatches both in-app notification records and native Expo push notifications.
    """
    from apps.accounts.models import User
    from .models import Notification
    admin_qs = User.objects.filter(
        role__in=[User.Role.ADMIN, User.Role.SUPER_ADMIN, User.Role.MANAGER],
        is_active=True,
    ).exclude(pk=leave.employee_id)

    employee_name = leave.employee.get_full_name() or leave.employee.username
    start_str = leave.start_date.strftime('%d %b') if hasattr(leave.start_date, 'strftime') else str(leave.start_date)
    end_str = leave.end_date.strftime('%d %b %Y') if hasattr(leave.end_date, 'strftime') else str(leave.end_date)
    title = f"Leave Request: {employee_name}"
    reason_snippet = (leave.reason or '').strip()[:120]
    body = f"{start_str} - {end_str}: {reason_snippet}" if reason_snippet else f"{start_str} - {end_str}"
    data = {
        'type': Notification.Type.LEAVE_REQUEST,
        'leave_id': leave.pk,
        'employee_id': leave.employee_id,
        'employee_name': employee_name,
    }

    for admin in admin_qs:
        create_notification(
            recipient=admin,
            notification_type=Notification.Type.LEAVE_REQUEST,
            title=title,
            body=body,
            data=data,
        )
        send_push_to_user(
            user=admin,
            title=title,
            body=body,
            data=data,
        )


def notify_admins_about_pending_leads(count, sample_title="Pending Leads Alert"):
    """
    Alerts active administrators and managers when there are unassigned or pending leads.
    """
    from apps.accounts.models import User
    from .models import Notification
    if count <= 0:
        return

    admin_qs = User.objects.filter(
        role__in=[User.Role.ADMIN, User.Role.SUPER_ADMIN, User.Role.MANAGER],
        is_active=True,
    )
    title = sample_title
    body = f"{count} lead{'s' if count != 1 else ''} pending assignment or action."
    data = {
        'type': Notification.Type.PENDING_LEADS,
        'count': count,
    }

    for admin in admin_qs:
        create_notification(
            recipient=admin,
            notification_type=Notification.Type.PENDING_LEADS,
            title=title,
            body=body,
            data=data,
        )
        send_push_to_user(
            user=admin,
            title=title,
            body=body,
            data=data,
        )


def notify_admins_about_pending_lead(lead):
    """
    Alerts active administrators and managers when a single lead arrives unassigned.
    """
    from apps.accounts.models import User
    from .models import Notification

    admin_qs = User.objects.filter(
        role__in=[User.Role.ADMIN, User.Role.SUPER_ADMIN, User.Role.MANAGER],
        is_active=True,
    )
    lead_name = (getattr(lead, 'name', '') or '').strip() or 'New Lead'
    service_name = (lead.service_type.name if getattr(lead, 'service_type', None) else getattr(lead, 'service', '') or '').strip()
    title = f"Pending Lead: {lead_name}"
    body = f"{service_name + ' • ' if service_name else ''}Unassigned lead requires action."
    data = {
        'type': Notification.Type.PENDING_LEADS,
        'lead_id': lead.pk,
    }

    for admin in admin_qs:
        create_notification(
            recipient=admin,
            notification_type=Notification.Type.PENDING_LEADS,
            title=title,
            body=body,
            data=data,
        )
        send_push_to_user(
            user=admin,
            title=title,
            body=body,
            data=data,
        )


def notify_admins_about_attendance_correction(correction):
    """
    Notifies active administrators and managers about an employee attendance correction request.
    Dispatches in-app notification records and native Expo push notifications.
    """
    from apps.accounts.models import User
    from .models import Notification

    admin_qs = User.objects.filter(
        role__in=[User.Role.ADMIN, User.Role.SUPER_ADMIN, User.Role.MANAGER],
        is_active=True,
    ).exclude(pk=correction.employee_id)

    employee_name = correction.employee.get_full_name() or correction.employee.username
    d_str = correction.date.strftime('%d %b %Y') if hasattr(correction.date, 'strftime') else str(correction.date)
    req_type_disp = correction.get_request_type_display() if hasattr(correction, 'get_request_type_display') else correction.request_type
    title = f"Attendance Correction: {employee_name}"
    reason_snippet = (correction.reason or '').strip()[:100]
    body = f"{req_type_disp} on {d_str}: {reason_snippet}" if reason_snippet else f"{req_type_disp} on {d_str}"
    data = {
        'type': Notification.Type.ATTENDANCE_CORRECTION,
        'correction_id': correction.pk,
        'employee_id': correction.employee_id,
        'employee_name': employee_name,
    }

    for admin in admin_qs:
        create_notification(
            recipient=admin,
            notification_type=Notification.Type.ATTENDANCE_CORRECTION,
            title=title,
            body=body,
            data=data,
        )
        send_push_to_user(
            user=admin,
            title=title,
            body=body,
            data=data,
        )


def notify_admins_about_project_due_date_request(extension_request):
    """
    Notifies active administrators, managers, and (for IT employees) their assigned
    IT Team Lead when an employee requests a project due-date extension.
    """
    from apps.accounts.models import User
    from apps.accounts.capabilities import is_it_team_lead
    from .models import Notification

    admin_qs = User.objects.filter(
        role__in=[User.Role.ADMIN, User.Role.SUPER_ADMIN, User.Role.MANAGER],
        is_active=True,
    ).exclude(pk=extension_request.requested_by_id)

    recipients_by_id = {u.pk: u for u in admin_qs}

    # Also notify the employee's assigned IT Team Lead (if applicable)
    proj_emp = getattr(extension_request.project, 'employee', None)
    if proj_emp and getattr(proj_emp, 'role', None) == User.Role.IT and getattr(proj_emp, 'manager_id', None):
        lead = User.objects.filter(pk=proj_emp.manager_id, is_active=True).first()
        if lead and is_it_team_lead(lead) and lead.pk != extension_request.requested_by_id:
            recipients_by_id[lead.pk] = lead

    employee_name = extension_request.requested_by.get_full_name() or extension_request.requested_by.username
    req_date = (
        extension_request.requested_due_date.strftime('%d %b %Y')
        if hasattr(extension_request.requested_due_date, 'strftime')
        else str(extension_request.requested_due_date)
    )
    title = f"Due Date Extension: {extension_request.project.title[:60]}"
    reason_snippet = (extension_request.reason or '').strip()[:100]
    body = f"{employee_name} requested extension to {req_date}"
    if reason_snippet:
        body = f"{body}: {reason_snippet}"
    data = {
        'type': Notification.Type.PROJECT_DUE_DATE,
        'project_id': extension_request.project_id,
        'extension_request_id': extension_request.pk,
        'employee_id': extension_request.requested_by_id,
        'employee_name': employee_name,
        'requested_due_date': extension_request.requested_due_date.isoformat(),
    }

    for recipient in recipients_by_id.values():
        create_notification(
            recipient=recipient,
            notification_type=Notification.Type.PROJECT_DUE_DATE,
            title=title,
            body=body,
            data=data,
        )
        send_push_to_user(
            user=recipient,
            title=title,
            body=body,
            data=data,
        )


def notify_employee_about_project_assigned(project, *, assigned_by=None):
    """
    Notifies an employee when a project is assigned to them by Management or their IT Team Lead.
    """
    from .models import Notification

    recipient = getattr(project, 'employee', None)
    if not recipient or not recipient.is_active:
        return
    if assigned_by and assigned_by.pk == recipient.pk:
        return

    assigner_name = (
        (assigned_by.get_full_name() or assigned_by.username)
        if assigned_by
        else 'Management'
    )
    due_str = (
        project.due_date.strftime('%d %b %Y')
        if getattr(project, 'due_date', None) and hasattr(project.due_date, 'strftime')
        else ''
    )
    title = f"New Project Assigned: {project.title[:60]}"
    body = f"{assigner_name} assigned you \"{project.title}\""
    if due_str:
        body = f"{body} (Due {due_str})"
    body = f"{body} · Priority: {project.get_priority_display()}."

    data = {
        'type': Notification.Type.PROJECT_ASSIGNED,
        'project_id': project.pk,
        'assigned_by_id': assigned_by.pk if assigned_by else None,
        'assigned_by_name': assigner_name,
        'due_date': project.due_date.isoformat() if project.due_date else None,
        'priority': project.priority,
    }

    create_notification(
        recipient=recipient,
        notification_type=Notification.Type.PROJECT_ASSIGNED,
        title=title,
        body=body,
        data=data,
    )
    send_push_to_user(
        user=recipient,
        title=title,
        body=body,
        data=data,
    )


def notify_employee_about_project_due_date_update(
    project,
    *,
    decision_label,
    new_due_date=None,
    previous_due_date=None,
    note='',
    actor=None,
    extension_request_id=None,
):
    """
    Notifies the assigned employee when management approves/rejects a due-date
    extension request or directly adjusts a project's due date.
    """
    from .models import Notification

    recipient = project.employee
    if not recipient or not recipient.is_active:
        return
    if actor and actor.pk == recipient.pk:
        return

    new_str = new_due_date.strftime('%d %b %Y') if hasattr(new_due_date, 'strftime') else (str(new_due_date) if new_due_date else '')
    title = f"Project Due Date {decision_label}: {project.title[:55]}"
    parts = []
    if new_str:
        parts.append(f"Due date is now {new_str}.")
    clean_note = (note or '').strip()[:120]
    if clean_note:
        parts.append(clean_note)
    body = " ".join(parts) or f"Due date update for {project.title}."

    data = {
        'type': Notification.Type.PROJECT_DUE_DATE,
        'project_id': project.pk,
        'decision': decision_label,
        'new_due_date': new_due_date.isoformat() if hasattr(new_due_date, 'isoformat') else None,
        'previous_due_date': previous_due_date.isoformat() if hasattr(previous_due_date, 'isoformat') else None,
        'extension_request_id': extension_request_id,
    }

    create_notification(
        recipient=recipient,
        notification_type=Notification.Type.PROJECT_DUE_DATE,
        title=title,
        body=body,
        data=data,
    )
    send_push_to_user(
        user=recipient,
        title=title,
        body=body,
        data=data,
    )


def notify_project_completion_requested(project, *, requested_by=None):
    """
    Notifies active Management (SUPER_ADMIN, ADMIN, MANAGER) AND the assigned
    IT Team Lead (when the project belongs to an IT team member) whenever an
    employee submits a project for completion review.
    """
    from apps.accounts.capabilities import is_it_team_lead
    from apps.accounts.models import User
    from .models import Notification

    requester = requested_by or project.employee
    requester_name = (
        (requester.get_full_name() or requester.username)
        if requester
        else 'An employee'
    )
    title = f"Completion Review: {project.title[:58]}"
    body = f'{requester_name} requested completion approval for "{project.title}".'

    data = {
        'type': Notification.Type.PROJECT_COMPLETION,
        'event': 'REQUESTED',
        'project_id': project.pk,
        'requester_id': requester.pk if requester else None,
        'requester_name': requester_name,
    }

    recipients = {}
    mgmt_qs = User.objects.filter(
        role__in=[User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.MANAGER],
        is_active=True,
    )
    if requester:
        mgmt_qs = mgmt_qs.exclude(pk=requester.pk)
    for mgr in mgmt_qs:
        recipients[mgr.pk] = mgr

    emp = getattr(project, 'employee', None)
    emp_manager = getattr(emp, 'manager', None) if emp else None
    if (
        emp
        and getattr(emp, 'role', None) == User.Role.IT
        and emp_manager
        and emp_manager.is_active
        and is_it_team_lead(emp_manager)
        and (not requester or emp_manager.pk != requester.pk)
    ):
        recipients[emp_manager.pk] = emp_manager

    for recipient in recipients.values():
        create_notification(
            recipient=recipient,
            notification_type=Notification.Type.PROJECT_COMPLETION,
            title=title,
            body=body,
            data=data,
        )
        send_push_to_user(
            user=recipient,
            title=title,
            body=body,
            data=data,
        )


def notify_employee_about_project_review(project, *, action, comments='', reviewer=None):
    """
    Notifies the assigned employee when Management or their IT Team Lead
    approves, requests changes on, rejects completion of, or reopens a project.
    """
    from apps.accounts.capabilities import is_it_team_lead
    from .models import Notification

    recipient = project.employee
    if not recipient or not recipient.is_active:
        return
    if reviewer and reviewer.pk == recipient.pk:
        return

    norm_action = (action or '').strip().upper()
    reviewer_name = (
        (reviewer.get_full_name() or reviewer.username)
        if reviewer
        else 'Management'
    )
    if reviewer and is_it_team_lead(reviewer):
        reviewer_label = f"{reviewer_name} (IT Team Lead)"
    else:
        reviewer_label = reviewer_name

    label_map = {
        'APPROVE': ('Project Approved', f'{reviewer_label} approved "{project.title}" as Completed.'),
        'NEEDS_CHANGES': ('Revisions Requested', f'{reviewer_label} requested changes on "{project.title}".'),
        'REJECT': ('Completion Returned', f'{reviewer_label} returned "{project.title}" to In Progress.'),
        'REOPENED': ('Project Reopened', f'{reviewer_label} reopened "{project.title}" for further work.'),
    }
    heading, default_body = label_map.get(
        norm_action,
        ('Project Review Update', f'{reviewer_label} updated "{project.title}".'),
    )
    title = f"{heading}: {project.title[:54]}"
    clean_comments = (comments or '').strip()[:140]
    body = f"{default_body} Note: {clean_comments}" if clean_comments else default_body

    data = {
        'type': Notification.Type.PROJECT_COMPLETION,
        'event': norm_action,
        'project_id': project.pk,
        'reviewer_id': reviewer.pk if reviewer else None,
        'reviewer_name': reviewer_name,
    }

    create_notification(
        recipient=recipient,
        notification_type=Notification.Type.PROJECT_COMPLETION,
        title=title,
        body=body,
        data=data,
    )
    send_push_to_user(
        user=recipient,
        title=title,
        body=body,
        data=data,
    )
