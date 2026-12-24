"""DRF API views enabling phone-free Desktop Tracker work reports, projects, and early shift end requests."""

from datetime import datetime, timedelta
from decimal import Decimal
import logging
from typing import Dict, Any, Optional

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.api.employee_views import (
    process_employee_work_report,
    serialize_attendance_request,
)
from apps.accounts.models import User
from apps.activity.desktop_services import is_employee_pc_tracking_eligible
from apps.activity.models import WorkSession
from apps.web.models import (
    Attendance,
    AttendanceCorrectionRequest,
    AuditEvent,
    Project,
    WorkReport,
)
from apps.web.project_services import (
    attach_due_date_request_summaries,
    format_minutes_to_duration,
    request_project_due_date_extension,
    serialize_due_date_request,
)
from .desktop_auth import DesktopDeviceAuthentication, IsDesktopTrackingEligible

logger = logging.getLogger(__name__)

PROJECT_WORKER_ROLES = {User.Role.IT, User.Role.VIDEO_EDITOR}


def serialize_work_report(report: Optional[WorkReport]) -> Optional[Dict[str, Any]]:
    """Serializes a WorkReport record for desktop clients."""
    if report is None:
        return None
    entries = list(report.project_reports or [])
    total_mins = 0
    for item in entries:
        if isinstance(item, dict):
            try:
                total_mins += int(item.get("duration_minutes") or 0)
            except (TypeError, ValueError):
                pass
    return {
        "id": report.pk,
        "date": report.date.isoformat(),
        "notes": report.notes or "",
        "work_link": report.work_link or "",
        "work_links": list(report.all_work_links),
        "project_reports": entries,
        "has_photo": bool(report.photo),
        "entries_count": len(entries),
        "total_project_minutes": total_mins,
        "total_project_formatted": format_minutes_to_duration(total_mins) if total_mins > 0 else "0m",
        "updated_at": report.updated_at.isoformat() if report.updated_at else None,
    }


def serialize_desktop_project(project: Project) -> Dict[str, Any]:
    """Serializes a Project for desktop clients (consistent with mobile project payload)."""
    return {
        "id": project.id,
        "title": project.title,
        "description": project.description or "",
        "status": project.status,
        "status_display": project.get_status_display(),
        "priority": project.priority,
        "priority_display": project.get_priority_display(),
        "due_date": project.due_date.isoformat() if project.due_date else None,
        "self_created": bool(project.self_created),
        "created_at": project.created_at.isoformat() if project.created_at else None,
        "can_request_completion": bool(project.can_request_completion),
        "can_request_due_date_extension": bool(project.can_request_due_date_extension),
        "is_overdue": bool(project.is_overdue),
        "review_comments": project.review_comments or "",
        "completion_requested_at": (
            project.completion_requested_at.isoformat() if project.completion_requested_at else None
        ),
        "pending_due_date_request": serialize_due_date_request(
            getattr(project, "pending_due_date_request_obj", None)
        ),
        "latest_due_date_request": serialize_due_date_request(
            getattr(project, "latest_due_date_request_obj", None)
        ),
    }


class DesktopWorkReportView(APIView):
    """Fetches employee work report workspace and submits daily/project work reports from Desktop Tracker.

    GET  /api/v1/desktop-tracker/work-reports/
    POST /api/v1/desktop-tracker/work-reports/
    Header: X-Device-Token
    """

    authentication_classes = [DesktopDeviceAuthentication]
    permission_classes = [permissions.IsAuthenticated, IsDesktopTrackingEligible]

    def get(self, request):
        user = request.user
        if not is_employee_pc_tracking_eligible(user):
            return Response(
                {
                    "error": "INELIGIBLE_EMPLOYEE",
                    "message": f"Employee {user.username} is not eligible for PC activity tracking.",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        today = timezone.localdate()
        is_project_worker = user.role in PROJECT_WORKER_ROLES

        recent_qs = list(WorkReport.objects.filter(employee=user).order_by("-date")[:14])
        today_obj = next((r for r in recent_qs if r.date == today), None)

        projects_data = []
        if is_project_worker:
            projects_list = list(
                Project.objects.filter(Q(employee=user) | Q(created_by=user))
                .select_related("employee")
                .distinct()
                .order_by("status", "due_date", "-created_at")[:100]
            )
            attach_due_date_request_summaries(projects_list)
            projects_data = [serialize_desktop_project(p) for p in projects_list]

        att_requests = [
            serialize_attendance_request(r)
            for r in AttendanceCorrectionRequest.objects.filter(employee=user)
            .select_related("reviewed_by")
            .order_by("-created_at")[:15]
        ]

        from apps.accounts.capabilities import is_it_team_lead, it_team_members_qs
        it_lead_active = is_it_team_lead(user)
        it_team_members = (
            [
                {
                    "id": m.pk,
                    "username": m.username,
                    "name": m.get_full_name() or m.username,
                    "designation": m.designation or "",
                }
                for m in it_team_members_qs(user)
            ]
            if it_lead_active
            else []
        )

        return Response(
            {
                "date": today.isoformat(),
                "role": user.role,
                "role_label": "IT Team Lead" if it_lead_active else user.get_role_display(),
                "is_it_team_lead": it_lead_active,
                "it_team_members": it_team_members,
                "is_project_worker": is_project_worker,
                "today_report": serialize_work_report(today_obj),
                "recent_reports": [serialize_work_report(r) for r in recent_qs],
                "projects": projects_data,
                "work_report_projects": [
                    p for p in projects_data if p.get("status") != Project.Status.COMPLETED
                ],
                "attendance_requests": att_requests,
            },
            status=status.HTTP_200_OK,
        )

    @transaction.atomic
    def post(self, request):
        user = request.user
        if not is_employee_pc_tracking_eligible(user):
            return Response(
                {
                    "error": "INELIGIBLE_EMPLOYEE",
                    "message": f"Employee {user.username} is not eligible for PC activity tracking.",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        payload = dict(request.data or {})
        if not payload.get("date"):
            payload["date"] = timezone.localdate().isoformat()

        report, err_response = process_employee_work_report(user, payload, source_label="Desktop")
        if err_response is not None:
            return err_response

        return Response(
            {
                "id": report.pk,
                "date": report.date.isoformat(),
                "report": serialize_work_report(report),
                "message": "Work report saved successfully.",
            },
            status=status.HTTP_201_CREATED,
        )


class DesktopProjectCreateView(APIView):
    """Creates a self-created project directly from Desktop Tracker (IT & Video Editor workflows).

    POST /api/v1/desktop-tracker/projects/
    """

    authentication_classes = [DesktopDeviceAuthentication]
    permission_classes = [permissions.IsAuthenticated, IsDesktopTrackingEligible]

    @transaction.atomic
    def post(self, request):
        user = request.user
        if not is_employee_pc_tracking_eligible(user):
            return Response(
                {"error": "INELIGIBLE_EMPLOYEE", "message": f"Employee {user.username} is not eligible for PC activity tracking."},
                status=status.HTTP_403_FORBIDDEN,
            )

        class Input(serializers.Serializer):
            title = serializers.CharField(max_length=180)
            description = serializers.CharField(required=False, allow_blank=True, default="")
            due_date = serializers.DateField(required=False, allow_null=True)
            priority = serializers.ChoiceField(choices=Project.Priority.choices, default=Project.Priority.MEDIUM)

        data = Input(data=request.data or {})
        data.is_valid(raise_exception=True)
        v = data.validated_data

        project = Project.objects.create(
            title=v["title"].strip(),
            description=(v.get("description") or "").strip(),
            employee=user,
            created_by=user,
            assigned_by=user,
            due_date=v.get("due_date"),
            priority=v.get("priority", Project.Priority.MEDIUM),
            status=Project.Status.STARTED,
            self_created=True,
        )
        AuditEvent.objects.create(
            actor=user,
            category="PROJECT",
            description=f'Desktop self-created project #{project.pk} ("{project.title}") by {user.username}',
        )
        attach_due_date_request_summaries([project])
        return Response(serialize_desktop_project(project), status=status.HTTP_201_CREATED)


class DesktopProjectRequestCompletionView(APIView):
    """Requests completion review on an employee's project from Desktop Tracker.

    POST /api/v1/desktop-tracker/projects/<int:pk>/request-completion/
    """

    authentication_classes = [DesktopDeviceAuthentication]
    permission_classes = [permissions.IsAuthenticated, IsDesktopTrackingEligible]

    @transaction.atomic
    def post(self, request, pk: int):
        user = request.user
        if not is_employee_pc_tracking_eligible(user):
            return Response(
                {"error": "INELIGIBLE_EMPLOYEE", "message": f"Employee {user.username} is not eligible for PC activity tracking."},
                status=status.HTTP_403_FORBIDDEN,
            )

        project = get_object_or_404(
            Project.objects.select_for_update(),
            Q(employee=user) | Q(created_by=user),
            pk=pk,
        )
        try:
            project.request_completion(user)
            AuditEvent.objects.create(
                actor=user,
                category="PROJECT",
                description=f"Desktop employee {user.username} requested completion review for project #{project.pk}",
            )
            return Response(
                {
                    "id": project.pk,
                    "status": project.status,
                    "detail": "Completion review requested successfully.",
                },
                status=status.HTTP_200_OK,
            )
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except PermissionError as e:
            return Response({"detail": str(e)}, status=status.HTTP_403_FORBIDDEN)


class DesktopProjectDueDateRequestView(APIView):
    """Submits a due-date extension request for an active project from Desktop Tracker.

    POST /api/v1/desktop-tracker/projects/<int:pk>/due-date-requests/
    """

    authentication_classes = [DesktopDeviceAuthentication]
    permission_classes = [permissions.IsAuthenticated, IsDesktopTrackingEligible]

    def post(self, request, pk: int):
        user = request.user
        if not is_employee_pc_tracking_eligible(user):
            return Response(
                {"error": "INELIGIBLE_EMPLOYEE", "message": f"Employee {user.username} is not eligible for PC activity tracking."},
                status=status.HTTP_403_FORBIDDEN,
            )

        is_management = user.role in {"SUPER_ADMIN", "ADMIN", "MANAGER"}
        base_query = Project.objects.all() if is_management else Project.objects.filter(Q(employee=user) | Q(created_by=user))
        get_object_or_404(base_query, pk=pk)

        class Input(serializers.Serializer):
            requested_due_date = serializers.DateField()
            reason = serializers.CharField(max_length=500, allow_blank=False)

        data = Input(data=request.data or {})
        if not data.is_valid():
            msg = " ".join(
                str(err) for errs in data.errors.values() for err in (errs if isinstance(errs, list) else [errs])
            )
            return Response({"detail": msg or "Invalid due-date extension payload."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            ext_req = request_project_due_date_extension(
                project_id=pk,
                user=user,
                requested_due_date=data.validated_data["requested_due_date"],
                reason=data.validated_data["reason"],
            )
            return Response(
                {
                    "project_id": pk,
                    "request": serialize_due_date_request(ext_req),
                    "detail": "Due-date extension request submitted for admin review.",
                },
                status=status.HTTP_201_CREATED,
            )
        except PermissionError as e:
            return Response({"detail": str(e)}, status=status.HTTP_403_FORBIDDEN)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class DesktopEarlyEndRequestView(APIView):
    """Submits an EARLY_SHIFT_END (or LATE_ARRIVAL) request directly from Desktop Tracker.

    POST /api/v1/desktop-tracker/shift/early-end-request/
    Eliminates needing a mobile phone when ending a shift before the 8-hour net threshold.
    """

    authentication_classes = [DesktopDeviceAuthentication]
    permission_classes = [permissions.IsAuthenticated, IsDesktopTrackingEligible]

    @transaction.atomic
    def post(self, request):
        user = request.user
        if not is_employee_pc_tracking_eligible(user):
            return Response(
                {"error": "INELIGIBLE_EMPLOYEE", "message": f"Employee {user.username} is not eligible for PC activity tracking."},
                status=status.HTTP_403_FORBIDDEN,
            )

        data = request.data or {}
        today = timezone.localdate()

        raw_date = data.get("date") or today.isoformat()
        try:
            target_date = datetime.strptime(str(raw_date)[:10], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return Response({"detail": "Invalid date format (expected YYYY-MM-DD)."}, status=status.HTTP_400_BAD_REQUEST)

        if target_date < today - timedelta(days=30) or target_date > today + timedelta(days=7):
            return Response(
                {"detail": "Request date must be within the last 30 days or next 7 days."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        req_type = (data.get("request_type") or AttendanceCorrectionRequest.RequestType.EARLY_SHIFT_END).strip().upper()
        allowed_types = {
            AttendanceCorrectionRequest.RequestType.EARLY_SHIFT_END,
            AttendanceCorrectionRequest.RequestType.LATE_ARRIVAL,
        }
        if req_type not in allowed_types:
            return Response(
                {"detail": "Only EARLY_SHIFT_END and LATE_ARRIVAL requests are supported from desktop."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        reason = (data.get("reason") or "").strip()
        if len(reason) < 10:
            return Response({"detail": "Reason must be at least 10 characters long."}, status=status.HTTP_400_BAD_REQUEST)
        if len(reason) > 2000:
            return Response({"detail": "Reason cannot exceed 2000 characters."}, status=status.HTTP_400_BAD_REQUEST)

        existing_pending = AttendanceCorrectionRequest.objects.filter(
            employee=user,
            date=target_date,
            request_type=req_type,
            status=AttendanceCorrectionRequest.Status.PENDING,
        ).exists()
        if existing_pending:
            req_name = dict(AttendanceCorrectionRequest.RequestType.choices).get(req_type, req_type)
            return Response(
                {"detail": f"A pending {req_name} already exists for {target_date.isoformat()}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        session = None
        session_id = data.get("session_id")
        if session_id:
            session = WorkSession.objects.filter(id=session_id, user=user).first()
        if not session:
            session = (
                WorkSession.objects.filter(user=user, date=target_date, status__in=[WorkSession.Status.ACTIVE, WorkSession.Status.PAUSED])
                .order_by("-started_at")
                .first()
                or WorkSession.objects.filter(user=user, date=target_date).order_by("-started_at").first()
            )

        attendance = Attendance.objects.filter(employee=user, date=target_date).first()
        requested_net_hours = None
        raw_hours = data.get("requested_net_hours")
        if raw_hours not in (None, ""):
            try:
                requested_net_hours = Decimal(str(raw_hours))
                if requested_net_hours < 0 or requested_net_hours > Decimal("24.00"):
                    return Response({"detail": "requested_net_hours must be between 0 and 24."}, status=status.HTTP_400_BAD_REQUEST)
            except Exception:
                return Response({"detail": "Invalid requested_net_hours format."}, status=status.HTTP_400_BAD_REQUEST)

        correction = AttendanceCorrectionRequest.objects.create(
            employee=user,
            date=target_date,
            session=session,
            attendance=attendance,
            request_type=req_type,
            reason=reason,
            requested_net_hours=requested_net_hours,
            status=AttendanceCorrectionRequest.Status.PENDING,
        )

        AuditEvent.objects.create(
            actor=user,
            category="ATTENDANCE",
            description=f"Desktop submitted {correction.get_request_type_display()} for {correction.date} (#{correction.pk})",
        )

        return Response(
            {
                "request": serialize_attendance_request(correction),
                "detail": "Early shift end request submitted for admin approval.",
            },
            status=status.HTTP_201_CREATED,
        )
