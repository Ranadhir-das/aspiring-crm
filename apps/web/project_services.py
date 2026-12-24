import hashlib
import re
from datetime import date
from typing import Any, Dict, List, Optional, Tuple
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .models import AuditEvent, Project, ProjectDueDateExtensionRequest, ProjectWorkReport, WorkReport

MANAGEMENT_ROLES = {'SUPER_ADMIN', 'ADMIN', 'MANAGER'}


def _safe_audit_description(text: str) -> str:
    max_len = AuditEvent._meta.get_field('description').max_length or 500
    if len(text) <= max_len:
        return text
    return text[: max_len - 3].rstrip() + '...'


def parse_duration_to_minutes(value: Any) -> int:
    """
    Parses various duration formats into integer minutes strictly and predictably.

    Supported valid formats:
      - 90 (integer minutes)
      - "90" / "90 mins" / "90m" / "45 minutes"
      - "1h 30m" / "2 hours 15 mins"
      - "2.5 hours" / "2.5h" / "4 hours"

    Strict API contract:
      - Bare numeric floats without explicit unit (e.g. 2.5) are rejected as ambiguous.
      - Zero, negative, malformed strings, and excessive durations (>1440 minutes / 24h)
        are rejected with ValidationError.
    """
    if value is None:
        raise ValidationError({'duration': 'Duration is required.'})

    if isinstance(value, bool):
        raise ValidationError({'duration': 'Invalid duration type.'})

    # 1. Bare integer minutes
    if isinstance(value, int):
        if value <= 0:
            raise ValidationError({'duration': 'Duration must be greater than zero.'})
        if value > 1440:
            raise ValidationError({'duration': 'Duration cannot exceed 1440 minutes (24 hours).'})
        return value

    # 2. Bare numeric float without units is ambiguous per API contract
    if isinstance(value, float):
        raise ValidationError({'duration': f"Ambiguous numeric float '{value}'. Please specify units (e.g. '{value} hours') or pass integer 'duration_minutes'."})

    s = str(value).strip().lower()
    if not s:
        raise ValidationError({'duration': 'Duration cannot be empty.'})

    # Reject negative upfront
    if s.startswith('-') or '-' in s:
        raise ValidationError({'duration': 'Duration cannot be negative.'})

    # Plain integer string (e.g. "90", "120")
    if s.isdigit():
        mins = int(s)
        if mins <= 0:
            raise ValidationError({'duration': 'Duration must be greater than zero.'})
        if mins > 1440:
            raise ValidationError({'duration': 'Duration cannot exceed 1440 minutes (24 hours).'})
        return mins

    # Plain decimal string without units (e.g. "2.5")
    try:
        float(s)
        raise ValidationError({'duration': f"Ambiguous duration '{value}' without units. Please specify units (e.g. '{value} hours') or pass integer 'duration_minutes'."})
    except ValueError:
        pass

    # Match hours and minutes with regex
    hour_match = re.search(r'(\d+(?:\.\d+)?)\s*(?:h|hr|hrs|hour|hours)(?![a-z])', s)
    min_match = re.search(r'(\d+(?:\.\d+)?)\s*(?:m|min|mins|minute|minutes)(?![a-z])', s)

    if not hour_match and not min_match:
        raise ValidationError({'duration': f"Invalid duration format: '{value}'. Valid formats include: '90 mins', '1h 30m', '2.5 hours', or integer duration_minutes."})

    total_minutes = 0.0
    if hour_match:
        try:
            h = float(hour_match.group(1))
            total_minutes += h * 60.0
        except (ValueError, OverflowError):
            raise ValidationError({'duration': 'Invalid number in hours specification.'})

    if min_match:
        try:
            m = float(min_match.group(1))
            total_minutes += m
        except (ValueError, OverflowError):
            raise ValidationError({'duration': 'Invalid number in minutes specification.'})

    mins = int(round(total_minutes))
    if mins <= 0:
        raise ValidationError({'duration': 'Duration must be greater than zero.'})
    if mins > 1440:
        raise ValidationError({'duration': 'Duration cannot exceed 1440 minutes (24 hours).'})

    return mins


def format_minutes_to_duration(minutes: int) -> str:
    """Formats integer minutes into a readable duration string, e.g. '2h 30m' or '45m'."""
    if not minutes or minutes <= 0:
        return "0m"
    h = minutes // 60
    m = minutes % 60
    if h > 0 and m > 0:
        return f"{h}h {m}m"
    elif h > 0:
        return f"{h}h"
    return f"{m}m"


def merge_project_reports_json(existing_list: List[Dict[str, Any]], incoming_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Safely merges incoming project report items into existing ones for the same day.

    Idempotency & Work Session Preservation:
      - If an item provides an 'entry_id' or 'client_entry_id':
        - If matched, verifies payload. If identical, preserves it without duplicating.
        - If conflicting data with the same ID, raises ValidationError.
      - If no entry_id is present (legacy submissions):
        - Preserves distinct legacy submissions without guessing or merging based on hash.
        - Every distinct legacy item is preserved.
    """
    if not existing_list:
        return list(incoming_list)
    if not incoming_list:
        return list(existing_list)

    merged = [dict(item) for item in existing_list]

    for incoming in incoming_list:
        inc_id = incoming.get("entry_id") or incoming.get("client_entry_id")

        if inc_id:
            inc_id_str = str(inc_id).strip()
            match_idx = -1
            for idx, existing in enumerate(merged):
                ext_id = existing.get("entry_id") or existing.get("client_entry_id")
                if ext_id and str(ext_id).strip() == inc_id_str:
                    match_idx = idx
                    break

            if match_idx >= 0:
                ext_item = merged[match_idx]
                # Check for conflict in payload
                ext_pid = str(ext_item.get("project_id", ""))
                inc_pid = str(incoming.get("project_id", ""))
                ext_pname = str(ext_item.get("project_name", "")).strip().lower()
                inc_pname = str(incoming.get("project_name", "")).strip().lower()
                ext_dur = str(ext_item.get("duration", "")).strip().lower()
                inc_dur = str(incoming.get("duration", "")).strip().lower()
                ext_notes = str(ext_item.get("notes", "")).strip().lower()
                inc_notes = str(incoming.get("notes", "")).strip().lower()

                conflict = False
                if ext_pid and inc_pid and ext_pid != inc_pid:
                    conflict = True
                elif ext_pname and inc_pname and ext_pname != inc_pname:
                    conflict = True
                elif ext_dur != inc_dur:
                    conflict = True
                elif ext_notes != inc_notes:
                    conflict = True

                if conflict:
                    raise ValidationError({
                        'client_entry_id': f"Idempotency conflict: Work entry '{inc_id}' already exists with different data."
                    })
                # Identical payload retry: already in merged, no change needed
            else:
                merged.append(dict(incoming))
        else:
            # Legacy submissions without entry_id: preserve as distinct entries
            merged.append(dict(incoming))

    return merged


def sync_project_work_report(
    employee: Any,
    work_date: date,
    entry_data: Dict[str, Any],
    daily_report: Optional[WorkReport] = None,
) -> Optional[ProjectWorkReport]:
    """
    Finds or creates a relational ProjectWorkReport record for an individual project work entry.
    Supports multiple distinct work entries for the same project on the same day using idempotency keys.
    Validates employee access and synchronizes project lifecycle status safely.
    """
    MANAGEMENT_ROLES = {"SUPER_ADMIN", "ADMIN", "MANAGER"}
    user_role = getattr(employee, "role", "")
    is_management = user_role in MANAGEMENT_ROLES

    project = None
    project_id = entry_data.get("project_id")
    project_name = str(entry_data.get("project_name", "")).strip()

    # 1. Resolve project by explicit ID
    if project_id:
        try:
            target_proj = Project.objects.get(pk=int(project_id))
            # Verify employee isolation
            if target_proj.employee_id != employee.pk and getattr(target_proj, "created_by_id", None) != employee.pk and not is_management:
                raise PermissionError(f"Employee {employee.username} is not permitted to report on project #{project_id}.")
            if target_proj.status == Project.Status.COMPLETED:
                raise ValidationError({
                    "project_id": f'Project "{target_proj.title}" is already completed and cannot be selected for new work reports.'
                })
            project = target_proj
        except Project.DoesNotExist:
            raise ValidationError({"project_id": f"Project #{project_id} does not exist."})
    elif project_name:
        # 2. Try unambiguous match by name for this employee (never auto-link to already-completed projects)
        accessible_projects = Project.objects.filter(
            Q(employee=employee) | Q(created_by=employee),
            title__iexact=project_name,
        ).exclude(status=Project.Status.COMPLETED)
        if accessible_projects.count() == 1:
            project = accessible_projects.first()

    if not project:
        # Entry remains in legacy JSON without breaking or auto-generating ambiguous projects
        return None

    # Parse and validate duration
    duration_mins = entry_data.get("duration_minutes")
    if duration_mins is None:
        duration_mins = parse_duration_to_minutes(entry_data.get("duration"))

    description = entry_data.get("notes") or entry_data.get("description") or f"Work on {project.title}"
    ref_link = entry_data.get("reference_link") or entry_data.get("work_link") or ""

    # Status mapping
    raw_status = str(entry_data.get("status", "")).strip()
    status_map = {
        "completed": ProjectWorkReport.Status.APPROVED if is_management else ProjectWorkReport.Status.SUBMITTED,
        "in progress": ProjectWorkReport.Status.SUBMITTED,
        "pending": ProjectWorkReport.Status.SUBMITTED,
        "draft": ProjectWorkReport.Status.DRAFT,
        "submitted": ProjectWorkReport.Status.SUBMITTED,
        "approved": ProjectWorkReport.Status.APPROVED,
        "needs_correction": ProjectWorkReport.Status.NEEDS_CORRECTION,
    }
    report_status = status_map.get(raw_status.lower(), ProjectWorkReport.Status.SUBMITTED)

    photo_bytes = None
    if "photo" in entry_data and entry_data["photo"]:
        photo_val = entry_data["photo"]
        if isinstance(photo_val, bytes):
            photo_bytes = photo_val
        elif isinstance(photo_val, str) and len(photo_val) > 0:
            import base64
            clean_b64 = photo_val.split(",", 1)[-1]
            try:
                photo_bytes = base64.b64decode(clean_b64)
            except Exception:
                photo_bytes = None

    # Client-provided idempotency identifier (UUID). Legacy submissions leave this as None.
    client_entry_id = entry_data.get("entry_id") or entry_data.get("client_entry_id") or None
    if client_entry_id:
        client_entry_id = str(client_entry_id).strip()

    if client_entry_id:
        existing_report = ProjectWorkReport.objects.filter(employee=employee, client_entry_id=client_entry_id).first()
        if existing_report:
            # Check for conflict: Does the payload match the existing record?
            is_identical = (
                existing_report.project_id == project.pk and
                existing_report.work_date == work_date and
                existing_report.duration_minutes == duration_mins and
                existing_report.description.strip() == description.strip() and
                existing_report.reference_link == ref_link
            )
            if not is_identical:
                raise ValidationError({
                    'client_entry_id': (
                        f"Idempotency conflict: Work entry '{client_entry_id}' already exists with different data. "
                        f"Reusing an idempotency key with conflicting payload is prohibited."
                    )
                })
            # Identical retry: return existing record without duplicate creation
            _sync_project_lifecycle_on_work(project, raw_status, employee, is_management)
            return existing_report

    # Create new entry (distinct row created for new UUID or for legacy submission without ID)
    try:
        with transaction.atomic():
            work_report = ProjectWorkReport.objects.create(
                project=project,
                employee=employee,
                client_entry_id=client_entry_id,
                daily_report=daily_report,
                work_date=work_date,
                duration_minutes=duration_mins,
                description=description,
                status=report_status,
                reference_link=ref_link,
                photo=photo_bytes,
                legacy_raw_entry=entry_data,
            )
    except IntegrityError:
        # Gracefully handle concurrent duplicate insertion on unique (employee, client_entry_id)
        if client_entry_id:
            existing_report = ProjectWorkReport.objects.get(employee=employee, client_entry_id=client_entry_id)
            is_identical = (
                existing_report.project_id == project.pk and
                existing_report.work_date == work_date and
                existing_report.duration_minutes == duration_mins and
                existing_report.description.strip() == description.strip() and
                existing_report.reference_link == ref_link
            )
            if not is_identical:
                raise ValidationError({
                    'client_entry_id': (
                        f"Idempotency conflict: Work entry '{client_entry_id}' already exists with different data."
                    )
                })
            work_report = existing_report
        else:
            raise

    # Project lifecycle synchronization
    _sync_project_lifecycle_on_work(project, raw_status, employee, is_management)

    return work_report


def models_existing_photo(project: Project, employee: Any, work_date: date) -> Optional[bytes]:
    """Helper to retain existing photo on update if not replaced."""
    existing = ProjectWorkReport.objects.filter(project=project, employee=employee, work_date=work_date).first()
    return existing.photo if existing else None


def _sync_project_lifecycle_on_work(project: Project, reported_status: str, employee: Any, is_management: bool = False) -> None:
    """
    Safely progresses project status based on reported progress.
    Adheres strictly to the rule: Work-report completion entries cannot directly approve completion
    for any role (ordinary employee, Manager, Admin, or Super Admin). Formal approval must
    remain exclusively within the dedicated review workflow.
    """
    norm = reported_status.strip().upper()

    # If project is currently ASSIGNED, first report moves it to STARTED or IN_PROGRESS
    if project.status == Project.Status.ASSIGNED:
        project.status = Project.Status.STARTED if norm == "STARTED" else Project.Status.IN_PROGRESS
        project.save(update_fields=["status", "updated_at"])

    # If work is reported as completed:
    if norm in {"COMPLETED", "COMPLETE"}:
        # Work-report completion requests review rather than directly approving completion,
        # for all submitting roles (including Manager, Admin, and Super Admin).
        if project.can_request_completion:
            try:
                project.request_completion(employee)
            except ValueError as e:
                raise ValidationError({'status': str(e)})
            except PermissionError:
                raise
        elif project.status in {Project.Status.PENDING_REVIEW, Project.Status.COMPLETED}:
            # Already pending review or completed, preserve lifecycle state
            pass
        else:
            # Ineligible project status (e.g. ON_HOLD, CANCELLED)
            raise ValidationError({
                'status': f"Cannot request completion for project #{project.pk} currently in '{project.get_status_display()}' status."
            })


def serialize_due_date_request(req: Optional[ProjectDueDateExtensionRequest]) -> Optional[Dict[str, Any]]:
    if not req:
        return None
    requested_by_name = (
        (req.requested_by.get_full_name() or req.requested_by.username)
        if req.requested_by_id and getattr(req, 'requested_by', None)
        else ''
    )
    reviewed_by_name = (
        (req.reviewed_by.get_full_name() or req.reviewed_by.username)
        if req.reviewed_by_id and getattr(req, 'reviewed_by', None)
        else None
    )
    return {
        'id': req.pk,
        'project_id': req.project_id,
        'requested_by_id': req.requested_by_id,
        'requested_by_name': requested_by_name,
        'current_due_date': req.current_due_date.isoformat() if req.current_due_date else None,
        'requested_due_date': req.requested_due_date.isoformat() if req.requested_due_date else None,
        'approved_due_date': req.approved_due_date.isoformat() if req.approved_due_date else None,
        'reason': req.reason or '',
        'status': req.status,
        'status_display': req.get_status_display(),
        'reviewed_by_name': reviewed_by_name,
        'reviewed_at': req.reviewed_at.isoformat() if req.reviewed_at else None,
        'review_note': req.review_note or '',
        'created_at': req.created_at.isoformat() if req.created_at else None,
        'was_adjusted': req.was_adjusted,
    }


def attach_due_date_request_summaries(projects_list: List[Project]) -> List[Project]:
    """
    Efficiently attaches `pending_due_date_request_obj` and `latest_due_date_request_obj`
    onto each Project instance in a single query (zero N+1 queries).
    """
    project_ids = [p.pk for p in projects_list if p.pk]
    pending_map: Dict[int, ProjectDueDateExtensionRequest] = {}
    latest_map: Dict[int, ProjectDueDateExtensionRequest] = {}
    if project_ids:
        reqs = (
            ProjectDueDateExtensionRequest.objects.filter(project_id__in=project_ids)
            .select_related('requested_by', 'reviewed_by')
            .order_by('-created_at', '-id')
        )
        for req in reqs:
            if req.project_id not in latest_map:
                latest_map[req.project_id] = req
            if req.status == ProjectDueDateExtensionRequest.Status.PENDING and req.project_id not in pending_map:
                pending_map[req.project_id] = req
    for p in projects_list:
        p.pending_due_date_request_obj = pending_map.get(p.pk)
        p.latest_due_date_request_obj = latest_map.get(p.pk)
    return projects_list


def parse_iso_date_strict(raw_value: Any, field_label: str = 'Date') -> date:
    if isinstance(raw_value, date) and not hasattr(raw_value, 'hour'):
        return raw_value
    text = str(raw_value or '').strip()
    if not text:
        raise ValueError(f"{field_label} is required.")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{field_label} must be a valid YYYY-MM-DD date.")


@transaction.atomic
def request_project_due_date_extension(
    *,
    project_id: int,
    user: Any,
    requested_due_date: Any,
    reason: str,
) -> ProjectDueDateExtensionRequest:
    """
    Creates a due-date extension request for an active project.
    Enforces ownership, active status, date monotonicity, non-empty reason,
    and single pending request per project under row-level locking.
    """
    project = Project.objects.select_for_update().select_related('employee').get(pk=project_id)
    from apps.accounts.capabilities import can_manage_project
    if user.pk not in {project.employee_id, project.created_by_id} and not can_manage_project(user, project):
        raise PermissionError("You do not have permission to request a due-date extension for this project.")

    if not project.can_request_due_date_extension:
        raise ValueError(
            f"Cannot request a due-date extension for a project in '{project.get_status_display()}' status."
        )

    target_date = parse_iso_date_strict(requested_due_date, 'Requested due date')
    today = timezone.localdate()
    if target_date < today:
        raise ValueError("Requested due date cannot be in the past.")
    if project.due_date and target_date <= project.due_date:
        raise ValueError(
            f"Requested due date must be later than the current due date ({project.due_date.isoformat()})."
        )

    clean_reason = (reason or '').strip()
    if not clean_reason:
        raise ValueError("Please provide a reason for requesting the due-date extension.")
    if len(clean_reason) > 500:
        raise ValueError("Reason cannot exceed 500 characters.")

    if ProjectDueDateExtensionRequest.objects.filter(
        project=project,
        status=ProjectDueDateExtensionRequest.Status.PENDING,
    ).exists():
        raise ValueError(
            "A due-date extension request is already pending for this project. Cancel it first to submit a new date."
        )

    try:
        ext_req = ProjectDueDateExtensionRequest.objects.create(
            project=project,
            requested_by=user,
            current_due_date=project.due_date,
            requested_due_date=target_date,
            reason=clean_reason,
            status=ProjectDueDateExtensionRequest.Status.PENDING,
        )
    except IntegrityError:
        raise ValueError(
            "A due-date extension request is already pending for this project. Cancel it first to submit a new date."
        )

    old_label = project.due_date.isoformat() if project.due_date else 'Unset'
    AuditEvent.objects.create(
        actor=user,
        category='PROJECT',
        description=_safe_audit_description(
            f'Employee {user.username} requested due-date extension for project #{project.pk} '
            f'({old_label} -> {target_date.isoformat()}): "{clean_reason}"'
        ),
    )

    from apps.notifications.services import notify_admins_about_project_due_date_request

    req_pk = ext_req.pk

    def _notify():
        fresh = ProjectDueDateExtensionRequest.objects.select_related('project', 'requested_by').filter(pk=req_pk).first()
        if fresh:
            notify_admins_about_project_due_date_request(fresh)

    transaction.on_commit(_notify)
    return ext_req


@transaction.atomic
def cancel_project_due_date_extension(
    *,
    project_id: int,
    request_id: int,
    user: Any,
) -> ProjectDueDateExtensionRequest:
    project = Project.objects.select_for_update().select_related('employee').get(pk=project_id)
    ext_req = ProjectDueDateExtensionRequest.objects.select_for_update().get(pk=request_id, project=project)
    from apps.accounts.capabilities import can_manage_project
    if ext_req.requested_by_id != user.pk and not can_manage_project(user, project):
        raise PermissionError("Only the requester, management, or assigned IT Team Lead can cancel this due-date extension request.")
    if ext_req.status != ProjectDueDateExtensionRequest.Status.PENDING:
        raise ValueError("Only pending due-date extension requests can be cancelled.")

    ext_req.status = ProjectDueDateExtensionRequest.Status.CANCELLED
    ext_req.save(update_fields=['status', 'updated_at'])

    AuditEvent.objects.create(
        actor=user,
        category='PROJECT',
        description=_safe_audit_description(
            f'{user.username} cancelled due-date extension request #{ext_req.pk} '
            f'(requested {ext_req.requested_due_date.isoformat()}) for project #{project.pk}'
        ),
    )
    return ext_req


@transaction.atomic
def review_project_due_date_extension(
    *,
    project_id: int,
    request_id: int,
    reviewer: Any,
    action: str,
    approved_due_date: Any = None,
    review_note: str = '',
) -> Tuple[Project, ProjectDueDateExtensionRequest]:
    """
    Management review for a pending due-date extension request.
    Supports:
      - APPROVE (uses requested_due_date by default, or optional admin-adjusted approved_due_date)
      - REJECT (requires a review_note explaining why)
    """
    from apps.accounts.capabilities import can_manage_project, is_it_team_lead, is_management_user
    role = getattr(reviewer, 'role', None)
    if not (is_management_user(reviewer) or is_it_team_lead(reviewer)):
        raise PermissionError("Only management or an assigned IT Team Lead can review due-date extension requests.")

    project = Project.objects.select_for_update().select_related('employee').get(pk=project_id)
    ext_req = ProjectDueDateExtensionRequest.objects.select_for_update().get(pk=request_id, project=project)

    if reviewer.pk == ext_req.requested_by_id and role != 'SUPER_ADMIN':
        raise PermissionError("Employees cannot review their own due-date extension request.")

    if not can_manage_project(reviewer, project):
        raise PermissionError("You can only review due-date extension requests for your assigned IT team members.")

    actor_label = 'IT Team Lead' if is_it_team_lead(reviewer) else 'Management'

    if ext_req.status != ProjectDueDateExtensionRequest.Status.PENDING:
        raise ValueError(f"This extension request is already {ext_req.get_status_display().lower()}.")

    if not project.can_request_due_date_extension:
        raise ValueError(
            f"Cannot review a due-date extension while project is in '{project.get_status_display()}' status."
        )

    norm_action = (action or '').strip().upper()
    clean_note = (review_note or '').strip()
    if len(clean_note) > 500:
        raise ValueError("Review note cannot exceed 500 characters.")

    previous_due_date = project.due_date
    old_label = previous_due_date.isoformat() if previous_due_date else 'Unset'

    if norm_action == 'APPROVE':
        final_date = (
            parse_iso_date_strict(approved_due_date, 'Approved due date')
            if approved_due_date not in (None, '')
            else ext_req.requested_due_date
        )
        project.due_date = final_date
        project.save(update_fields=['due_date', 'updated_at'])

        ext_req.status = ProjectDueDateExtensionRequest.Status.APPROVED
        ext_req.approved_due_date = final_date
        ext_req.reviewed_by = reviewer
        ext_req.reviewed_at = timezone.now()
        ext_req.review_note = clean_note
        ext_req.save(
            update_fields=[
                'status',
                'approved_due_date',
                'reviewed_by',
                'reviewed_at',
                'review_note',
                'updated_at',
            ]
        )

        adjusted = final_date != ext_req.requested_due_date
        verb = 'approved with adjusted due date' if adjusted else 'approved due-date extension'
        note_part = f': "{clean_note}"' if clean_note else ''
        AuditEvent.objects.create(
            actor=reviewer,
            category='PROJECT',
            description=_safe_audit_description(
                f'{actor_label} {reviewer.username} {verb} for project #{project.pk} '
                f'({old_label} -> {final_date.isoformat()}, requested {ext_req.requested_due_date.isoformat()}){note_part}'
            ),
        )

        decision_label = 'Adjusted & Approved' if adjusted else 'Extension Approved'
        notify_new_date = final_date

    elif norm_action == 'REJECT':
        if not clean_note:
            raise ValueError("A review note is required when rejecting a due-date extension request.")
        ext_req.status = ProjectDueDateExtensionRequest.Status.REJECTED
        ext_req.reviewed_by = reviewer
        ext_req.reviewed_at = timezone.now()
        ext_req.review_note = clean_note
        ext_req.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'review_note', 'updated_at'])

        AuditEvent.objects.create(
            actor=reviewer,
            category='PROJECT',
            description=_safe_audit_description(
                f'{actor_label} {reviewer.username} rejected due-date extension for project #{project.pk} '
                f'(requested {ext_req.requested_due_date.isoformat()}): "{clean_note}"'
            ),
        )

        decision_label = 'Extension Rejected'
        notify_new_date = previous_due_date
    else:
        raise ValueError("Invalid action. Must be APPROVE or REJECT.")

    from apps.notifications.services import notify_employee_about_project_due_date_update

    proj_pk = project.pk
    ext_pk = ext_req.pk
    reviewer_pk = reviewer.pk

    def _notify():
        from apps.accounts.models import User

        fresh_proj = Project.objects.select_related('employee').filter(pk=proj_pk).first()
        actor_obj = User.objects.filter(pk=reviewer_pk).first()
        if fresh_proj:
            notify_employee_about_project_due_date_update(
                fresh_proj,
                decision_label=decision_label,
                new_due_date=notify_new_date,
                previous_due_date=previous_due_date,
                note=clean_note,
                actor=actor_obj,
                extension_request_id=ext_pk,
            )

    transaction.on_commit(_notify)
    return project, ext_req


@transaction.atomic
def adjust_project_due_date(
    *,
    project_id: int,
    manager: Any,
    new_due_date: Any,
    reason: str = '',
) -> Tuple[Project, Optional[ProjectDueDateExtensionRequest]]:
    """
    Allows management to directly adjust a project's due date (extend, shorten, or set)
    at any time on active projects. If a pending extension request exists on the project,
    it is automatically resolved with the admin's adjusted due date so state stays consistent.
    """
    from apps.accounts.capabilities import can_manage_project, is_it_team_lead, is_management_user
    role = getattr(manager, 'role', None)
    if not (is_management_user(manager) or is_it_team_lead(manager)):
        raise PermissionError("Only management or an assigned IT Team Lead can adjust project due dates.")

    project = Project.objects.select_for_update().select_related('employee').get(pk=project_id)
    if not can_manage_project(manager, project):
        raise PermissionError("You can only adjust due dates for your assigned IT team members' projects.")
    actor_label = 'IT Team Lead' if is_it_team_lead(manager) else 'Management'
    if project.status == Project.Status.CANCELLED:
        raise ValueError("Cannot adjust the due date of a cancelled project.")
    if project.status == Project.Status.COMPLETED:
        raise ValueError("Completed projects must be reopened before adjusting the due date.")

    target_date = parse_iso_date_strict(new_due_date, 'New due date')
    if project.due_date == target_date:
        raise ValueError("The selected due date is already the current due date.")

    clean_reason = (reason or '').strip()
    if len(clean_reason) > 500:
        raise ValueError("Adjustment note cannot exceed 500 characters.")

    previous_due_date = project.due_date
    old_label = previous_due_date.isoformat() if previous_due_date else 'Unset'

    project.due_date = target_date
    project.save(update_fields=['due_date', 'updated_at'])

    resolved_pending = (
        ProjectDueDateExtensionRequest.objects.select_for_update()
        .filter(project=project, status=ProjectDueDateExtensionRequest.Status.PENDING)
        .first()
    )
    if resolved_pending:
        if resolved_pending.requested_by_id == manager.pk and role != 'SUPER_ADMIN':
            raise PermissionError("Employees cannot self-approve their own due-date extension request.")
        resolved_pending.status = ProjectDueDateExtensionRequest.Status.APPROVED
        resolved_pending.approved_due_date = target_date
        resolved_pending.reviewed_by = manager
        resolved_pending.reviewed_at = timezone.now()
        resolved_pending.review_note = (
            clean_reason or f"Due date adjusted directly to {target_date.isoformat()} by {manager.username}."
        )
        resolved_pending.save(
            update_fields=[
                'status',
                'approved_due_date',
                'reviewed_by',
                'reviewed_at',
                'review_note',
                'updated_at',
            ]
        )

    reason_part = f': "{clean_reason}"' if clean_reason else ''
    AuditEvent.objects.create(
        actor=manager,
        category='PROJECT',
        description=_safe_audit_description(
            f'{actor_label} {manager.username} adjusted due date for project #{project.pk} '
            f'({old_label} -> {target_date.isoformat()}){reason_part}'
        ),
    )

    from apps.notifications.services import notify_employee_about_project_due_date_update

    proj_pk = project.pk
    mgr_pk = manager.pk
    resolved_pk = resolved_pending.pk if resolved_pending else None

    def _notify():
        from apps.accounts.models import User

        fresh_proj = Project.objects.select_related('employee').filter(pk=proj_pk).first()
        actor_obj = User.objects.filter(pk=mgr_pk).first()
        if fresh_proj:
            notify_employee_about_project_due_date_update(
                fresh_proj,
                decision_label='Adjusted',
                new_due_date=target_date,
                previous_due_date=previous_due_date,
                note=clean_reason,
                actor=actor_obj,
                extension_request_id=resolved_pk,
            )

    transaction.on_commit(_notify)
    return project, resolved_pending
