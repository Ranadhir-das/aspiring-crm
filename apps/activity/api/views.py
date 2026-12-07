"""
Mobile API views for employee work session and activity tracking.
All endpoints require VerifiedSessionAuthentication and IsAuthenticated.
"""
from datetime import datetime, timedelta
import zoneinfo

from django.db import models, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.api.authentication import VerifiedSessionAuthentication
from apps.accounts.models import User
from apps.activity.models import (
    ActivityBreak,
    ActivityCategory,
    BreakReasonConfig,
    WorkActivitySegment,
    WorkSession,
)
from apps.activity.services import (
    ActivityError,
    ActiveSessionAlreadyExistsError,
    InvalidActivityDataError,
    InvalidSessionStateError,
    NoActiveSessionError,
    NoDefaultCategoryConfiguredError,
    UnauthorizedActivityActionError,
    end_work_session,
    pause_work_session,
    recover_overdue_sessions_for_user,
    resume_work_session,
    start_work_session,
    switch_activity_category,
)
from apps.performance.models import PointsEntry
from apps.web.models import Attendance

from .serializers import (
    ActivityCategorySerializer,
    BreakReasonConfigSerializer,
    EndActivitySerializer,
    PauseActivitySerializer,
    ResumeActivitySerializer,
    StartActivitySerializer,
    SwitchActivitySerializer,
)


KOLKATA_TZ = zoneinfo.ZoneInfo("Asia/Kolkata")


def serialize_current_session(session: WorkSession | None, now: datetime) -> dict:
    """
    Serializes active/paused WorkSession with dynamically computed gross, break,
    and net durations relative to authoritative server 'now'.
    """
    if not session:
        return {
            "has_active_session": False,
            "session": None,
            "current_segment": None,
            "current_break": None,
        }

    t_end = session.ended_at or now
    elapsed_gross_seconds = max(0, int((t_end - session.started_at).total_seconds()))

    total_break_seconds = 0
    for b in session.breaks.all():
        b_end = b.ended_at or now
        total_break_seconds += max(0, int((b_end - b.started_at).total_seconds()))

    elapsed_net_seconds = max(0, elapsed_gross_seconds - total_break_seconds)

    # Current segment (only when ACTIVE)
    current_segment_data = None
    if session.status == WorkSession.Status.ACTIVE:
        open_seg = session.segments.filter(ended_at__isnull=True).select_related("category").first()
        if open_seg:
            seg_elapsed = max(0, int((now - open_seg.started_at).total_seconds()))
            current_segment_data = {
                "id": open_seg.id,
                "category": {
                    "id": open_seg.category.id,
                    "name": open_seg.category.name,
                    "slug": open_seg.category.slug,
                    "icon_key": open_seg.category.icon_key,
                    "color_hex": open_seg.category.color_hex,
                },
                "started_at": open_seg.started_at.isoformat(),
                "elapsed_seconds": seg_elapsed,
                "note": open_seg.note,
            }

    # Current break (only when PAUSED)
    current_break_data = None
    if session.status == WorkSession.Status.PAUSED:
        open_break = session.breaks.filter(ended_at__isnull=True).select_related("reason_config").first()
        if open_break:
            break_elapsed = max(0, int((now - open_break.started_at).total_seconds()))
            threshold_mins = open_break.warning_threshold_minutes_snapshot
            warning_exceeded = (break_elapsed > threshold_mins * 60)
            current_break_data = {
                "id": open_break.id,
                "reason": {
                    "id": open_break.reason_config.id,
                    "name": open_break.reason_config.name,
                    "code": open_break.reason_config.code,
                },
                "started_at": open_break.started_at.isoformat(),
                "elapsed_seconds": break_elapsed,
                "warning_threshold_minutes": threshold_mins,
                "warning_exceeded": warning_exceeded,
                "note": open_break.admin_closure_note,
            }

    return {
        "has_active_session": True,
        "session": {
            "id": session.id,
            "date": session.date.isoformat(),
            "status": session.status,
            "started_at": session.started_at.isoformat(),
            "elapsed_gross_seconds": elapsed_gross_seconds,
            "total_break_seconds": total_break_seconds,
            "elapsed_net_seconds": elapsed_net_seconds,
        },
        "current_segment": current_segment_data,
        "current_break": current_break_data,
    }


class BaseActivityView(APIView):
    authentication_classes = [VerifiedSessionAuthentication]
    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, NoActiveSessionError):
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        if isinstance(exc, (InvalidSessionStateError, ActiveSessionAlreadyExistsError)):
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        if isinstance(exc, UnauthorizedActivityActionError):
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        if isinstance(exc, (InvalidActivityDataError, NoDefaultCategoryConfiguredError)):
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return super().handle_exception(exc)


class CurrentActivityView(BaseActivityView):
    """
    GET /api/v1/mobile/activity/current/
    Returns active or paused session state, open segment or break, and computed durations.
    """
    def get(self, request):
        now = timezone.now()
        recover_overdue_sessions_for_user(request.user, now=now)
        session = WorkSession.objects.filter(
            user=request.user,
            status__in=[WorkSession.Status.ACTIVE, WorkSession.Status.PAUSED],
        ).prefetch_related("segments__category", "breaks__reason_config").first()

        data = serialize_current_session(session, now)
        if session:
            try:
                from apps.notifications.attendance_reminders import (
                    WORK_REPORT_REMINDER_NET_SECONDS,
                    check_and_send_work_report_reminder_for_user,
                )
                session_net = (data.get("session") or {}).get("elapsed_net_seconds") or 0
                if session_net >= WORK_REPORT_REMINDER_NET_SECONDS or WorkSession.objects.filter(
                    user=request.user, date=timezone.localdate(now)
                ).count() > 1:
                    check_and_send_work_report_reminder_for_user(request.user, now=now)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Work report reminder check failed in CurrentActivityView")
        return Response(data)


class ActivityCategoriesView(BaseActivityView):
    """
    GET /api/v1/mobile/activity/categories/
    Returns active categories and active break reasons ordered by sort_order.
    """
    def get(self, request):
        categories = ActivityCategory.objects.filter(is_active=True).order_by("sort_order", "name")
        break_reasons = BreakReasonConfig.objects.filter(is_active=True).order_by("sort_order", "name")

        return Response({
            "categories": ActivityCategorySerializer(categories, many=True).data,
            "break_reasons": BreakReasonConfigSerializer(break_reasons, many=True).data,
        })


class StartActivityView(BaseActivityView):
    """
    POST /api/v1/mobile/activity/start/
    Explicitly starts a new WorkSession for the authenticated user.
    When location enforcement is enabled for the employee, requires valid GPS reading
    within an authorized office location.
    """
    def post(self, request):
        serializer = StartActivitySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        now = timezone.now()
        recover_overdue_sessions_for_user(request.user, now=now)

        # Check if an active or paused session already exists
        existing = WorkSession.objects.filter(
            user=request.user,
            status__in=[WorkSession.Status.ACTIVE, WorkSession.Status.PAUSED],
        ).first()
        if existing:
            return Response(
                {"detail": f"User already has an active or paused work session (id={existing.id})."},
                status=status.HTTP_409_CONFLICT,
            )

        category = None
        if data.get("category_id"):
            category = ActivityCategory.objects.filter(id=data["category_id"], is_active=True).first()
            if not category:
                return Response({"detail": "Invalid or inactive target category."}, status=status.HTTP_400_BAD_REQUEST)

        # Geofence enforcement when enabled for this employee
        from apps.activity.policy_services import (
            ProtectedAction,
            PolicyValidationError,
            evaluate_protected_action,
            get_active_policy_exception,
            parse_and_validate_gps_reading,
            is_employee_geofence_enforced,
        )
        from apps.activity.models import PolicyException

        if is_employee_geofence_enforced(request.user):
            lat = data.get("latitude")
            lon = data.get("longitude")
            acc = data.get("accuracy")
            rec_str = (data.get("recorded_at") or data.get("timestamp") or "").strip() or None
            is_mock = data.get("is_mocked", False)

            if lat is None or lon is None:
                return Response({
                    "detail": "A fresh, verified GPS reading is required to start your shift.",
                    "code": "MISSING_GPS_READING",
                }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

            try:
                gps_reading = parse_and_validate_gps_reading(
                    latitude=lat,
                    longitude=lon,
                    accuracy=acc if acc is not None else 999.0,
                    recorded_at=rec_str,
                    is_mocked=is_mock,
                    now=now,
                )
            except PolicyValidationError as pve:
                if not get_active_policy_exception(request.user, PolicyException.RuleType.START_SHIFT_GEOFENCE, at_time=now):
                    return Response({
                        "detail": pve.message,
                        "code": pve.code,
                        **getattr(pve, "extra", {}),
                    }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
                gps_reading = None

            res = evaluate_protected_action(
                user=request.user,
                action=ProtectedAction.START_SHIFT,
                gps_reading=gps_reading,
                now=now,
            )
            if not res.permitted:
                return Response({
                    "detail": res.error_message,
                    "code": res.error_code,
                    "distance_meters": getattr(res.geofence_result, "distance_meters", None),
                }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        # Retrieve or create today's attendance record with real shift start time
        attendance, _ = Attendance.objects.get_or_create(
            employee=request.user,
            date=timezone.localdate(now),
            defaults={"checked_in": now, "status": "PRESENT", "login_remark": data.get("note", "")},
        )
        if attendance.checked_in is None:
            attendance.checked_in = now
            attendance.save(update_fields=["checked_in"])

        # Link open CallerSession if unlinked
        from apps.accounts.models import CallerSession
        CallerSession.objects.filter(caller=request.user, logged_out_at__isnull=True, attendance__isnull=True).update(attendance=attendance)

        session = start_work_session(
            user=request.user,
            attendance=attendance,
            category=category,
            started_at=now,
            note=data.get("note", ""),
        )

        return Response(serialize_current_session(session, now), status=status.HTTP_201_CREATED)


class PauseActivityView(BaseActivityView):
    """
    POST /api/v1/mobile/activity/pause/
    Pauses an active work session for a configured break reason.
    """
    def post(self, request):
        serializer = PauseActivitySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        now = timezone.now()
        recover_overdue_sessions_for_user(request.user, now=now)

        # Find active session
        session = WorkSession.objects.filter(
            user=request.user,
            status=WorkSession.Status.ACTIVE,
        ).first()
        if not session:
            # Check if paused already to give 409
            if WorkSession.objects.filter(user=request.user, status=WorkSession.Status.PAUSED).exists():
                return Response({"detail": "Session is already paused on break."}, status=status.HTTP_409_CONFLICT)
            return Response({"detail": "No active work session to pause."}, status=status.HTTP_404_NOT_FOUND)

        # Lookup break reason
        break_reason = BreakReasonConfig.objects.filter(id=data["break_reason_id"], is_active=True).first()
        if not break_reason:
            return Response({"detail": "Invalid or inactive break reason."}, status=status.HTTP_400_BAD_REQUEST)

        session, break_obj = pause_work_session(
            session_id=session.id,
            user=request.user,
            break_reason_config=break_reason,
            started_at=now,
            note=data.get("note", ""),
        )

        session.refresh_from_db()
        return Response(serialize_current_session(session, now))


class ResumeActivityView(BaseActivityView):
    """
    POST /api/v1/mobile/activity/resume/
    Resumes work from a paused break.
    """
    def post(self, request):
        serializer = ResumeActivitySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        now = timezone.now()
        recover_overdue_sessions_for_user(request.user, now=now)

        session = WorkSession.objects.filter(
            user=request.user,
            status=WorkSession.Status.PAUSED,
        ).first()
        if not session:
            if WorkSession.objects.filter(user=request.user, status=WorkSession.Status.ACTIVE).exists():
                return Response({"detail": "Session is already active."}, status=status.HTTP_409_CONFLICT)
            return Response({"detail": "No paused work session to resume."}, status=status.HTTP_404_NOT_FOUND)

        category = None
        if data.get("category_id"):
            category = ActivityCategory.objects.filter(id=data["category_id"], is_active=True).first()
            if not category:
                return Response({"detail": "Invalid or inactive target category."}, status=status.HTTP_400_BAD_REQUEST)

        # Geofence validation on resuming work when enforcement is enabled for this employee
        from apps.activity.policy_services import (
            ProtectedAction,
            PolicyValidationError,
            evaluate_protected_action,
            get_active_policy_exception,
            parse_and_validate_gps_reading,
            is_employee_geofence_enforced,
        )
        from apps.activity.models import PolicyException

        if is_employee_geofence_enforced(request.user):
            gps_reading = None
            lat = data.get("latitude")
            lon = data.get("longitude")
            acc = data.get("accuracy")
            rec_str = (data.get("recorded_at") or data.get("timestamp") or "").strip() or None
            is_mock = data.get("is_mocked", False)

            if lat is None or lon is None:
                return Response({
                    "detail": "A fresh, verified GPS reading is required to resume work.",
                    "code": "MISSING_GPS_READING",
                }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

            try:
                gps_reading = parse_and_validate_gps_reading(
                    latitude=lat,
                    longitude=lon,
                    accuracy=acc if acc is not None else 999.0,
                    recorded_at=rec_str,
                    is_mocked=is_mock,
                    now=now,
                )
            except PolicyValidationError as pve:
                if not get_active_policy_exception(request.user, PolicyException.RuleType.LUNCH_GEOFENCE, at_time=now):
                    return Response({
                        "detail": pve.message,
                        "code": pve.code,
                        **getattr(pve, "extra", {}),
                    }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
                gps_reading = None

            res = evaluate_protected_action(
                user=request.user,
                action=ProtectedAction.RESUME_WORK,
                gps_reading=gps_reading,
                session=session,
                now=now,
            )
            if not res.permitted:
                return Response({
                    "detail": res.error_message,
                    "code": res.error_code,
                    "distance_meters": getattr(res.geofence_result, "distance_meters", None),
                }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        session, segment = resume_work_session(
            session_id=session.id,
            user=request.user,
            category=category,
            resumed_at=now,
            note=data.get("note", ""),
        )

        session.refresh_from_db()
        return Response(serialize_current_session(session, now))


class SwitchActivityView(BaseActivityView):
    """
    POST /api/v1/mobile/activity/switch/
    Switches active category without taking a break.
    """
    def post(self, request):
        serializer = SwitchActivitySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        now = timezone.now()
        recover_overdue_sessions_for_user(request.user, now=now)

        session = WorkSession.objects.filter(
            user=request.user,
            status=WorkSession.Status.ACTIVE,
        ).first()
        if not session:
            if WorkSession.objects.filter(user=request.user, status=WorkSession.Status.PAUSED).exists():
                return Response({"detail": "Cannot switch activity while on break. Please resume first."}, status=status.HTTP_409_CONFLICT)
            return Response({"detail": "No active work session."}, status=status.HTTP_404_NOT_FOUND)

        category = ActivityCategory.objects.filter(id=data["category_id"], is_active=True).first()
        if not category:
            return Response({"detail": "Invalid or inactive target category."}, status=status.HTTP_400_BAD_REQUEST)

        session, segment = switch_activity_category(
            session_id=session.id,
            user=request.user,
            new_category=category,
            switched_at=now,
            note=data.get("note", ""),
        )

        session.refresh_from_db()
        return Response(serialize_current_session(session, now))


class EndActivityView(BaseActivityView):
    """
    POST /api/v1/mobile/activity/end/
    Ends active/paused work session manually.
    Leaves user authentication and attendance checkout unaffected.
    """
    def post(self, request):
        serializer = EndActivitySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        now = timezone.now()
        recover_overdue_sessions_for_user(request.user, now=now)

        session = WorkSession.objects.filter(
            user=request.user,
            status__in=[WorkSession.Status.ACTIVE, WorkSession.Status.PAUSED],
        ).first()
        if not session:
            # Idempotency check: if session was already completed, return idempotent response
            last_completed = WorkSession.objects.filter(
                user=request.user,
                status=WorkSession.Status.COMPLETED,
            ).order_by("-ended_at").first()
            if last_completed:
                gross_seconds = max(0, int(((last_completed.ended_at or now) - last_completed.started_at).total_seconds()))
                break_seconds = sum(
                    max(0, int(((b.ended_at or now) - b.started_at).total_seconds()))
                    for b in last_completed.breaks.all()
                )
                net_seconds = max(0, gross_seconds - break_seconds)
                return Response({
                    "detail": "Work session completed successfully.",
                    "session": {
                        "id": last_completed.id,
                        "date": last_completed.date.isoformat(),
                        "status": last_completed.status,
                        "closure_reason": last_completed.closure_reason,
                        "started_at": last_completed.started_at.isoformat(),
                        "ended_at": last_completed.ended_at.isoformat() if last_completed.ended_at else None,
                        "gross_seconds": gross_seconds,
                        "break_seconds": break_seconds,
                        "net_seconds": net_seconds,
                    },
                })
            return Response({"detail": "No active or paused session to end."}, status=status.HTTP_404_NOT_FOUND)

        # Geofence & 8-hour net work duration validation on End Shift
        is_admin_user = (
            getattr(request.user, "role", None) in ["SUPER_ADMIN", "ADMIN"] or
            getattr(request.user, "is_superuser", False)
        )
        if not is_admin_user:
            from apps.activity.policy_services import (
                ProtectedAction,
                PolicyValidationError,
                evaluate_protected_action,
                get_active_policy_exception,
                parse_and_validate_gps_reading,
                is_employee_geofence_enforced,
            )
            from apps.activity.models import PolicyException

            gps_reading = None
            lat = data.get("latitude")
            lon = data.get("longitude")
            acc = data.get("accuracy")
            rec_str = (data.get("recorded_at") or data.get("timestamp") or "").strip() or None
            is_mock = data.get("is_mocked", False)

            if is_employee_geofence_enforced(request.user):
                if lat is None or lon is None:
                    return Response({
                        "detail": "A fresh, verified GPS reading is required to end your shift.",
                        "code": "MISSING_GPS_READING",
                    }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

                try:
                    gps_reading = parse_and_validate_gps_reading(
                        latitude=lat,
                        longitude=lon,
                        accuracy=acc if acc is not None else 999.0,
                        recorded_at=rec_str,
                        is_mocked=is_mock,
                        now=now,
                    )
                except PolicyValidationError as pve:
                    if not get_active_policy_exception(request.user, PolicyException.RuleType.END_SHIFT_GEOFENCE, at_time=now):
                        return Response({
                            "detail": pve.message,
                            "code": pve.code,
                            **getattr(pve, "extra", {}),
                        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
                    gps_reading = None

            res = evaluate_protected_action(
                user=request.user,
                action=ProtectedAction.END_SHIFT,
                gps_reading=gps_reading,
                session=session,
                now=now,
            )
            if not res.permitted:
                shortfall = None
                if res.required_work_seconds and res.net_work_seconds is not None:
                    shortfall = max(0, res.required_work_seconds - res.net_work_seconds)
                return Response({
                    "detail": res.error_message,
                    "code": res.error_code,
                    "net_seconds": res.net_work_seconds,
                    "required_seconds": res.required_work_seconds,
                    "shortfall_seconds": shortfall,
                    "distance_meters": getattr(res.geofence_result, "distance_meters", None),
                }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        closed_session = end_work_session(
            session_id=session.id,
            user=request.user,
            ended_at=now,
            closure_reason=WorkSession.ClosureReason.MANUAL,
            closed_by=request.user,
            admin_note=data.get("note", ""),
        )

        # Update checked_out on attendance record
        att_to_update = closed_session.attendance or Attendance.objects.filter(employee=request.user, date=closed_session.date).first()
        if att_to_update:
            att_to_update.checked_out = closed_session.ended_at
            att_to_update.save(update_fields=["checked_out"])

        gross_seconds = max(0, int((closed_session.ended_at - closed_session.started_at).total_seconds()))
        break_seconds = 0
        for b in closed_session.breaks.all():
            if b.ended_at:
                break_seconds += max(0, int((b.ended_at - b.started_at).total_seconds()))
        net_seconds = max(0, gross_seconds - break_seconds)

        return Response({
            "detail": "Work session completed successfully.",
            "session": {
                "id": closed_session.id,
                "date": closed_session.date.isoformat(),
                "status": closed_session.status,
                "closure_reason": closed_session.closure_reason,
                "started_at": closed_session.started_at.isoformat(),
                "ended_at": closed_session.ended_at.isoformat(),
                "gross_seconds": gross_seconds,
                "break_seconds": break_seconds,
                "net_seconds": net_seconds,
            }
        })


class ActivityHistoryView(BaseActivityView):
    """
    GET /api/v1/mobile/activity/history/
    Query parameters:
    - preset: 'today', 'yesterday', 'last_7_days', 'this_month'
    - start_date: 'YYYY-MM-DD', end_date: 'YYYY-MM-DD'
    Returns filtered sessions, chronological intervals, and isolated performance points.
    """
    def get(self, request):
        now = timezone.now()
        recover_overdue_sessions_for_user(request.user, now=now)
        today = timezone.localdate(now)

        preset = request.query_params.get("preset", "").strip().lower()
        start_param = request.query_params.get("start_date", "").strip()
        end_param = request.query_params.get("end_date", "").strip()

        if preset == "yesterday":
            start_date = today - timedelta(days=1)
            end_date = start_date
        elif preset == "last_7_days":
            start_date = today - timedelta(days=6)
            end_date = today
        elif preset == "this_month":
            start_date = today.replace(day=1)
            end_date = today
        elif start_param and end_param:
            try:
                start_date = datetime.strptime(start_param, "%Y-%m-%d").date()
                end_date = datetime.strptime(end_param, "%Y-%m-%d").date()
            except ValueError:
                return Response(
                    {"detail": "Invalid date format. Expected YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if start_date > end_date:
                return Response(
                    {"detail": "start_date cannot be after end_date."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if (end_date - start_date).days > 90:
                return Response(
                    {"detail": "Date range cannot exceed 90 days."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            preset = "custom"
        else:
            preset = "today"
            start_date = today
            end_date = today

        # Strictly isolated query for the authenticated user only
        sessions = (
            WorkSession.objects.filter(
                user=request.user,
                date__gte=start_date,
                date__lte=end_date,
            )
            .prefetch_related("segments__category", "breaks__reason_config")
            .order_by("-date", "-started_at")
        )

        serialized_sessions = []
        for s in sessions:
            t_end = s.ended_at or now
            gross_sec = max(0, int((t_end - s.started_at).total_seconds()))

            break_sec = 0
            for b in s.breaks.all():
                b_end = b.ended_at or now
                break_sec += max(0, int((b_end - b.started_at).total_seconds()))

            net_sec = max(0, gross_sec - break_sec)

            # Chronological events timeline
            events = []
            events.append({
                "type": "SHIFT_START",
                "timestamp": s.started_at.isoformat(),
            })

            # Add segments
            for seg in s.segments.all():
                s_dur = max(0, int(((seg.ended_at or now) - seg.started_at).total_seconds()))
                events.append({
                    "type": "SEGMENT",
                    "id": seg.id,
                    "started_at": seg.started_at.isoformat(),
                    "ended_at": seg.ended_at.isoformat() if seg.ended_at else None,
                    "duration_seconds": s_dur,
                    "category": {
                        "id": seg.category.id,
                        "name": seg.category.name,
                        "slug": seg.category.slug,
                        "icon_key": seg.category.icon_key,
                        "color_hex": seg.category.color_hex,
                    },
                    "note": seg.note,
                    "_sort_time": seg.started_at,
                })

            # Add breaks
            for brk in s.breaks.all():
                b_dur = max(0, int(((brk.ended_at or now) - brk.started_at).total_seconds()))
                thresh = brk.warning_threshold_minutes_snapshot
                events.append({
                    "type": "BREAK",
                    "id": brk.id,
                    "started_at": brk.started_at.isoformat(),
                    "ended_at": brk.ended_at.isoformat() if brk.ended_at else None,
                    "duration_seconds": b_dur,
                    "warning_threshold_minutes": thresh,
                    "exceeded": (b_dur > thresh * 60),
                    "reason": {
                        "id": brk.reason_config.id,
                        "name": brk.reason_config.name,
                        "code": brk.reason_config.code,
                    },
                    "closure_reason": brk.closure_reason,
                    "note": brk.admin_closure_note,
                    "_sort_time": brk.started_at,
                })

            # Sort chronological events
            events.sort(key=lambda x: x.get("_sort_time", s.started_at))
            for ev in events:
                ev.pop("_sort_time", None)

            if s.status in [WorkSession.Status.COMPLETED, WorkSession.Status.AUTO_CLOSED] and s.ended_at:
                events.append({
                    "type": "SHIFT_END",
                    "timestamp": s.ended_at.isoformat(),
                    "reason": s.closure_reason,
                    "reason_display": s.get_closure_reason_display(),
                })

            serialized_sessions.append({
                "id": s.id,
                "date": s.date.isoformat(),
                "status": s.status,
                "started_at": s.started_at.isoformat(),
                "ended_at": s.ended_at.isoformat() if s.ended_at else None,
                "closure_reason": s.closure_reason,
                "gross_seconds": gross_sec,
                "break_seconds": break_sec,
                "net_seconds": net_sec,
                "timeline": events,
            })

        # Aggregates across all sessions in range
        tot_gross = sum(s["gross_seconds"] for s in serialized_sessions)
        tot_break = sum(s["break_seconds"] for s in serialized_sessions)
        tot_net = sum(s["net_seconds"] for s in serialized_sessions)

        # Performance points ledger query (isolated completely from hour calculations)
        points_total = (
            PointsEntry.objects.filter(
                caller=request.user,
                occurred_at__date__gte=start_date,
                occurred_at__date__lte=end_date,
            ).aggregate(total=models.Sum("points"))["total"]
            or 0
        )

        return Response({
            "range": {
                "preset": preset,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
            },
            "summary": {
                "total_sessions": len(serialized_sessions),
                "total_gross_seconds": tot_gross,
                "total_break_seconds": tot_break,
                "total_net_seconds": tot_net,
            },
            "performance_points": {
                "total_points": points_total,
                "note": "Performance points are earned from calling and conversion milestones, independent of work hours.",
            },
            "sessions": serialized_sessions,
        })


class PolicyExceptionListView(BaseActivityView):
    """
    GET /api/v1/mobile/activity/exceptions/
    POST /api/v1/mobile/activity/exceptions/
    Lists policy exceptions or requests a new exception.
    """
    def get(self, request):
        from apps.activity.models import PolicyException
        from .serializers import PolicyExceptionSerializer

        user = request.user
        qs = PolicyException.objects.all().select_related("user", "approved_by", "requested_by")

        is_admin = user.role in ["SUPER_ADMIN", "ADMIN"] or user.is_superuser
        is_manager = user.role == "MANAGER"

        if is_admin:
            pass
        elif is_manager:
            from apps.accounts.models import User
            team_ids = list(User.objects.filter(manager=user).values_list("id", flat=True))
            team_ids.append(user.id)
            qs = qs.filter(user_id__in=team_ids)
        else:
            qs = qs.filter(user=user)

        user_filter = request.query_params.get("user_id")
        if user_filter and is_admin:
            qs = qs.filter(user_id=user_filter)

        rule_filter = request.query_params.get("rule_type")
        if rule_filter:
            qs = qs.filter(rule_type=rule_filter)

        return Response(PolicyExceptionSerializer(qs.order_by("-created_at")[:100], many=True).data)

    def post(self, request):
        from apps.activity.models import PolicyException
        from apps.activity.policy_services import (
            PolicyValidationError,
            request_policy_exception,
            approve_policy_exception,
        )
        from .serializers import (
            PolicyExceptionSerializer,
            RequestPolicyExceptionSerializer,
        )

        serializer = RequestPolicyExceptionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        target_user = request.user
        if data.get("user_id"):
            from apps.accounts.models import User
            is_admin = request.user.role in ["SUPER_ADMIN", "ADMIN"] or request.user.is_superuser
            is_manager = request.user.role == "MANAGER"
            target = User.objects.filter(id=data["user_id"]).first()
            if not target:
                return Response({"detail": "Target user not found."}, status=status.HTTP_404_NOT_FOUND)
            if not is_admin:
                if is_manager and target.manager_id != request.user.id and target.id != request.user.id:
                    return Response({"detail": "Managers can only request exceptions for their team members."}, status=status.HTTP_403_FORBIDDEN)
                elif not is_manager and target.id != request.user.id:
                    return Response({"detail": "Employees can only request exceptions for themselves."}, status=status.HTTP_403_FORBIDDEN)
            target_user = target

        try:
            exc = request_policy_exception(
                user=target_user,
                rule_type=data["rule_type"],
                reason=data["reason"],
                valid_from=data["valid_from"],
                valid_until=data["valid_until"],
                requested_by=request.user,
            )
            # If an admin created it and requested auto-approval
            if (request.user.role in ["SUPER_ADMIN", "ADMIN"] or request.user.is_superuser) and request.data.get("auto_approve"):
                exc = approve_policy_exception(exc.id, approver=request.user)
        except PolicyValidationError as pve:
            return Response({"detail": pve.message, "code": pve.code}, status=status.HTTP_400_BAD_REQUEST)

        return Response(PolicyExceptionSerializer(exc).data, status=status.HTTP_201_CREATED)


class PolicyExceptionApproveView(BaseActivityView):
    """
    POST /api/v1/mobile/activity/exceptions/<uuid:pk>/approve/
    Strict permission: Only ADMIN and SUPER_ADMIN can approve.
    """
    def post(self, request, pk):
        from apps.activity.policy_services import (
            PolicyValidationError,
            UnauthorizedApproverError,
            approve_policy_exception,
        )
        from .serializers import PolicyExceptionSerializer

        try:
            exc = approve_policy_exception(exception_id=pk, approver=request.user)
        except UnauthorizedApproverError as uae:
            return Response({"detail": str(uae.message), "code": uae.code}, status=status.HTTP_403_FORBIDDEN)
        except PolicyValidationError as pve:
            return Response({"detail": pve.message, "code": pve.code}, status=status.HTTP_400_BAD_REQUEST)

        return Response(PolicyExceptionSerializer(exc).data)


class PolicyExceptionRevokeView(BaseActivityView):
    """
    POST /api/v1/mobile/activity/exceptions/<uuid:pk>/revoke/
    Strict permission: Only ADMIN and SUPER_ADMIN can revoke.
    """
    def post(self, request, pk):
        from apps.activity.policy_services import (
            PolicyValidationError,
            UnauthorizedApproverError,
            revoke_policy_exception,
        )
        from .serializers import PolicyExceptionSerializer

        reason = request.data.get("reason", "").strip()
        if not reason:
            return Response({"detail": "A revocation reason is required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            exc = revoke_policy_exception(exception_id=pk, revoker=request.user, revocation_reason=reason)
        except UnauthorizedApproverError as uae:
            return Response({"detail": str(uae.message), "code": uae.code}, status=status.HTTP_403_FORBIDDEN)
        except PolicyValidationError as pve:
            return Response({"detail": pve.message, "code": pve.code}, status=status.HTTP_400_BAD_REQUEST)

        return Response(PolicyExceptionSerializer(exc).data)


class EmployeeShiftPolicyView(BaseActivityView):
    """
    GET / PATCH /api/v1/mobile/activity/employee-policy/<int:employee_id>/
    Admin-only endpoint to view and update an employee's shift location enforcement.
    """
    def get(self, request, employee_id):
        if not (getattr(request.user, "role", None) in ["SUPER_ADMIN", "ADMIN"] or getattr(request.user, "is_superuser", False)):
            return Response({"detail": "Administrator access required."}, status=status.HTTP_403_FORBIDDEN)
        employee = get_object_or_404(User, pk=employee_id)
        return Response({
            "employee_id": employee.id,
            "username": employee.username,
            "full_name": employee.get_full_name(),
            "shift_workflow_enabled": employee.shift_workflow_enabled,
            "shift_geofence_enforced": employee.shift_geofence_enforced,
        })

    def patch(self, request, employee_id):
        if not (getattr(request.user, "role", None) in ["SUPER_ADMIN", "ADMIN"] or getattr(request.user, "is_superuser", False)):
            return Response({"detail": "Administrator access required."}, status=status.HTTP_403_FORBIDDEN)
        employee = get_object_or_404(User, pk=employee_id)
        has_wf = "shift_workflow_enabled" in request.data
        has_geo = "shift_geofence_enforced" in request.data
        if not has_wf and not has_geo:
            return Response({"detail": "Either 'shift_workflow_enabled' or 'shift_geofence_enforced' is required."}, status=status.HTTP_400_BAD_REQUEST)

        target_wf = bool(request.data["shift_workflow_enabled"]) if has_wf else employee.shift_workflow_enabled
        target_geo = bool(request.data["shift_geofence_enforced"]) if has_geo else employee.shift_geofence_enforced
        if target_geo and not target_wf:
            return Response(
                {"detail": "Office Geofence Enforcement requires Explicit Shift Workflow to be enabled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from apps.web.models import AuditEvent
        update_fields = ["updated_at"]

        if has_wf:
            old_wf = employee.shift_workflow_enabled
            new_wf = bool(request.data["shift_workflow_enabled"])
            employee.shift_workflow_enabled = new_wf
            update_fields.append("shift_workflow_enabled")
            if old_wf != new_wf:
                AuditEvent.objects.create(
                    actor=request.user,
                    category="POLICY",
                    description=f"Admin {request.user.username} updated shift_workflow_enabled for {employee.username} (id={employee.pk}) from {old_wf} to {new_wf}",
                )

        if has_geo:
            old_geo = employee.shift_geofence_enforced
            new_geo = bool(request.data["shift_geofence_enforced"])
            employee.shift_geofence_enforced = new_geo
            update_fields.append("shift_geofence_enforced")
            if old_geo != new_geo:
                AuditEvent.objects.create(
                    actor=request.user,
                    category="POLICY",
                    description=f"Admin {request.user.username} updated shift_geofence_enforced for {employee.username} (id={employee.pk}) from {old_geo} to {new_geo}",
                )

        employee.save(update_fields=update_fields)

        return Response({
            "employee_id": employee.id,
            "username": employee.username,
            "shift_workflow_enabled": employee.shift_workflow_enabled,
            "shift_geofence_enforced": employee.shift_geofence_enforced,
            "detail": f"Shift policy updated for {employee.username}.",
        })
