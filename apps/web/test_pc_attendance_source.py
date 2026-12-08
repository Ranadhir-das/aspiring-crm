"""
Comprehensive test suite for Attendance Source visibility (PC Desktop Tracker vs Vaani Mobile APK)
and the upgraded CRM PC Work Tracking dashboard.
"""
import csv
from datetime import date, datetime, time, timedelta
import io
import uuid

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
import openpyxl

from apps.accounts.models import CallerSession, User
from apps.activity.models import (
    DesktopActivityBucket,
    DesktopDevice,
    DesktopTrackingSession,
    WorkSession,
)
from apps.web.models import Attendance
from config.test_helpers import isolate_auth_throttles


class PCAttendanceSourceAndDashboardTests(TestCase):

    def setUp(self):
        isolate_auth_throttles(self)
        self.client = Client()
        self.today = timezone.localdate()
        # Use a fixed non-Sunday working day inside current month (or yesterday if not Sunday)
        candidate = self.today - timedelta(days=1)
        if candidate.month != self.today.month:
            candidate = self.today
        if candidate.weekday() == 6:
            candidate = candidate - timedelta(days=1) if candidate.day > 1 else candidate + timedelta(days=1)
        self.work_day = candidate
        self.month_key = self.work_day.strftime("%Y-%m")

        self.shift_start = timezone.make_aware(datetime.combine(self.work_day, time(9, 30)))
        self.shift_end = timezone.make_aware(datetime.combine(self.work_day, time(18, 0)))

        self.admin = User.objects.create_superuser(
            username="admin_src",
            password="Password123!",
            email="admin_src@vaani.internal",
            role=User.Role.ADMIN,
            first_name="Admin",
            last_name="Root",
        )
        self.pc_emp = User.objects.create_user(
            username="pc_emp",
            password="Password123!",
            role=User.Role.IT,
            first_name="Aarav",
            last_name="Desktop",
            desktop_tracking_enabled=True,
        )
        self.mobile_emp = User.objects.create_user(
            username="mobile_emp",
            password="Password123!",
            role=User.Role.COUNSELOR,
            first_name="Meera",
            last_name="Mobile",
            desktop_tracking_enabled=False,
        )
        self.hybrid_emp = User.objects.create_user(
            username="hybrid_emp",
            password="Password123!",
            role=User.Role.MANAGER,
            first_name="Rohan",
            last_name="Hybrid",
            desktop_tracking_enabled=True,
        )
        self.absent_emp = User.objects.create_user(
            username="absent_emp",
            password="Password123!",
            role=User.Role.COUNSELOR,
            first_name="Karan",
            last_name="Absent",
        )

        # Backdate date_joined so employees are active on self.work_day
        joined_dt = timezone.make_aware(datetime.combine(self.work_day - timedelta(days=30), time(9, 0)))
        User.objects.filter(pk__in=[self.pc_emp.pk, self.mobile_emp.pk, self.hybrid_emp.pk, self.absent_emp.pk]).update(
            date_joined=joined_dt
        )

        # 1. PC-only employee: WorkSession + DesktopDevice + DesktopTrackingSession + buckets
        self.pc_att = Attendance.objects.create(
            employee=self.pc_emp,
            date=self.work_day,
            status="PRESENT",
            checked_in=self.shift_start,
            checked_out=self.shift_end,
        )
        self.pc_ws = WorkSession.objects.create(
            user=self.pc_emp,
            attendance=self.pc_att,
            date=self.work_day,
            started_at=self.shift_start,
            ended_at=self.shift_end,
            status=WorkSession.Status.COMPLETED,
            closure_reason=WorkSession.ClosureReason.MANUAL,
        )
        self.pc_device = DesktopDevice.objects.create(
            user=self.pc_emp,
            device_uuid=str(uuid.uuid4()),
            machine_name="DEV-OFFICE-PC",
            os_version="Windows 11",
            client_version="1.3.1",
            last_seen_at=self.shift_end,
        )
        self.pc_dts = DesktopTrackingSession.objects.create(
            user=self.pc_emp,
            device=self.pc_device,
            work_session=self.pc_ws,
            started_at=self.shift_start,
            ended_at=self.shift_end,
            last_heartbeat_at=self.shift_end,
        )
        DesktopActivityBucket.objects.create(
            tracking_session=self.pc_dts,
            device=self.pc_device,
            work_session=self.pc_ws,
            user=self.pc_emp,
            bucket_id=uuid.uuid4(),
            bucket_start=self.shift_start + timedelta(minutes=10),
            bucket_end=self.shift_start + timedelta(minutes=11),
            active_seconds=60,
            idle_seconds=0,
            state=DesktopActivityBucket.State.ACTIVE,
        )

        # 2. Mobile-only employee: WorkSession + CallerSession
        self.mob_att = Attendance.objects.create(
            employee=self.mobile_emp,
            date=self.work_day,
            status="PRESENT",
            checked_in=self.shift_start,
            checked_out=self.shift_end,
        )
        self.mob_ws = WorkSession.objects.create(
            user=self.mobile_emp,
            attendance=self.mob_att,
            date=self.work_day,
            started_at=self.shift_start,
            ended_at=self.shift_end,
            status=WorkSession.Status.COMPLETED,
            closure_reason=WorkSession.ClosureReason.MANUAL,
        )
        CallerSession.objects.create(
            caller=self.mobile_emp,
            attendance=self.mob_att,
            verified_at=self.shift_start,
        )

        # 3. Hybrid (PC + Mobile) employee
        self.hyb_att = Attendance.objects.create(
            employee=self.hybrid_emp,
            date=self.work_day,
            status="PRESENT",
            checked_in=self.shift_start,
            checked_out=self.shift_end,
        )
        self.hyb_ws = WorkSession.objects.create(
            user=self.hybrid_emp,
            attendance=self.hyb_att,
            date=self.work_day,
            started_at=self.shift_start,
            ended_at=self.shift_end,
            status=WorkSession.Status.COMPLETED,
            closure_reason=WorkSession.ClosureReason.MANUAL,
        )
        self.hyb_device = DesktopDevice.objects.create(
            user=self.hybrid_emp,
            device_uuid=str(uuid.uuid4()),
            machine_name="DEV-HYBRID-PC",
            os_version="Windows 11",
            client_version="1.3.1",
            last_seen_at=self.shift_end,
        )
        DesktopTrackingSession.objects.create(
            user=self.hybrid_emp,
            device=self.hyb_device,
            work_session=self.hyb_ws,
            started_at=self.shift_start,
            ended_at=self.shift_end,
            last_heartbeat_at=self.shift_end,
        )
        CallerSession.objects.create(
            caller=self.hybrid_emp,
            attendance=self.hyb_att,
            verified_at=self.shift_start,
        )

    # -------------------------------------------------------------------------
    # 1. Attendance Source Detection & Filters
    # -------------------------------------------------------------------------

    def test_daily_attendance_classifies_pc_mobile_both_and_none(self):
        self.client.force_login(self.admin)
        res = self.client.get(reverse("web:attendance"), {"view": "daily", "date": self.work_day.isoformat()})
        self.assertEqual(res.status_code, 200)

        records_by_user = {r.username: r for r in res.context["records"].object_list}
        self.assertEqual(records_by_user["pc_emp"].attendance_source, "PC")
        self.assertEqual(records_by_user["pc_emp"].attendance_source_label, "PC Desktop Tracker")
        self.assertEqual(records_by_user["pc_emp"].pc_device_name, "DEV-OFFICE-PC")

        self.assertEqual(records_by_user["mobile_emp"].attendance_source, "MOBILE")
        self.assertEqual(records_by_user["mobile_emp"].attendance_source_label, "Vaani Mobile APK")

        self.assertEqual(records_by_user["hybrid_emp"].attendance_source, "BOTH")
        self.assertEqual(records_by_user["hybrid_emp"].attendance_source_label, "PC + Mobile")
        self.assertEqual(records_by_user["hybrid_emp"].pc_device_name, "DEV-HYBRID-PC")

        self.assertEqual(records_by_user["absent_emp"].attendance_source, "NONE")

        kpis = res.context["kpis"]
        self.assertEqual(kpis["pc_attendance_count"], 2)
        self.assertEqual(kpis["mobile_attendance_count"], 2)
        self.assertEqual(kpis["both_attendance_count"], 1)

        self.assertContains(res, "PC Desktop Tracker")
        self.assertContains(res, "Vaani Mobile APK")
        self.assertContains(res, "DEV-OFFICE-PC")

    def test_daily_attendance_source_filters(self):
        self.client.force_login(self.admin)

        res_pc = self.client.get(
            reverse("web:attendance"),
            {"view": "daily", "date": self.work_day.isoformat(), "source": "PC"},
        )
        self.assertEqual(res_pc.status_code, 200)
        usernames_pc = {r.username for r in res_pc.context["records"].object_list}
        self.assertEqual(usernames_pc, {"pc_emp", "hybrid_emp"})

        res_mob = self.client.get(
            reverse("web:attendance"),
            {"view": "daily", "date": self.work_day.isoformat(), "source": "MOBILE"},
        )
        self.assertEqual(res_mob.status_code, 200)
        usernames_mob = {r.username for r in res_mob.context["records"].object_list}
        self.assertEqual(usernames_mob, {"mobile_emp", "hybrid_emp"})

        res_both = self.client.get(
            reverse("web:attendance"),
            {"view": "daily", "date": self.work_day.isoformat(), "source": "BOTH"},
        )
        self.assertEqual(res_both.status_code, 200)
        usernames_both = {r.username for r in res_both.context["records"].object_list}
        self.assertEqual(usernames_both, {"hybrid_emp"})

    def test_payroll_monthly_report_source_breakdown_and_pc_filter(self):
        self.client.force_login(self.admin)

        res_all = self.client.get(reverse("web:attendance"), {"view": "payroll", "month": self.month_key})
        self.assertEqual(res_all.status_code, 200)
        report = res_all.context["payroll_report"]
        self.assertEqual(report.totals["pc_employees_count"], 2)
        self.assertEqual(report.totals["mobile_employees_count"], 2)

        rows_by_user = {r.username: r for r in report.rows}
        self.assertEqual(rows_by_user["pc_emp"].primary_source_code, "PC")
        self.assertTrue(rows_by_user["pc_emp"].has_pc_attendance)
        self.assertEqual(rows_by_user["mobile_emp"].primary_source_code, "MOBILE")
        self.assertFalse(rows_by_user["mobile_emp"].has_pc_attendance)
        self.assertEqual(rows_by_user["hybrid_emp"].primary_source_code, "BOTH")

        # Filter Monthly Payroll Report strictly to employees who gave attendance from PC
        res_pc = self.client.get(
            reverse("web:attendance"),
            {"view": "payroll", "month": self.month_key, "source": "PC"},
        )
        self.assertEqual(res_pc.status_code, 200)
        filtered_users = {r.username for r in res_pc.context["payroll_report"].rows}
        self.assertEqual(filtered_users, {"pc_emp", "hybrid_emp"})

    def test_employee_attendance_history_displays_source_and_filters(self):
        self.client.force_login(self.admin)
        url = reverse("web:employee-attendance-history", args=[self.pc_emp.pk])
        res = self.client.get(url, {"month": self.month_key, "source": "PC"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.context["has_pc_tracking"])
        self.assertEqual(len(res.context["records"]), 1)
        self.assertEqual(res.context["records"][0].attendance_source, "PC")
        self.assertContains(res, "PC Desktop Tracker")
        self.assertContains(res, "DEV-OFFICE-PC")
        self.assertContains(res, "PC Timeline")

    # -------------------------------------------------------------------------
    # 2. CSV & Excel Exports Include Attendance Source & Respect Source Filter
    # -------------------------------------------------------------------------

    def test_attendance_exports_include_source_and_respect_pc_filter(self):
        self.client.force_login(self.admin)

        # Daily CSV filtered by source=PC
        res_csv = self.client.get(
            reverse("web:attendance"),
            {"view": "daily", "date": self.work_day.isoformat(), "source": "PC", "export": "csv"},
        )
        self.assertEqual(res_csv.status_code, 200)
        rows = list(csv.reader(io.StringIO(res_csv.content.decode("utf-8-sig"))))
        self.assertIn("Attendance Source", rows[0])
        src_idx = rows[0].index("Attendance Source")
        usernames = [r[2] for r in rows[1:]]
        self.assertEqual(set(usernames), {"pc_emp", "hybrid_emp"})
        sources = {r[2]: r[src_idx] for r in rows[1:]}
        self.assertIn("PC Desktop Tracker", sources["pc_emp"])
        self.assertIn("DEV-OFFICE-PC", sources["pc_emp"])

        # Payroll 3-Sheet Excel filtered by source=PC (col 23 = Attendance Source, col 22 = Est. Net Pay preserved)
        res_xlsx = self.client.get(
            reverse("web:attendance"),
            {"view": "payroll", "month": self.month_key, "source": "PC", "export": "payroll_xlsx"},
        )
        self.assertEqual(res_xlsx.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(res_xlsx.content), data_only=False)
        ws_sum = wb["Payment Summary"]
        self.assertEqual(ws_sum.cell(row=4, column=22).value, "Est. Net Pay")
        self.assertEqual(ws_sum.cell(row=4, column=23).value, "Attendance Source")

        exported_users = []
        for r_idx in range(5, ws_sum.max_row + 1):
            if ws_sum.cell(row=r_idx, column=1).value == "TOTAL":
                break
            exported_users.append(ws_sum.cell(row=r_idx, column=3).value)
        self.assertEqual(set(exported_users), {"pc_emp", "hybrid_emp"})

    # -------------------------------------------------------------------------
    # 3. Upgraded PC Work Tracking Dashboard & Missing Checkout Handling
    # -------------------------------------------------------------------------

    def test_pc_tracking_dashboard_source_filters_and_shift_timing(self):
        self.client.force_login(self.admin)

        res_pc = self.client.get(
            reverse("web:pc-tracking-dashboard"),
            {"date": self.work_day.isoformat(), "source": "PC"},
        )
        self.assertEqual(res_pc.status_code, 200)
        pc_users = {r["username"] for r in res_pc.context["records"].object_list}
        self.assertEqual(pc_users, {"pc_emp", "hybrid_emp"})
        self.assertContains(res_pc, "PC Desktop Tracker")
        self.assertContains(res_pc, "DEV-OFFICE-PC")
        self.assertContains(res_pc, "PC Attendance Sheet")
        self.assertContains(res_pc, "09:30 AM")

        res_mob = self.client.get(
            reverse("web:pc-tracking-dashboard"),
            {"date": self.work_day.isoformat(), "source": "MOBILE"},
        )
        self.assertEqual(res_mob.status_code, 200)
        mob_users = {r["username"] for r in res_mob.context["records"].object_list}
        self.assertEqual(mob_users, {"mobile_emp", "hybrid_emp"})

    def test_pc_tracking_displays_missing_checkout_for_midnight_auto_closed_shift(self):
        missing_day = self.work_day - timedelta(days=2)
        if missing_day.weekday() == 6:
            missing_day -= timedelta(days=1)
        m_start = timezone.make_aware(datetime.combine(missing_day, time(10, 0)))
        m_cutoff = timezone.make_aware(datetime.combine(missing_day + timedelta(days=1), time(0, 0)))

        ws_auto = WorkSession.objects.create(
            user=self.pc_emp,
            date=missing_day,
            started_at=m_start,
            ended_at=m_cutoff,
            status=WorkSession.Status.AUTO_CLOSED,
            closure_reason=WorkSession.ClosureReason.MIDNIGHT_CUTOFF,
        )
        DesktopTrackingSession.objects.create(
            user=self.pc_emp,
            device=self.pc_device,
            work_session=ws_auto,
            started_at=m_start,
            ended_at=m_cutoff,
        )

        self.client.force_login(self.admin)
        res = self.client.get(
            reverse("web:pc-tracking-dashboard"),
            {"date": missing_day.isoformat(), "source": "MISSING_CHECKOUT"},
        )
        self.assertEqual(res.status_code, 200)
        rows = list(res.context["records"].object_list)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["is_missing_checkout"])
        self.assertEqual(rows[0]["attendance_source"], "PC")
        self.assertContains(res, "Missing Checkout")

        # Employee detail page displays Missing Checkout alert banner & Attendance Sheet link
        res_det = self.client.get(
            reverse("web:pc-tracking-employee-detail", kwargs={"user_id": self.pc_emp.id}),
            {"date": missing_day.isoformat()},
        )
        self.assertEqual(res_det.status_code, 200)
        self.assertContains(res_det, "Missing Checkout Detected")
        self.assertContains(res_det, "Attendance Sheet")
        self.assertContains(res_det, "PC Desktop Tracker")

    def test_pc_tracking_daily_report_csv_contains_attendance_source_and_timing(self):
        self.client.force_login(self.admin)
        res = self.client.get(
            reverse("web:pc-tracking-report-daily"),
            {"date": self.work_day.isoformat(), "export": "csv"},
        )
        self.assertEqual(res.status_code, 200)
        rows = list(csv.reader(io.StringIO(res.content.decode("utf-8-sig"))))
        self.assertIn("Attendance Source", rows[0])
        self.assertIn("Shift Timing", rows[0])
