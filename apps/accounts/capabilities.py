"""Centralized capability helpers for dual-role employees (Caller & Counselor).

Allows a single employee account to have approved Caller and Counselor capabilities
simultaneously, while preserving the legacy User.role scalar and existing single-role
workflows.
"""
from django.conf import settings
from django.db.models import Q

FACE_VERIFICATION_EXEMPT_ROLES = {'ADMIN', 'SUPER_ADMIN', 'COUNSELOR'}

DEMO_CANONICAL_USERNAMES = frozenset({
    'demo_admin',
    'demo_manager',
    'demo_caller1',
    'demo_caller2',
    'demo_counselor1',
    'demo_employee1',
    'demo_it_lead',
    'demo_it_dev1',
    'demo_it_dev2',
    'demo_photo_caller',
})


def is_caller_capable(user):
    """Check if a user is authorized for Caller workflows (assigned leads, calls, dialer, follow-ups).

    True for:
    - Active users with primary role CALLER.
    - Active users with approved can_act_as_caller capability.
    False for:
    - Inactive users, registration-pending users, anonymous users, or users without caller capability.
    """
    if not user or not getattr(user, 'is_authenticated', False) or not getattr(user, 'is_active', False):
        return False
    if getattr(user, 'registration_pending', False):
        return False
    return getattr(user, 'role', None) == 'CALLER' or bool(getattr(user, 'can_act_as_caller', False))


def is_counselor_capable(user):
    """Check if a user is authorized for Counselor workflows (counselor workspace, notes, admission requests).

    True for:
    - Active users with primary role COUNSELOR.
    - Active users with approved can_act_as_counselor capability.
    False for:
    - Inactive users, registration-pending users, anonymous users, or users without counselor capability.
    """
    if not user or not getattr(user, 'is_authenticated', False) or not getattr(user, 'is_active', False):
        return False
    if getattr(user, 'registration_pending', False):
        return False
    return getattr(user, 'role', None) == 'COUNSELOR' or bool(getattr(user, 'can_act_as_counselor', False))


def is_dual_role(user):
    """Check if an employee possesses both Caller and Counselor capabilities."""
    return is_caller_capable(user) and is_counselor_capable(user)


def is_face_verification_exempt(user):
    """Check if an employee is exempt from daily face verification at login.

    Business Rule 2: Dual-role employees must complete daily face verification, like callers.
    Therefore, ANY user with Caller capability (primary role CALLER or approved can_act_as_caller)
    MUST complete daily face verification.
    Only pure Counselors, Admins, and Super Admins (without caller capability) are exempt.
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if (
        getattr(settings, 'DEMO_MODE', False)
        and getattr(user, 'is_active', False)
        and not getattr(user, 'registration_pending', False)
        and getattr(user, 'username', None) in DEMO_CANONICAL_USERNAMES
    ):
        return True
    if is_caller_capable(user):
        return False
    return getattr(user, 'role', None) in FACE_VERIFICATION_EXEMPT_ROLES


def eligible_callers_qs():
    """Return a queryset of active, approved users who have Caller capability."""
    from apps.accounts.models import User
    return User.objects.filter(
        Q(role=User.Role.CALLER) | Q(can_act_as_caller=True),
        is_active=True,
        registration_pending=False,
    )


def eligible_counselors_qs():
    """Return a queryset of active, approved users who have Counselor capability."""
    from apps.accounts.models import User
    return User.objects.filter(
        Q(role=User.Role.COUNSELOR) | Q(can_act_as_counselor=True),
        is_active=True,
        registration_pending=False,
    )


MANAGEMENT_ROLES = {'SUPER_ADMIN', 'ADMIN', 'MANAGER'}


def is_management_user(user):
    """Check if a user is an active, approved management user (SUPER_ADMIN, ADMIN, MANAGER).

    Management status is determined strictly by primary role and account validity,
    never by caller/counselor capability flags.
    """
    if not user or not getattr(user, 'is_authenticated', False) or not getattr(user, 'is_active', False):
        return False
    if getattr(user, 'registration_pending', False):
        return False
    return getattr(user, 'role', None) in MANAGEMENT_ROLES


def can_access_analytics_overview(user):
    """Check if a user is authorized to access the CRM Overview dashboard and analytics API.

    True for:
    - Active, approved management users (SUPER_ADMIN, ADMIN, MANAGER).
    - Active, approved caller-capable users (CALLER, or COUNSELOR/EMPLOYEE with can_act_as_caller=True).
    False for:
    - Anonymous, inactive, or registration-pending users.
    - Non-calling non-management roles (pure COUNSELOR, pure EMPLOYEE, IT, VIDEO_EDITOR, ACCOUNTANT).
    """
    return is_management_user(user) or is_caller_capable(user)


def can_access_calling_workspace(user):
    """Check if a user is authorized to access the CRM Calling Workspace (leads, calls, follow-ups, recordings).

    True for:
    - Active, approved management users (SUPER_ADMIN, ADMIN, MANAGER).
    - Active, approved caller-capable users (CALLER, or non-management users with can_act_as_caller=True).
    False for:
    - Anonymous, inactive, or registration-pending users.
    - Pure COUNSELOR (without can_act_as_caller=True), pure EMPLOYEE, IT, VIDEO_EDITOR, ACCOUNTANT.
    """
    return is_management_user(user) or is_caller_capable(user)


def can_access_lead_360_timeline(user):
    """Check if a user has role/capability eligibility for Lead 360° timeline endpoints.

    Object-level ownership (assigned_caller or active LeadCounselorAssignment) is enforced separately.
    """
    return is_management_user(user) or is_caller_capable(user) or is_counselor_capable(user)


def is_it_team_lead(user):
    """Check if a user is an active, approved IT employee designated as IT Team Lead.

    True ONLY for:
    - Authenticated, active, non-pending users whose primary role is IT and is_it_team_lead=True.
    False for all other roles or inactive/pending accounts.
    """
    if not user or not getattr(user, 'is_authenticated', False) or not getattr(user, 'is_active', False):
        return False
    if getattr(user, 'registration_pending', False):
        return False
    return getattr(user, 'role', None) == 'IT' and bool(getattr(user, 'is_it_team_lead', False))


def it_team_members_qs(user):
    """Return active, approved IT employees explicitly assigned under this IT Team Lead."""
    from apps.accounts.models import User
    if not is_it_team_lead(user):
        return User.objects.none()
    return (
        User.objects.filter(
            role=User.Role.IT,
            manager=user,
            is_active=True,
            registration_pending=False,
        )
        .exclude(pk=user.pk)
        .order_by('first_name', 'username')
    )


def can_assign_projects(user):
    """True for management (SUPER_ADMIN, ADMIN, MANAGER) and active IT Team Leads."""
    return is_management_user(user) or is_it_team_lead(user)


def assignable_project_employees_qs(user):
    """Return the queryset of active employees to whom `user` is permitted to assign projects."""
    from apps.accounts.models import User
    if is_management_user(user):
        return User.objects.filter(is_active=True, registration_pending=False).order_by('first_name', 'username')
    if is_it_team_lead(user):
        return it_team_members_qs(user)
    return User.objects.none()


def visible_projects_qs(user, queryset=None, *, include_created_by=False):
    """Return projects visible to `user` under strict department & team isolation.

    - Management sees all projects.
    - IT Team Lead sees their own projects AND projects of their assigned IT team members.
    - Other employees see only their own projects (plus created_by when requested by mobile/desktop APIs).
    """
    from apps.web.models import Project
    base = queryset if queryset is not None else Project.objects.all()
    if not user or not getattr(user, 'is_authenticated', False):
        return base.none()
    if is_management_user(user):
        return base
    if is_it_team_lead(user):
        own_q = Q(employee=user) | Q(created_by=user) if include_created_by else Q(employee=user)
        team_q = Q(employee__role='IT', employee__manager=user)
        return base.filter(own_q | team_q)
    if include_created_by:
        return base.filter(Q(employee=user) | Q(created_by=user))
    return base.filter(employee=user)


def can_manage_project(user, project):
    """Object-level check: can `user` manage (review, reopen, adjust due date, set status) `project`?

    - Management can manage all projects.
    - An IT Team Lead can manage projects assigned to their active IT team members ONLY
      (never their own projects, never non-IT projects, never unassigned IT employees).
    """
    if not user or not project:
        return False
    if is_management_user(user):
        return True
    if is_it_team_lead(user):
        assignee = getattr(project, 'employee', None)
        if not assignee or assignee.pk == user.pk:
            return False
        return (
            getattr(assignee, 'role', None) == 'IT'
            and getattr(assignee, 'manager_id', None) == user.pk
        )
    return False


def can_review_project_completion(user, project):
    """Object-level check for approving / requesting changes / rejecting project completion.

    Enforces separation of duties: no user except SUPER_ADMIN may review their own project.
    """
    if not can_manage_project(user, project):
        return False
    if getattr(project, 'employee_id', None) == getattr(user, 'pk', None):
        return getattr(user, 'role', None) == 'SUPER_ADMIN'
    return True


def can_review_due_date_request(user, project, ext_req):
    """Object-level check for approving / adjusting / rejecting a project due-date extension."""
    if not ext_req or not can_manage_project(user, project):
        return False
    if getattr(ext_req, 'requested_by_id', None) == getattr(user, 'pk', None):
        return getattr(user, 'role', None) == 'SUPER_ADMIN'
    return True



