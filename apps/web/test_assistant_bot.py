"""Comprehensive test suite for Vaani CRM Floating AI Search Bot & Voice Assistant."""
from datetime import timedelta
import io
import json

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
import openpyxl

from apps.accounts.models import User
from apps.activity.models import DesktopDailySummary, DesktopDevice, WorkSession
from apps.calls.models import Call, CallRecording
from apps.followups.models import FollowUp
from apps.leads.models import Admission, Lead
from apps.web.models import Expense, Project, WorkReport


class VaaniAssistantBotTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="admin_bot",
            password="Password@123",
            first_name="Vikram",
            last_name="Mehta",
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.priya_sharma = User.objects.create_user(
            username="priya_sharma",
            password="Password@123",
            first_name="Priya",
            last_name="Sharma",
            role=User.Role.CALLER,
            is_active=True,
        )
        self.priya_nair = User.objects.create_user(
            username="priya_nair",
            password="Password@123",
            first_name="Priya",
            last_name="Nair",
            role=User.Role.CALLER,
            is_active=True,
        )
        self.amit = User.objects.create_user(
            username="amit_verma",
            password="Password@123",
            first_name="Amit",
            last_name="Verma",
            role=User.Role.CALLER,
            is_active=True,
        )
        self.employee = User.objects.create_user(
            username="neha_emp",
            password="Password@123",
            first_name="Neha",
            last_name="Gupta",
            role=User.Role.EMPLOYEE,
            is_active=True,
        )

        self.now = timezone.now()
        self.today = timezone.localdate()

        # Leads
        self.lead_hot = Lead.objects.create(
            name="Rohan Kapoor",
            phone="9876543210",
            status=Lead.Status.INTERESTED,
            ai_score=92,
            ai_temperature=Lead.Temperature.HOT,
            assigned_caller=self.priya_sharma,
            source="Website",
        )
        self.lead_nair = Lead.objects.create(
            name="Ananya Singh",
            phone="9876500001",
            status=Lead.Status.INTERESTED,
            ai_score=74,
            ai_temperature=Lead.Temperature.WARM,
            assigned_caller=self.priya_nair,
            source="Meta Ads",
        )
        self.lead_amit = Lead.objects.create(
            name="Karan Patel",
            phone="9811122233",
            status=Lead.Status.PENDING,
            ai_score=35,
            ai_temperature=Lead.Temperature.COLD,
            assigned_caller=self.amit,
        )
        self.lead_unassigned = Lead.objects.create(
            name="Simran Kaur",
            phone="9822233344",
            status=Lead.Status.PENDING,
            assigned_caller=None,
        )

        # Calls today & yesterday
        self.call_priya_sharma_today = Call.objects.create(
            lead=self.lead_hot,
            caller=self.priya_sharma,
            phone_number=self.lead_hot.phone,
            direction=Call.Direction.OUTBOUND,
            started_at=self.now - timedelta(minutes=30),
            ended_at=self.now - timedelta(minutes=25),
            duration_seconds=300,
            outcome=Call.Outcome.INTERESTED,
            notes="Asked for MBBS fee sheet",
        )
        self.call_priya_sharma_inbound = Call.objects.create(
            lead=self.lead_hot,
            caller=self.priya_sharma,
            phone_number=self.lead_hot.phone,
            direction=Call.Direction.INBOUND,
            started_at=self.now - timedelta(minutes=15),
            ended_at=self.now - timedelta(minutes=12),
            duration_seconds=180,
            outcome=Call.Outcome.CALL_BACK,
            notes="Incoming inquiry from parent",
        )
        self.call_priya_nair_today = Call.objects.create(
            lead=self.lead_nair,
            caller=self.priya_nair,
            phone_number=self.lead_nair.phone,
            direction=Call.Direction.OUTBOUND,
            started_at=self.now - timedelta(minutes=20),
            duration_seconds=210,
            outcome=Call.Outcome.INTERESTED,
            notes="Interested in Russia intake",
        )
        self.call_amit_yesterday = Call.objects.create(
            lead=self.lead_amit,
            caller=self.amit,
            phone_number=self.lead_amit.phone,
            direction=Call.Direction.OUTBOUND,
            started_at=self.now - timedelta(days=1),
            duration_seconds=60,
            outcome=Call.Outcome.NO_ANSWER,
        )

        # Recording with AI insights
        self.recording = CallRecording.objects.create(
            call=self.call_priya_sharma_today,
            file="call-recordings/test.m4a",
            duration_seconds=300,
            file_size=50000,
            sha256="a" * 64,
            transcript_status=CallRecording.TranscriptStatus.COMPLETED,
            ai_summary="Student is ready to apply for MBBS if hostel budget fits.",
            ai_sentiment=CallRecording.Sentiment.POSITIVE,
            ai_objections=["Hostel budget concern"],
        )

        # Follow-ups
        self.overdue_fu = FollowUp.objects.create(
            lead=self.lead_hot,
            caller=self.priya_sharma,
            phone_number=self.lead_hot.phone,
            scheduled_at=self.now - timedelta(hours=3),
            status=FollowUp.Status.PENDING,
            notes="Share brochure",
        )

        # Admission
        self.admission = Admission.objects.create(
            lead=self.lead_hot,
            caller=self.priya_sharma,
            course="MBBS",
            college="Kazan Federal",
            admission_date=self.today,
            fees=250000,
        )

        # WorkSession, PC tracking, WorkReport, Project, Expense
        WorkSession.objects.create(
            user=self.priya_sharma,
            date=self.today,
            started_at=self.now - timedelta(hours=4),
            status=WorkSession.Status.ACTIVE,
        )
        DesktopDevice.objects.create(
            user=self.priya_sharma,
            device_uuid="pc-priya-01",
            machine_name="PRIYA-WIN11",
            auth_token_hash="b" * 64,
            is_active=True,
            is_revoked=False,
            last_seen_at=self.now - timedelta(minutes=1),
        )
        DesktopDailySummary.objects.create(
            user=self.priya_sharma,
            date=self.today,
            total_active_seconds=10800,
            total_idle_seconds=600,
        )
        WorkReport.objects.create(
            employee=self.employee,
            date=self.today,
            notes="Completed website lead integration check.",
        )
        Project.objects.create(
            title="Q4 Brochure Revamp",
            employee=self.employee,
            due_date=self.today - timedelta(days=1),
            status=Project.Status.IN_PROGRESS,
        )
        Expense.objects.create(
            employee=self.admin,
            category="Office Belonging",
            amount=4500,
            date=self.today,
            description="Router replacement",
        )

    def _ask(self, message: str, context: dict | None = None, current_path: str = "/dashboard/"):
        return self.client.post(
            reverse("web:assistant-query"),
            data=json.dumps({"message": message, "context": context or {}, "current_path": current_path}),
            content_type="application/json",
        )

    def test_widget_renders_on_authenticated_crm_pages_and_blocks_anonymous(self):
        # Anonymous users cannot hit endpoints
        resp_anon = self.client.get(reverse("web:assistant-bootstrap"))
        self.assertEqual(resp_anon.status_code, 302)

        self.client.force_login(self.admin)
        dash = self.client.get(reverse("web:dashboard"))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, 'id="vaani-ai-fab"')
        self.assertContains(dash, 'id="vaani-ai-panel"')
        self.assertContains(dash, 'popover="manual"')
        self.assertContains(dash, 'assistant-bot.js')

    def test_exact_user_example_excel_interested_leads_calls_today_by_any_employee(self):
        """User prompt: 'give me a excel file of interested leads calls to day by any employee'."""
        self.client.force_login(self.admin)
        resp = self._ask("give me a excel file of interested leads calls to day by any employee")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()

        self.assertEqual(data["intent"], "calls_report")
        self.assertFalse(data["needs_clarification"])
        # Includes both Priya Sharma's calls on interested lead (2) + Priya Nair's interested call (1) = 3
        self.assertIn("3", data["reply"])
        self.assertTrue(len(data["downloads"]) >= 1)

        # Download the signed Excel file and verify it is a valid .xlsx workbook!
        dl_url = data["downloads"][0]["url"]
        dl_resp = self.client.get(dl_url)
        self.assertEqual(dl_resp.status_code, 200)
        self.assertIn("spreadsheetml.sheet", dl_resp["Content-Type"])
        wb = openpyxl.load_workbook(io.BytesIO(dl_resp.content))
        ws = wb.active
        # 1 header row + 3 matching call rows
        self.assertEqual(ws.max_row, 4)

        # Also offers 1-tap per-employee filter chips!
        chip_labels = [s["label"] for s in data["suggestions"]]
        self.assertTrue(any("Priya Sharma" in lbl for lbl in chip_labels))

    def test_ambiguous_employee_clarification_then_excel_download(self):
        """Asking for 'Priya' triggers clarification between Priya Sharma and Priya Nair; choosing resolves cleanly."""
        self.client.force_login(self.admin)

        turn1 = self._ask("give me excel of interested calls today by Priya").json()
        self.assertTrue(turn1["needs_clarification"])
        self.assertEqual(turn1["intent"], "clarify_employee")
        self.assertTrue(any("Priya Sharma" in s["label"] for s in turn1["suggestions"]))
        self.assertTrue(any("Priya Nair" in s["label"] for s in turn1["suggestions"]))

        # Turn 2: select Priya Nair using pending_context
        turn2 = self._ask(f"Priya Nair #{self.priya_nair.pk}", context=turn1["pending_context"]).json()
        self.assertEqual(turn2["intent"], "calls_report")
        self.assertFalse(turn2["needs_clarification"])
        self.assertIn("Priya Nair", turn2["reply"])
        self.assertEqual(len(turn2["downloads"]), 1)

        dl_resp = self.client.get(turn2["downloads"][0]["url"])
        self.assertEqual(dl_resp.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(dl_resp.content))
        ws = wb.active
        # 1 header + 1 call by Priya Nair
        self.assertEqual(ws.max_row, 2)
        self.assertEqual(ws.cell(row=2, column=9).value, "Ananya Singh")

    def test_vague_excel_request_triggers_clarification_and_followup_executes(self):
        self.client.force_login(self.admin)
        turn1 = self._ask("give me an excel file").json()
        self.assertTrue(turn1["needs_clarification"])
        self.assertEqual(turn1["intent"], "clarify_report")
        self.assertTrue(len(turn1["suggestions"]) >= 4)

        turn2 = self._ask("hot AI leads", context=turn1["pending_context"]).json()
        self.assertEqual(turn2["intent"], "leads_search")
        self.assertEqual(len(turn2["downloads"]), 1)
        dl_resp = self.client.get(turn2["downloads"][0]["url"])
        self.assertEqual(dl_resp.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(dl_resp.content))
        self.assertEqual(wb.active.max_row, 2)  # header + 1 hot lead (Rohan Kapoor)

    def test_hinglish_and_devanagari_voice_commands(self):
        self.client.force_login(self.admin)
        resp = self._ask("aaj ke interested calls ka excel do").json()
        self.assertEqual(resp["intent"], "calls_report")
        self.assertTrue(len(resp["downloads"]) >= 1)

        resp_dev = self._ask("आज के इंटरेस्टेड कॉल्स का एक्सेल दो").json()
        self.assertEqual(resp_dev["intent"], "calls_report")
        self.assertTrue(len(resp_dev["downloads"]) >= 1)
        self.assertEqual(self.client.get(resp_dev["downloads"][0]["url"]).status_code, 200)

    def test_navigation_forwarding_and_auto_navigate(self):
        self.client.force_login(self.admin)
        data = self._ask("open call recordings").json()
        self.assertEqual(data["intent"], "navigate")
        self.assertIsNotNone(data["auto_navigate"])
        self.assertEqual(data["auto_navigate"]["url"], reverse("web:call-recordings"))

        # Attendance payment page navigation
        att_nav = self._ask("take me to monthly payment attendance").json()
        self.assertIsNotNone(att_nav["auto_navigate"])
        self.assertIn("/attendance/", att_nav["auto_navigate"]["url"])

    def test_monthly_payroll_attendance_3_sheet_excel_download(self):
        self.client.force_login(self.admin)
        data = self._ask("give me monthly payment attendance excel report").json()
        self.assertEqual(data["intent"], "attendance_report")
        self.assertEqual(len(data["downloads"]), 1)

        dl_resp = self.client.get(data["downloads"][0]["url"])
        self.assertEqual(dl_resp.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(dl_resp.content))
        self.assertEqual(wb.sheetnames, ["Payment Summary", "Monthly Matrix", "Attendance Records"])

    def test_recordings_followups_admissions_pc_reports_projects_finance(self):
        self.client.force_login(self.admin)

        rec = self._ask("show recordings with objections").json()
        self.assertEqual(rec["intent"], "recordings_search")
        self.assertEqual(len(rec["items"]), 1)
        self.assertEqual(self.client.get(rec["downloads"][0]["url"]).status_code, 200)

        fu = self._ask("show overdue follow-ups").json()
        self.assertEqual(fu["intent"], "followups_report")
        self.assertEqual(self.client.get(fu["downloads"][0]["url"]).status_code, 200)

        adm = self._ask("admissions this month excel").json()
        self.assertEqual(adm["intent"], "admissions_report")
        self.assertEqual(self.client.get(adm["downloads"][0]["url"]).status_code, 200)

        pc = self._ask("who is online on pc today").json()
        self.assertEqual(pc["intent"], "pc_tracking")
        self.assertEqual(self.client.get(pc["downloads"][0]["url"]).status_code, 200)

        wr = self._ask("work reports today").json()
        self.assertEqual(wr["intent"], "work_reports")
        self.assertEqual(self.client.get(wr["downloads"][0]["url"]).status_code, 200)

        proj = self._ask("show overdue projects").json()
        self.assertEqual(proj["intent"], "projects_report")
        self.assertEqual(self.client.get(proj["downloads"][0]["url"]).status_code, 200)

        fin = self._ask("finance summary this month").json()
        self.assertEqual(fin["intent"], "finance_summary")
        self.assertIn("4,500", fin["reply"])

        # Phone global search
        phone_hit = self._ask("9876543210").json()
        self.assertTrue(any(i["title"] == "Rohan Kapoor" for i in phone_hit["items"]))

    def test_strict_rbac_isolation_and_export_token_binding(self):
        # 1. Admin generates a signed Excel download URL for all interested calls
        self.client.force_login(self.admin)
        admin_resp = self._ask("excel of interested leads calls today").json()
        admin_dl_url = admin_resp["downloads"][0]["url"]

        # 2. Caller (Priya Nair) CANNOT reuse Admin's export token -> HTTP 403!
        self.client.force_login(self.priya_nair)
        hijack = self.client.get(admin_dl_url)
        self.assertEqual(hijack.status_code, 403)

        # 3. Caller CANNOT query another caller's calls ("by Priya Sharma")
        cross_emp = self._ask("interested calls today by Amit").json()
        self.assertEqual(cross_emp["intent"], "restricted")

        # 4. Caller querying "my interested calls today" ONLY sees their own lead (Ananya Singh), never Priya Sharma's (Rohan Kapoor)
        own = self._ask("excel of my interested calls today").json()
        self.assertEqual(own["intent"], "calls_report")
        dl_own = self.client.get(own["downloads"][0]["url"])
        self.assertEqual(dl_own.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(dl_own.content))
        ws = wb.active
        self.assertEqual(ws.max_row, 2)
        self.assertEqual(ws.cell(row=2, column=9).value, "Ananya Singh")

        # 5. Caller CANNOT view Finance Summary
        fin_blocked = self._ask("show finance summary this month").json()
        self.assertIn("restricted", fin_blocked["reply"].lower())
        self.assertNotIn("4,500", fin_blocked["reply"])

        # 6. Non-calling Employee CANNOT access leads or calls
        self.client.force_login(self.employee)
        emp_calls = self._ask("show calls today").json()
        self.assertEqual(len(emp_calls["downloads"]), 0)
        self.assertIn("calling workspace", emp_calls["reply"].lower())

        # 7. Tampered token rejected with 403
        tampered = self.client.get(reverse("web:assistant-export") + "?token=tampered-invalid-token")
        self.assertEqual(tampered.status_code, 403)

    def test_followup_refinements_and_employee_profile_lookup(self):
        self.client.force_login(self.admin)

        # Turn 1: Calls today by Priya Sharma (2 calls: 1 Out, 1 In)
        t1 = self._ask("show calls today by Priya Sharma").json()
        self.assertEqual(t1["intent"], "calls_report")
        self.assertIn("2", t1["reply"])

        # Turn 2: Short refinement -> "only incoming"
        t2 = self._ask("only incoming", context=t1["pending_context"]).json()
        self.assertEqual(t2["intent"], "calls_report")
        self.assertIn("1 incoming", t2["reply"])

        # Turn 3: Short refinement -> "download excel"
        t3 = self._ask("download excel", context=t2["pending_context"]).json()
        self.assertEqual(t3["intent"], "calls_report")
        self.assertEqual(len(t3["downloads"]), 1)
        dl = self.client.get(t3["downloads"][0]["url"])
        self.assertEqual(dl.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(dl.content))
        self.assertEqual(wb.active.max_row, 2)  # header + 1 incoming call

        # Employee profile lookup
        emp = self._ask("tell me about Priya Sharma").json()
        self.assertEqual(emp["intent"], "employee_lookup")
        self.assertIn("Priya Sharma", emp["reply"])
        self.assertTrue(any(a["url"] == reverse("web:caller-detail", args=[self.priya_sharma.pk]) for a in emp["actions"]))

    def _create_putul_fixture(self):
        putul = User.objects.create_user(
            username="putul_mondal",
            password="Password@123",
            first_name="Putul",
            last_name="Mondal",
            role=User.Role.CALLER,
            is_active=True,
        )
        for i in range(3):
            Lead.objects.create(
                name=f"Pending Candidate {i + 1}",
                phone=f"983000010{i}",
                status=Lead.Status.PENDING,
                preferred_course=Lead.Course.MBBS if i < 2 else Lead.Course.BDS,
                assigned_caller=putul,
            )
        int_lead = Lead.objects.create(
            name="Interested Putul Lead",
            phone="9830000199",
            status=Lead.Status.INTERESTED,
            assigned_caller=putul,
        )
        cb_lead = Lead.objects.create(
            name="Callback Putul Lead",
            phone="9830000198",
            status=Lead.Status.CALL_BACK,
            assigned_caller=putul,
        )
        # 2 calls today for Putul (should NOT be returned when asking for "total pending calls")
        for i in range(2):
            Call.objects.create(
                lead=int_lead,
                caller=putul,
                phone_number=int_lead.phone,
                direction=Call.Direction.INBOUND,
                started_at=self.now - timedelta(minutes=10 + i),
                duration_seconds=45,
                outcome=Call.Outcome.INTERESTED,
            )
        # 1 pending follow-up callback for Putul
        FollowUp.objects.create(
            lead=cb_lead,
            caller=putul,
            phone_number=cb_lead.phone,
            scheduled_at=self.now - timedelta(hours=1),
            status=FollowUp.Status.PENDING,
            notes="Evening callback",
        )
        return putul

    def test_pending_calls_of_employee_routes_to_pending_leads_not_todays_calls(self):
        """
        Regression test for exact user screenshot prompt:
        'total pending calls of putul mondal' must return Pending Leads (3), NOT Today's calls (2),
        and also surface pending follow-up callbacks & today's calls in the cross-domain summary.
        """
        putul = self._create_putul_fixture()
        self.client.force_login(self.admin)

        for prompt in [
            "total pending calls of putul mondal",
            "pending calls of putul",
            "left to call for putul mondal",
            "remaining calls of putul mondal",
            "putul mondal ke baki calls",
        ]:
            with self.subTest(prompt=prompt):
                data = self._ask(prompt, current_path="/leads/").json()
                self.assertEqual(data["intent"], "leads_search")
                self.assertFalse(data["needs_clarification"])
                self.assertIn("3 pending leads", data["reply"])
                self.assertIn("5", data["reply"])  # out of 5 total assigned leads
                self.assertIn("1 pending follow-up", data["reply"])
                self.assertIn("2 calls completed today", data["reply"])
                pills = {p["label"]: p["value"] for p in data["summary_pills"]}
                self.assertEqual(pills.get("Pending Leads"), "3")
                self.assertEqual(pills.get("Total Assigned"), "5")
                self.assertEqual(pills.get("Pending Callbacks"), "1")
                self.assertEqual(pills.get("Calls Today"), "2")
                self.assertTrue(any(f"status=PENDING" in a["url"] and f"owner={putul.pk}" in a["url"] for a in data["actions"]))

        # Verify signed Excel downloads ONLY the 3 pending leads of Putul Mondal!
        first = self._ask("total pending calls of putul mondal").json()
        dl_resp = self.client.get(first["downloads"][0]["url"])
        self.assertEqual(dl_resp.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(dl_resp.content))
        self.assertEqual(wb.active.max_row, 4)  # 1 header + 3 pending leads

    def test_overdue_and_scheduled_calls_route_to_followups_not_call_logs(self):
        self._create_putul_fixture()
        self.client.force_login(self.admin)
        for prompt in [
            "overdue calls of priya sharma",
            "pending callbacks of putul mondal",
            "scheduled calls",
            "callbacks due today",
        ]:
            with self.subTest(prompt=prompt):
                data = self._ask(prompt).json()
                self.assertEqual(data["intent"], "followups_report")

    def test_lead_status_phrases_containing_call_and_compound_course_search(self):
        putul = self._create_putul_fixture()
        self.client.force_login(self.admin)

        # "call back leads" must go to leads_search (CALL_BACK), NOT calls_report!
        cb = self._ask("call back leads of putul mondal").json()
        self.assertEqual(cb["intent"], "leads_search")
        self.assertIn("1 call back leads", cb["reply"])

        # Compound filter: pending + MBBS + Putul Mondal -> exactly 2 leads (not 3!)
        mbbs = self._ask("pending MBBS leads of putul mondal").json()
        self.assertEqual(mbbs["intent"], "leads_search")
        self.assertIn("2 pending leads", mbbs["reply"])
        self.assertIn("mbbs", mbbs["reply"].lower())
        dl = self.client.get(mbbs["downloads"][0]["url"])
        wb = openpyxl.load_workbook(io.BytesIO(dl.content))
        self.assertEqual(wb.active.max_row, 3)  # header + 2 MBBS pending leads
        self.assertTrue(any(f"owner={putul.pk}" in a["url"] and "q=mbbs" in a["url"].lower() for a in mbbs["actions"]))

    def test_total_calls_uses_all_time_and_zero_today_hints_all_time(self):
        self.client.force_login(self.admin)

        # Amit has 0 calls today, 1 call yesterday -> "total calls of amit" must return All time (1), not 0 today!
        tot = self._ask("total calls of amit").json()
        self.assertEqual(tot["intent"], "calls_report")
        self.assertIn("1 calls", tot["reply"])
        self.assertIn("All time", tot["reply"])
        self.assertIn("0 today", tot["reply"])

        # Without "total", "calls by amit" defaults to Today (0) and hints All time (1)!
        tod = self._ask("calls by amit").json()
        self.assertEqual(tod["intent"], "calls_report")
        self.assertIn("1", tod["reply"])
        self.assertIn("all time", tod["reply"].lower())
        self.assertTrue(any(s["prompt"] == "All time" for s in tod["suggestions"]))

    def test_caller_wise_pending_leads_breakdown_and_ranking(self):
        self._create_putul_fixture()
        self.client.force_login(self.admin)

        data = self._ask("who has most pending leads").json()
        self.assertEqual(data["intent"], "leads_search")
        self.assertIsNotNone(data["table"])
        self.assertEqual(data["table"]["headers"][0], "Caller")
        # Putul Mondal has 3 pending leads > Amit (1) -> ranked #1
        self.assertEqual(data["table"]["rows"][0]["cells"][0]["text"], "Putul Mondal")
        self.assertEqual(data["table"]["rows"][0]["cells"][1]["text"], "3")
        self.assertIn("Putul Mondal", data["reply"])

    def test_multiturn_employee_switch_status_refinement_and_intent_carryover(self):
        self._create_putul_fixture()
        self.client.force_login(self.admin)

        # Turn 1: Putul Mondal's pending calls (3 pending leads)
        t1 = self._ask("total pending calls of putul mondal").json()
        self.assertEqual(t1["intent"], "leads_search")
        self.assertIn("3 pending leads", t1["reply"])

        # Turn 2: Short employee switch -> "what about amit?" -> 1 pending lead for Amit!
        t2 = self._ask("what about amit", context=t1["pending_context"]).json()
        self.assertEqual(t2["intent"], "leads_search")
        self.assertIn("Amit Verma", t2["reply"])
        self.assertIn("1 pending leads", t2["reply"])

        # Turn 3: Intent switch with employee carryover -> "what about followups?" (on Putul context)
        t3 = self._ask("what about followups?", context=t1["pending_context"]).json()
        self.assertEqual(t3["intent"], "followups_report")
        self.assertIn("Putul Mondal", t3["reply"])
        self.assertIn("1 pending follow-up", t3["reply"])

        # Turn 4: Status/temperature refinement -> "only hot" after general leads query
        l1 = self._ask("show all leads").json()
        l2 = self._ask("only hot", context=l1["pending_context"]).json()
        self.assertEqual(l2["intent"], "leads_search")
        self.assertIn("1 Hot AI", l2["reply"])

    def test_current_path_context_awareness(self):
        self.client.force_login(self.admin)

        # On /follow-ups/, asking "how many pending for priya sharma" resolves to followups_report
        fu_ctx = self._ask("how many pending for priya sharma", current_path="/follow-ups/").json()
        self.assertEqual(fu_ctx["intent"], "followups_report")

        # On /leads/, asking "how many pending for priya sharma" resolves to leads_search
        ld_ctx = self._ask("how many pending for priya sharma", current_path="/leads/").json()
        self.assertEqual(ld_ctx["intent"], "leads_search")


