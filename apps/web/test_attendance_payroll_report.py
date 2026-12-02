"""
Comprehensive Test Suite for Simplified Attendance Management, Monthly Payment Report,
Accountant Finance Access, Payroll Integration, and 3-Sheet Excel (.xlsx) Export.
"""
import csv
import io
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import openpyxl
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.activity.models import (
    ActivityCategory,
    EmployeeOfficeAssignment,
    OfficeLocation,
    PolicyException,
    WorkActivitySegment,
    WorkSession,
)
from apps.web.attendance_services import (
    build_payroll_attendance_report,
    parse_month_bounds,
)
from apps.web.models import (
    AttendanceCorrectionRequest,
    Holiday,
    LeaveRequest,
    Payroll,
)


class AttendancePayrollReportTests(TestCase):
    def setUp(self):
        self.client = Client()

        self.branch_kol = OfficeLocation.objects.create(
            name="Kolkata HQ",
            code="KOL_HQ",
            latitude=Decimal("22.572646"),
            longitude=Decimal("88.363895"),
            radius_meters=50,
            is_active=True,
        )
        self.branch_del = OfficeLocation.objects.create(
            name="Delhi Branch",
            code="DEL_BR",
            latitude=Decimal("28.613939"),
            longitude=Decimal("77.209021"),
            radius_meters=50,
            is_active=True,
        )

        join_dt = timezone.make_aware(datetime(2026, 1, 1, 9, 0))

        self.admin = User.objects.create_superuser(
            username="pay_admin",
            email="pay_admin@vaani.test",
            password="password123",
            role=User.Role.SUPER_ADMIN,
            first_name="Super",
            last_name="Admin",
            date_joined=join_dt,
        )
        self.accountant = User.objects.create_user(
            username="pay_accountant",
            email="acc@vaani.test",
            password="password123",
            role=User.Role.ACCOUNTANT,
            first_name="Asha",
            last_name="Accountant",
            date_joined=join_dt,
        )
        self.manager = User.objects.create_user(
            username="pay_manager",
            email="mgr@vaani.test",
            password="password123",
            role=User.Role.MANAGER,
            first_name="Manoj",
            last_name="Manager",
            date_joined=join_dt,
        )
        self.emp_kol = User.objects.create_user(
            username="emp_kol",
            email="kol@vaani.test",
            password="password123",
            role=User.Role.CALLER,
            first_name="Riya",
            last_name="Sen",
            designation="Senior Counselor",
            date_joined=join_dt,
        )
        self.emp_del = User.objects.create_user(
            username="emp_del",
            email="del@vaani.test",
            password="password123",
            role=User.Role.IT,
            first_name="Arjun",
            last_name="Verma",
            designation="IT Executive",
            date_joined=join_dt,
        )

        EmployeeOfficeAssignment.objects.create(user=self.manager, office=self.branch_kol, is_primary=True, is_active=True)
        EmployeeOfficeAssignment.objects.create(user=self.emp_kol, office=self.branch_kol, is_primary=True, is_active=True)
        EmployeeOfficeAssignment.objects.create(user=self.emp_del, office=self.branch_del, is_primary=True, is_active=True)

        self.category, _ = ActivityCategory.objects.get_or_create(
            slug="calling",
            defaults={"name": "Calling Desk", "is_default_for_caller": True, "is_active": True},
        )

    def _add_session(self, user, target_date, start_hour=9, start_min=30, hours=8.5, completed=True):
        start_dt = timezone.make_aware(datetime.combine(target_date, time(start_hour, start_min)))
        end_dt = start_dt + timedelta(hours=hours) if completed else None
        ws_kwargs = {
            "user": user,
            "date": target_date,
            "started_at": start_dt,
            "ended_at": end_dt,
            "status": WorkSession.Status.COMPLETED if completed else WorkSession.Status.ACTIVE,
        }
        if completed:
            ws_kwargs["closure_reason"] = WorkSession.ClosureReason.MANUAL
        ws = WorkSession.objects.create(**ws_kwargs)
        WorkActivitySegment.objects.create(
            session=ws,
            category=self.category,
            started_at=start_dt,
            ended_at=end_dt,
        )
        return ws

    # -------------------------------------------------------------------------
    # 1. Payable Days Calculation & Exact Invariant
    # -------------------------------------------------------------------------
    def test_payroll_payable_days_math_and_matrix_codes(self):
        """
        Fixed 10-day window (Mon 2026-10-05 to Wed 2026-10-14) covering:
          Oct 05 (Mon): Full Shift 8.5h -> P (1.0)
          Oct 06 (Tue): Half Shift 5.0h -> H (0.5)
          Oct 07 (Wed): Short Shift 2.5h -> S (0.0)
          Oct 08 (Thu): Approved Leave -> L (1.0)
          Oct 09 (Fri): Company Holiday -> HO (1.0)
          Oct 10 (Sat): Absent -> A (0.0)
          Oct 11 (Sun): Weekly Off -> W (1.0)
          Oct 12 (Mon): Missing Checkout -> M (0.0, needs_review=True)
          Oct 13 (Tue): Short 4.5h WITH Approved MIN_DURATION -> P (1.0)
          Oct 14 (Wed): Full Shift 8.0h -> P (1.0)
        Expected:
          evaluated_days = 10
          full_days = 3 (Oct 05, Oct 13, Oct 14)
          half_days = 1 (Oct 06 -> 0.5)
          short_under_half_days = 1 (Oct 07 -> 0.0)
          approved_leaves = 1 (Oct 08 -> 1.0)
          holidays = 1 (Oct 09 -> 1.0)
          week_offs = 1 (Oct 11 -> 1.0)
          absent_days = 1 (Oct 10 -> 0.0)
          missing_checkout_days = 1 (Oct 12 -> 0.0)
          payable_days = 3 + 0.5 + 1 + 1 + 1 = 6.5
          unpaid_days  = 10 - 6.5 = 3.5
        """
        start_d = date(2026, 10, 5)
        end_d = date(2026, 10, 14)
        eval_now = timezone.make_aware(datetime(2026, 10, 20, 12, 0))

        self._add_session(self.emp_kol, date(2026, 10, 5), hours=8.5)
        self._add_session(self.emp_kol, date(2026, 10, 6), hours=5.0)
        self._add_session(self.emp_kol, date(2026, 10, 7), hours=2.5)
        LeaveRequest.objects.create(
            employee=self.emp_kol,
            start_date=date(2026, 10, 8),
            end_date=date(2026, 10, 8),
            status="APPROVED",
            reason="Personal work",
            reviewer=self.admin,
        )
        Holiday.objects.create(name="Autumn Holiday", date=date(2026, 10, 9))
        # Oct 10 absent, Oct 11 Sunday
        self._add_session(self.emp_kol, date(2026, 10, 12), completed=False)
        ws_exc = self._add_session(self.emp_kol, date(2026, 10, 13), hours=4.5)
        PolicyException.objects.create(
            user=self.emp_kol,
            rule_type=PolicyException.RuleType.MIN_DURATION,
            reason="Approved early medical release",
            requested_by=self.emp_kol,
            approved_by=self.admin,
            is_approved=True,
            approved_at=ws_exc.started_at,
            valid_from=ws_exc.started_at,
            valid_until=ws_exc.ended_at + timedelta(hours=1),
            is_active=True,
        )
        self._add_session(self.emp_kol, date(2026, 10, 14), hours=8.0)

        report = build_payroll_attendance_report(
            user=self.admin,
            start_date=start_d,
            end_date=end_d,
            employee_id=self.emp_kol.pk,
            now=eval_now,
        )

        self.assertEqual(len(report.rows), 1)
        row = report.rows[0]
        self.assertEqual(row.evaluated_days, 10)
        self.assertEqual(row.full_days, 3)
        self.assertEqual(row.half_days, 1)
        self.assertEqual(row.short_under_half_days, 1)
        self.assertEqual(row.approved_leaves, 1)
        self.assertEqual(row.holidays, 1)
        self.assertEqual(row.week_offs, 1)
        self.assertEqual(row.absent_days, 1)
        self.assertEqual(row.missing_checkout_days, 1)
        self.assertEqual(row.payable_days, 6.5)
        self.assertEqual(row.unpaid_days, 3.5)
        self.assertEqual(row.payable_days + row.unpaid_days, row.evaluated_days)
        self.assertTrue(row.needs_review)
        self.assertEqual(row.review_status, "Needs Review")
        self.assertEqual(row.first_missing_date, date(2026, 10, 12))

        expected_codes = {
            date(2026, 10, 5): "P",
            date(2026, 10, 6): "H",
            date(2026, 10, 7): "S",
            date(2026, 10, 8): "L",
            date(2026, 10, 9): "HO",
            date(2026, 10, 10): "A",
            date(2026, 10, 11): "W",
            date(2026, 10, 12): "M",
            date(2026, 10, 13): "P",
            date(2026, 10, 14): "P",
        }
        for d, code in expected_codes.items():
            self.assertEqual(row.day_codes[d], code, f"Mismatch on {d}")

    def test_mid_month_joiner_and_future_days_are_not_marked_absent(self):
        """Days before date_joined and future days in current month are excluded from evaluated_days."""
        new_emp = User.objects.create_user(
            username="mid_joiner",
            email="mid@vaani.test",
            password="password123",
            role=User.Role.CALLER,
            first_name="Meera",
            last_name="Das",
            date_joined=timezone.make_aware(datetime(2026, 10, 10, 9, 0)),
        )
        # Evaluate on Oct 12 (Oct 13..31 are future)
        eval_now = timezone.make_aware(datetime(2026, 10, 12, 18, 0))
        self._add_session(new_emp, date(2026, 10, 10), hours=8.5)
        # Oct 11 is Sunday (WEEK_OFF)
        self._add_session(new_emp, date(2026, 10, 12), hours=8.5)

        report = build_payroll_attendance_report(
            user=self.admin,
            start_date=date(2026, 10, 1),
            end_date=date(2026, 10, 31),
            employee_id=new_emp.pk,
            now=eval_now,
        )
        row = report.rows[0]
        self.assertEqual(row.month_calendar_days, 31)
        self.assertEqual(row.evaluated_days, 3)  # Oct 10, Oct 11, Oct 12 only
        self.assertEqual(row.full_days, 2)
        self.assertEqual(row.week_offs, 1)
        self.assertEqual(row.absent_days, 0)
        self.assertEqual(row.payable_days, 3.0)
        self.assertEqual(row.unpaid_days, 0.0)
        self.assertEqual(row.day_codes[date(2026, 10, 5)], "-")
        self.assertEqual(row.day_codes[date(2026, 10, 25)], "-")

    # -------------------------------------------------------------------------
    # 2. RBAC & Finance/Accountant Visibility
    # -------------------------------------------------------------------------
    def test_accountant_can_view_all_employees_payroll_attendance_and_export(self):
        """Accountant role can view all employees in Monthly Payment Report and download Excel."""
        self.client.force_login(self.accountant)
        resp = self.client.get("/attendance/?view=payroll&month=2026-10")
        self.assertEqual(resp.status_code, 200)
        rows = resp.context["payroll_report"].rows
        emp_ids = {r.employee_id for r in rows}
        self.assertIn(self.emp_kol.pk, emp_ids)
        self.assertIn(self.emp_del.pk, emp_ids)

        # Accountant can also view individual employee attendance sheet
        resp_hist = self.client.get(f"/attendance/employee/{self.emp_kol.pk}/?month=2026-10")
        self.assertEqual(resp_hist.status_code, 200)

        # Accountant can download 3-sheet payroll Excel
        resp_xlsx = self.client.get("/attendance/?view=payroll&month=2026-10&export=xlsx")
        self.assertEqual(resp_xlsx.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(resp_xlsx.content))
        self.assertEqual(wb.sheetnames, ["Payment Summary", "Monthly Matrix", "Attendance Records"])

    def test_manager_and_regular_employee_scoping_enforced(self):
        """Manager is scoped strictly to assigned branch; regular employee sees only self."""
        # Manager (Kolkata branch only)
        self.client.force_login(self.manager)
        resp_mgr = self.client.get("/attendance/?view=payroll&month=2026-10")
        self.assertEqual(resp_mgr.status_code, 200)
        mgr_ids = {r.employee_id for r in resp_mgr.context["payroll_report"].rows}
        self.assertIn(self.emp_kol.pk, mgr_ids)
        self.assertNotIn(self.emp_del.pk, mgr_ids)

        # Regular employee trying to view another employee
        self.client.force_login(self.emp_kol)
        resp_emp = self.client.get(f"/attendance/?view=payroll&month=2026-10&employee={self.emp_del.pk}")
        self.assertEqual(resp_emp.status_code, 200)
        emp_rows = resp_emp.context["payroll_report"].rows
        self.assertEqual([r.employee_id for r in emp_rows], [self.emp_kol.pk])

    # -------------------------------------------------------------------------
    # 3. 3-Sheet Excel (.xlsx) & Payroll CSV Verification + Formula Protection
    # -------------------------------------------------------------------------
    def test_payroll_excel_workbook_structure_formulas_and_sanitization(self):
        """
        Verifies the 3-sheet Payment Excel workbook (.xlsx):
          - Sheet 1: 'Payment Summary' (active, frozen panes, AutoFilter, live SUM & Est. Net Pay formulas)
          - Sheet 2: 'Monthly Matrix' (31 day columns for Oct 2026 + Payable/Absent/Net Hrs rollups)
          - Sheet 3: 'Attendance Records' (full daily log)
          - Formula-injection names (=CMD...) sanitized with leading single quote
        """
        risky_emp = User.objects.create_user(
            username="formula_emp",
            email="formula@vaani.test",
            password="password123",
            role=User.Role.CALLER,
            first_name="=SUM(1,2)",
            last_name="Tester",
            date_joined=timezone.make_aware(datetime(2026, 1, 1, 9, 0)),
        )
        self._add_session(self.emp_kol, date(2026, 10, 5), hours=8.5)
        self._add_session(risky_emp, date(2026, 10, 5), hours=5.0)
        Payroll.objects.create(
            employee=self.emp_kol,
            month=date(2026, 10, 1),
            payment_date=date(2026, 11, 2),
            amount=Decimal("25000.00"),
            deduction_amount=Decimal("500.00"),
            deduction_reason="1 absent day",
            recorded_by=self.accountant,
        )

        self.client.force_login(self.admin)
        resp = self.client.get("/attendance/?export=payroll_xlsx&month=2026-10")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn('filename="attendance_payroll_2026-10.xlsx"', resp["Content-Disposition"])

        wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=False)
        self.assertEqual(wb.sheetnames, ["Payment Summary", "Monthly Matrix", "Attendance Records"])
        self.assertEqual(wb.active.title, "Payment Summary")

        # Verify Sheet 1: Payment Summary
        ws_sum = wb["Payment Summary"]
        self.assertEqual(ws_sum.freeze_panes, "D5")
        self.assertEqual(ws_sum.cell(row=4, column=1).value, "Emp ID")
        self.assertEqual(ws_sum.cell(row=4, column=17).value, "Payable Days")
        self.assertEqual(ws_sum.cell(row=4, column=21).value, "Base Salary (Enter)")
        self.assertEqual(ws_sum.cell(row=4, column=22).value, "Est. Net Pay")

        # Locate rows by username
        found_formula_emp = None
        found_kol_emp = None
        totals_row_idx = None
        for r_idx in range(5, ws_sum.max_row + 1):
            col1 = ws_sum.cell(row=r_idx, column=1).value
            if col1 == "TOTAL":
                totals_row_idx = r_idx
                break
            uname = ws_sum.cell(row=r_idx, column=3).value
            if uname == "formula_emp":
                found_formula_emp = r_idx
            elif uname == "emp_kol":
                found_kol_emp = r_idx

        self.assertIsNotNone(found_formula_emp)
        self.assertIsNotNone(found_kol_emp)
        self.assertIsNotNone(totals_row_idx)

        # Formula injection sanitized
        self.assertTrue(str(ws_sum.cell(row=found_formula_emp, column=2).value).startswith("'=SUM(1,2)"))
        # Payroll status reflects recorded payment
        self.assertIn("Paid (25000.00)", str(ws_sum.cell(row=found_kol_emp, column=20).value))
        # Est. Net Pay live formula present
        est_formula = str(ws_sum.cell(row=found_kol_emp, column=22).value)
        self.assertTrue(est_formula.startswith("=IF(ISNUMBER(U"))
        # Totals row uses live SUM formula for Payable Days (col Q)
        self.assertTrue(str(ws_sum.cell(row=totals_row_idx, column=17).value).startswith("=SUM(Q5:Q"))

        # Verify Sheet 2: Monthly Matrix (2 fixed + 31 days + 3 totals = 36 columns)
        ws_mat = wb["Monthly Matrix"]
        self.assertEqual(ws_mat.freeze_panes, "C5")
        self.assertEqual(ws_mat.cell(row=4, column=1).value, "Employee Name")
        self.assertEqual(ws_mat.cell(row=4, column=34).value, "Payable")
        self.assertEqual(ws_mat.cell(row=4, column=35).value, "Absent")
        self.assertEqual(ws_mat.cell(row=4, column=36).value, "Net Hrs")

        # Verify Sheet 3: Attendance Records
        ws_log = wb["Attendance Records"]
        self.assertEqual(ws_log.cell(row=1, column=1).value, "Employee ID")
        self.assertGreater(ws_log.max_row, 5)

    def test_payroll_csv_export_returns_utf8_bom_summary(self):
        """Payroll CSV export outputs UTF-8 BOM and one summary row per employee."""
        self.client.force_login(self.admin)
        resp = self.client.get("/attendance/?view=payroll&month=2026-10&export=csv")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp["Content-Type"].startswith("text/csv"))
        raw = resp.content.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(raw)))
        self.assertEqual(rows[0][0], "Emp ID")
        self.assertIn("Payable Days", rows[0])
        self.assertIn("Unpaid / LOP Days", rows[0])
        usernames = [r[2] for r in rows[1:]]
        self.assertIn("emp_kol", usernames)
        self.assertIn("emp_del", usernames)

    # -------------------------------------------------------------------------
    # 4. Simplified UI, Review Filter & Payroll Form Prefill Integration
    # -------------------------------------------------------------------------
    def test_needs_review_filter_and_payroll_form_prefill_integration(self):
        """Review filter isolates employees with missing checkout; payroll form prefills employee & month."""
        self._add_session(self.emp_kol, date(2026, 10, 5), completed=False)  # missing checkout
        self._add_session(self.emp_del, date(2026, 10, 5), hours=8.5)

        self.client.force_login(self.admin)
        resp = self.client.get("/attendance/?view=payroll&month=2026-10&review=1")
        self.assertEqual(resp.status_code, 200)
        emp_ids = [r.employee_id for r in resp.context["payroll_report"].rows]
        self.assertEqual(emp_ids, [self.emp_kol.pk])

        # Payroll payment recording page prefills employee & month and shows attendance summary
        resp_pay = self.client.get(f"/payroll/new/?employee={self.emp_kol.pk}&month=2026-10-01")
        self.assertEqual(resp_pay.status_code, 200)
        self.assertContains(resp_pay, "October 2026 Attendance Summary")
        self.assertContains(resp_pay, "Payable")
        self.assertContains(resp_pay, "Missing Out: 1")

        # Individual employee payment Excel export works cleanly
        resp_emp_xl = self.client.get(f"/attendance/employee/{self.emp_kol.pk}/?month=2026-10&export=payroll_xlsx")
        self.assertEqual(resp_emp_xl.status_code, 200)
        wb_emp = openpyxl.load_workbook(io.BytesIO(resp_emp_xl.content))
        self.assertEqual(wb_emp.sheetnames, ["Payment Summary", "Monthly Matrix", "Attendance Records"])
        # Exactly 1 employee row + header(4) + totals + guide
        ws_emp = wb_emp["Payment Summary"]
        self.assertEqual(ws_emp.cell(row=5, column=3).value, "emp_kol")
        self.assertEqual(ws_emp.cell(row=6, column=1).value, "TOTAL")
