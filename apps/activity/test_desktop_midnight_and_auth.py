"""Tests for desktop tracker login/logout parity, approved-leave guard, and 12:00 AM IST auto-end -> MISSING_CHECKOUT."""

from datetime import datetime, timedelta
from unittest.mock import patch
import zoneinfo

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.activity.models import (
    ActivityCategory,
    BreakReasonConfig,
    DesktopDevice,
    DesktopTrackingSession,
    WorkSession,
)
from apps.activity.services import (
    calculate_local_midnight_cutoff,
    pause_work_session,
    start_work_session,
)
from apps.web.attendance_services import calculate_daily_attendance_record
from apps.web.models import Attendance, AuditEvent, LeaveRequest


KOLKATA_TZ = zoneinfo.ZoneInfo("Asia/Kolkata")


class DesktopMidnightAutoEndAndAuthParityTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="desktop_dev",
            email="desktop_dev@vaani.test",
            password="StrongPassword123!",
            role=User.Role.IT,
            first_name="Dev",
            last_name="Tester",
            desktop_tracking_enabled=True,
            shift_workflow_enabled=True,
        )
        self.category = ActivityCategory.objects.create(
            name="IT Development",
            slug="it-dev-midnight-test",
            is_active=True,
        )
        self.break_reason = BreakReasonConfig.objects.create(
            name="Lunch",
            code="LUNCH_MIDNIGHT_TEST",
            warning_threshold_minutes=45,
            is_active=True,
        )
        self.device_uuid = "pc-midnight-parity-001"
        reg_resp = self.client.post(
            "/api/v1/desktop-tracker/register/",
            {
                "device_uuid": self.device_uuid,
                "machine_name": "DEV-WORKSTATION-01",
                "os_version": "Windows 11",
                "client_version": "1.3.0",
                "username": "desktop_dev",
                "password": "StrongPassword123!",
            },
            format="json",
        )
        self.assertEqual(reg_resp.status_code, 201)
        self.token = reg_resp.data["auth_token"]
        self.device = DesktopDevice.objects.get(user=self.user, device_uuid=self.device_uuid)
        self.headers = {
            "HTTP_X_DEVICE_TOKEN": self.token,
            "HTTP_X_DEVICE_UUID": self.device_uuid,
        }

    def test_forgotten_active_shift_auto_ends_at_midnight_and_counts_as_missing_checkout(self):
        day1_start_ist = datetime(2026, 5, 10, 10, 0, 0, tzinfo=KOLKATA_TZ)
        day1_start_utc = day1_start_ist.astimezone(zoneinfo.ZoneInfo("UTC"))
        day2_after_midnight_ist = datetime(2026, 5, 11, 0, 1, 0, tzinfo=KOLKATA_TZ)
        day2_after_midnight_utc = day2_after_midnight_ist.astimezone(zoneinfo.ZoneInfo("UTC"))

        with patch("apps.activity.api.desktop_views.timezone.now", return_value=day1_start_utc), \
             patch("apps.activity.services.timezone.now", return_value=day1_start_utc):
            start_resp = self.client.post(
                "/api/v1/desktop-tracker/shift/start/",
                {"category_id": self.category.id},
                format="json",
                **self.headers,
            )
            self.assertEqual(start_resp.status_code, 201)
            session_id = start_resp.data["session"]["id"]
            expected_cutoff = calculate_local_midnight_cutoff(day1_start_ist.date())
            self.assertEqual(start_resp.data["session"]["midnight_cutoff_at"], expected_cutoff.isoformat())

        # Employee forgets to end shift; clock crosses 12:00 AM IST into May 11
        with patch("apps.activity.api.desktop_views.timezone.now", return_value=day2_after_midnight_utc), \
             patch("apps.activity.services.timezone.now", return_value=day2_after_midnight_utc):
            status_resp = self.client.get("/api/v1/desktop-tracker/status/", **self.headers)
            self.assertEqual(status_resp.status_code, 200)
            self.assertFalse(status_resp.data["has_active_session"])
            self.assertIsNone(status_resp.data["session"])

            auto_closed_info = status_resp.data.get("last_auto_closed_session")
            self.assertIsNotNone(auto_closed_info)
            self.assertEqual(auto_closed_info["id"], session_id)
            self.assertEqual(auto_closed_info["status"], WorkSession.Status.AUTO_CLOSED)
            self.assertEqual(auto_closed_info["closure_reason"], WorkSession.ClosureReason.MIDNIGHT_CUTOFF)
            self.assertEqual(auto_closed_info["attendance_status"], "MISSING_CHECKOUT")

        session = WorkSession.objects.get(id=session_id)
        self.assertEqual(session.status, WorkSession.Status.AUTO_CLOSED)
        self.assertEqual(session.closure_reason, WorkSession.ClosureReason.MIDNIGHT_CUTOFF)
        self.assertEqual(session.ended_at, expected_cutoff)

        ts = DesktopTrackingSession.objects.get(work_session=session)
        self.assertEqual(ts.ended_at, expected_cutoff)

        att = Attendance.objects.get(employee=self.user, date=day1_start_ist.date())
        self.assertIsNone(att.checked_out)

        # Verify attendance engine marks May 10 strictly as MISSING_CHECKOUT (parity with mobile APK)
        day_record = calculate_daily_attendance_record(
            employee=self.user,
            target_date=day1_start_ist.date(),
            sessions_for_date=[session],
            legacy_attendance=att,
            now=day2_after_midnight_utc,
        )
        self.assertEqual(day_record.status_code, "MISSING_CHECKOUT")
        self.assertIn("Missing Checkout", day_record.status_label)

        # Next morning: employee can immediately start today's shift without 409 ACTIVE_SESSION_EXISTS
        day2_morning_utc = datetime(2026, 5, 11, 9, 30, 0, tzinfo=KOLKATA_TZ).astimezone(zoneinfo.ZoneInfo("UTC"))
        with patch("apps.activity.api.desktop_views.timezone.now", return_value=day2_morning_utc), \
             patch("apps.activity.services.timezone.now", return_value=day2_morning_utc):
            day2_start = self.client.post(
                "/api/v1/desktop-tracker/shift/start/",
                {"category_id": self.category.id},
                format="json",
                **self.headers,
            )
            self.assertEqual(day2_start.status_code, 201)
            self.assertTrue(day2_start.data["has_active_session"])
            self.assertEqual(day2_start.data["session"]["date"], "2026-05-11")

    def test_forgotten_paused_shift_auto_ends_on_next_day_shift_start(self):
        day1_start_ist = datetime(2026, 5, 12, 11, 0, 0, tzinfo=KOLKATA_TZ)
        day1_start_utc = day1_start_ist.astimezone(zoneinfo.ZoneInfo("UTC"))
        day1_pause_utc = (day1_start_ist + timedelta(hours=2)).astimezone(zoneinfo.ZoneInfo("UTC"))
        day2_morning_utc = datetime(2026, 5, 13, 10, 0, 0, tzinfo=KOLKATA_TZ).astimezone(zoneinfo.ZoneInfo("UTC"))

        att = Attendance.objects.create(employee=self.user, date=day1_start_ist.date(), checked_in=day1_start_utc)
        ws = start_work_session(user=self.user, attendance=att, category=self.category, started_at=day1_start_utc)
        pause_work_session(session_id=ws.id, user=self.user, break_reason_config=self.break_reason, started_at=day1_pause_utc)

        # Even if employee never polled status after midnight, starting day 2 shift auto-closes day 1 first!
        with patch("apps.activity.api.desktop_views.timezone.now", return_value=day2_morning_utc), \
             patch("apps.activity.services.timezone.now", return_value=day2_morning_utc):
            resp = self.client.post(
                "/api/v1/desktop-tracker/shift/start/",
                {"category_id": self.category.id},
                format="json",
                **self.headers,
            )
            self.assertEqual(resp.status_code, 201)

        ws.refresh_from_db()
        self.assertEqual(ws.status, WorkSession.Status.AUTO_CLOSED)
        self.assertEqual(ws.closure_reason, WorkSession.ClosureReason.MIDNIGHT_CUTOFF)
        self.assertEqual(ws.ended_at, calculate_local_midnight_cutoff(day1_start_ist.date()))

        day_record = calculate_daily_attendance_record(
            employee=self.user,
            target_date=day1_start_ist.date(),
            sessions_for_date=[ws],
            legacy_attendance=att,
            now=day2_morning_utc,
        )
        self.assertEqual(day_record.status_code, "MISSING_CHECKOUT")
        self.assertIn("Missing Checkout", day_record.status_label)

    def test_desktop_shift_start_blocked_on_approved_leave_day(self):
        today_ist = timezone.localdate()
        LeaveRequest.objects.create(
            employee=self.user,
            start_date=today_ist,
            end_date=today_ist,
            reason="Personal work",
            status="APPROVED",
        )
        resp = self.client.post(
            "/api/v1/desktop-tracker/shift/start/",
            {"category_id": self.category.id},
            format="json",
            **self.headers,
        )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.data["error"], "APPROVED_LEAVE_TODAY")

    def test_desktop_logout_revokes_token_preserves_running_shift_and_allows_relogin(self):
        # 1. Start shift
        start_resp = self.client.post(
            "/api/v1/desktop-tracker/shift/start/",
            {"category_id": self.category.id},
            format="json",
            **self.headers,
        )
        self.assertEqual(start_resp.status_code, 201)
        session_id = start_resp.data["session"]["id"]

        # 2. Logout from desktop app (matching mobile APK: revokes token, leaves active shift running)
        logout_resp = self.client.post(
            "/api/v1/desktop-tracker/logout/",
            {"reason": "Employee clicked Logout"},
            format="json",
            **self.headers,
        )
        self.assertEqual(logout_resp.status_code, 200)
        self.assertEqual(logout_resp.data["status"], "LOGGED_OUT")
        self.assertTrue(logout_resp.data["has_active_shift"])
        self.assertEqual(logout_resp.data["active_session_id"], session_id)

        # Old token is strictly rejected
        status_old = self.client.get("/api/v1/desktop-tracker/status/", **self.headers)
        self.assertEqual(status_old.status_code, 401)

        # Open DesktopTrackingSession was cleanly closed on logout
        ts = DesktopTrackingSession.objects.get(work_session_id=session_id)
        self.assertIsNotNone(ts.ended_at)

        # Audit event logged
        self.assertTrue(
            AuditEvent.objects.filter(
                actor=self.user,
                category="ATTENDANCE",
                description__icontains="Desktop logout",
            ).exists()
        )

        # 3. Employee logs back in on desktop -> seamlessly sees active shift still running
        relogin_resp = self.client.post(
            "/api/v1/desktop-tracker/register/",
            {
                "device_uuid": self.device_uuid,
                "machine_name": "DEV-WORKSTATION-01",
                "os_version": "Windows 11",
                "client_version": "1.3.0",
                "username": "desktop_dev",
                "password": "StrongPassword123!",
            },
            format="json",
        )
        self.assertEqual(relogin_resp.status_code, 201)
        new_headers = {
            "HTTP_X_DEVICE_TOKEN": relogin_resp.data["auth_token"],
            "HTTP_X_DEVICE_UUID": self.device_uuid,
        }
        status_new = self.client.get("/api/v1/desktop-tracker/status/", **new_headers)
        self.assertEqual(status_new.status_code, 200)
        self.assertTrue(status_new.data["has_active_session"])
        self.assertEqual(status_new.data["session"]["id"], session_id)
