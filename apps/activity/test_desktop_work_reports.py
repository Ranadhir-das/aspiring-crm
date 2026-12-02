"""Tests for phone-free Desktop Tracker work reports, projects, and early shift end requests."""

from datetime import timedelta
import uuid

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.activity.desktop_services import register_or_pair_desktop_device
from apps.activity.models import ActivityCategory
from apps.web.models import (
    AttendanceCorrectionRequest,
    AuditEvent,
    Project,
    ProjectDueDateExtensionRequest,
    ProjectWorkReport,
    WorkReport,
)


class DesktopWorkReportsApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.category = ActivityCategory.objects.create(
            name="Development",
            slug="development",
            is_active=True,
        )

        # Standard daily-report employee
        self.caller = User.objects.create_user(
            username="desktop_caller",
            email="caller@vaani.test",
            password="SecurePassword123!",
            role=User.Role.CALLER,
            desktop_tracking_enabled=True,
        )
        self.caller_dev, self.caller_token = register_or_pair_desktop_device(
            user=self.caller,
            device_uuid=str(uuid.uuid4()),
            machine_name="CALLER-PC-01",
            os_version="Windows 11",
            client_version="1.2.0",
        )

        # Project worker (IT)
        self.it_user = User.objects.create_user(
            username="desktop_it",
            email="it@vaani.test",
            password="SecurePassword123!",
            role=User.Role.IT,
            desktop_tracking_enabled=True,
        )
        self.it_dev, self.it_token = register_or_pair_desktop_device(
            user=self.it_user,
            device_uuid=str(uuid.uuid4()),
            machine_name="IT-PC-01",
            os_version="Windows 11",
            client_version="1.2.0",
        )

    def _auth_headers(self, token: str):
        return {"HTTP_X_DEVICE_TOKEN": token}

    def test_register_and_status_include_role_and_report_flag(self):
        reg_resp = self.client.post(
            "/api/v1/desktop-tracker/register/",
            {
                "device_uuid": str(uuid.uuid4()),
                "machine_name": "IT-PC-02",
                "username": "desktop_it",
                "password": "SecurePassword123!",
            },
            format="json",
        )
        self.assertEqual(reg_resp.status_code, 201)
        self.assertEqual(reg_resp.data["employee_role"], User.Role.IT)
        self.assertTrue(reg_resp.data["is_project_worker"])

        st_resp = self.client.get("/api/v1/desktop-tracker/status/", **self._auth_headers(self.caller_token))
        self.assertEqual(st_resp.status_code, 200)
        self.assertEqual(st_resp.data["employee_role"], User.Role.CALLER)
        self.assertFalse(st_resp.data["is_project_worker"])
        self.assertFalse(st_resp.data["today_work_report"]["submitted"])

    def test_standard_employee_daily_work_report_get_and_post(self):
        today_str = timezone.localdate().isoformat()
        res_get = self.client.get("/api/v1/desktop-tracker/work-reports/", **self._auth_headers(self.caller_token))
        self.assertEqual(res_get.status_code, 200)
        self.assertFalse(res_get.data["is_project_worker"])
        self.assertIsNone(res_get.data["today_report"])

        # Reject blank notes
        bad_resp = self.client.post(
            "/api/v1/desktop-tracker/work-reports/",
            {"date": today_str, "notes": ""},
            format="json",
            **self._auth_headers(self.caller_token),
        )
        self.assertEqual(bad_resp.status_code, 400)

        # Reject future date
        future_str = (timezone.localdate() + timedelta(days=2)).isoformat()
        fut_resp = self.client.post(
            "/api/v1/desktop-tracker/work-reports/",
            {"date": future_str, "notes": "Future work"},
            format="json",
            **self._auth_headers(self.caller_token),
        )
        self.assertEqual(fut_resp.status_code, 400)

        # Valid submission with work_links
        post_resp = self.client.post(
            "/api/v1/desktop-tracker/work-reports/",
            {
                "date": today_str,
                "notes": "Completed 42 follow-up calls and updated lead outcomes.",
                "work_links": ["https://vaaniapp.co.in/leads/"],
            },
            format="json",
            **self._auth_headers(self.caller_token),
        )
        self.assertEqual(post_resp.status_code, 201)
        self.assertTrue(WorkReport.objects.filter(employee=self.caller, date=today_str).exists())
        self.assertIn("https://vaaniapp.co.in/leads/", post_resp.data["report"]["work_links"])
        self.assertTrue(AuditEvent.objects.filter(actor=self.caller, category="REPORT", description__icontains="Desktop").exists())

        # Status heartbeat now reflects submitted report
        st_resp = self.client.get("/api/v1/desktop-tracker/status/", **self._auth_headers(self.caller_token))
        self.assertTrue(st_resp.data["today_work_report"]["submitted"])
        self.assertEqual(st_resp.data["today_work_report"]["id"], post_resp.data["id"])

    def test_project_worker_full_desktop_workflow(self):
        today = timezone.localdate()
        due_str = (today + timedelta(days=5)).isoformat()
        ext_str = (today + timedelta(days=10)).isoformat()

        # 1. Create a self-created project from Desktop
        proj_resp = self.client.post(
            "/api/v1/desktop-tracker/projects/",
            {
                "title": "Desktop Reporting Portal",
                "description": "Build desktop report submission flow",
                "due_date": due_str,
                "priority": "HIGH",
            },
            format="json",
            **self._auth_headers(self.it_token),
        )
        self.assertEqual(proj_resp.status_code, 201)
        project_id = proj_resp.data["id"]
        self.assertTrue(Project.objects.filter(pk=project_id, employee=self.it_user, self_created=True).exists())

        # 2. Submit a project-wise work report entry
        entry_uuid_1 = str(uuid.uuid4())
        rep_resp = self.client.post(
            "/api/v1/desktop-tracker/work-reports/",
            {
                "date": today.isoformat(),
                "project_reports": [
                    {
                        "entry_id": entry_uuid_1,
                        "client_entry_id": entry_uuid_1,
                        "project_id": project_id,
                        "project_name": "Desktop Reporting Portal",
                        "duration_minutes": 150,
                        "status": "In Progress",
                        "expected_completion_date": due_str,
                        "notes": "Built backend endpoints and desktop UI cards.",
                        "reference_link": "https://vaaniapp.co.in/app/",
                    }
                ],
            },
            format="json",
            **self._auth_headers(self.it_token),
        )
        self.assertEqual(rep_resp.status_code, 201)
        self.assertEqual(rep_resp.data["report"]["entries_count"], 1)
        self.assertEqual(rep_resp.data["report"]["total_project_minutes"], 150)
        self.assertTrue(
            ProjectWorkReport.objects.filter(
                project_id=project_id,
                employee=self.it_user,
                client_entry_id=entry_uuid_1,
                duration_minutes=150,
            ).exists()
        )

        # 3. Request due-date extension from Desktop
        ext_resp = self.client.post(
            f"/api/v1/desktop-tracker/projects/{project_id}/due-date-requests/",
            {
                "requested_due_date": ext_str,
                "reason": "Additional QA testing required for Windows packaging.",
            },
            format="json",
            **self._auth_headers(self.it_token),
        )
        self.assertEqual(ext_resp.status_code, 201)
        self.assertTrue(
            ProjectDueDateExtensionRequest.objects.filter(project_id=project_id, status="PENDING").exists()
        )

        # 4. Request completion review from Desktop
        comp_resp = self.client.post(
            f"/api/v1/desktop-tracker/projects/{project_id}/request-completion/",
            {},
            format="json",
            **self._auth_headers(self.it_token),
        )
        self.assertEqual(comp_resp.status_code, 200)
        self.assertEqual(comp_resp.data["status"], Project.Status.PENDING_REVIEW)

        # 5. GET /work-reports/ returns project + today_report + pending due-date request
        ws_resp = self.client.get("/api/v1/desktop-tracker/work-reports/", **self._auth_headers(self.it_token))
        self.assertEqual(ws_resp.status_code, 200)
        self.assertTrue(ws_resp.data["is_project_worker"])
        self.assertEqual(len(ws_resp.data["projects"]), 1)
        self.assertIsNotNone(ws_resp.data["projects"][0]["pending_due_date_request"])

    def test_desktop_early_shift_end_request(self):
        # Start shift on desktop first
        start_resp = self.client.post(
            "/api/v1/desktop-tracker/shift/start/",
            {"category_id": self.category.id},
            format="json",
            **self._auth_headers(self.it_token),
        )
        self.assertEqual(start_resp.status_code, 201)
        session_id = start_resp.data["session"]["id"]

        # Short reason rejected
        bad = self.client.post(
            "/api/v1/desktop-tracker/shift/early-end-request/",
            {"reason": "too short", "session_id": session_id},
            format="json",
            **self._auth_headers(self.it_token),
        )
        self.assertEqual(bad.status_code, 400)

        # Valid EARLY_SHIFT_END request succeeds
        ok = self.client.post(
            "/api/v1/desktop-tracker/shift/early-end-request/",
            {"reason": "Urgent family medical appointment approved by team lead.", "session_id": session_id},
            format="json",
            **self._auth_headers(self.it_token),
        )
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(ok.data["request"]["request_type"], "EARLY_SHIFT_END")
        self.assertTrue(
            AttendanceCorrectionRequest.objects.filter(
                employee=self.it_user,
                request_type="EARLY_SHIFT_END",
                status="PENDING",
            ).exists()
        )

        # Duplicate pending request blocked cleanly
        dup = self.client.post(
            "/api/v1/desktop-tracker/shift/early-end-request/",
            {"reason": "Submitting duplicate early end request for same day.", "session_id": session_id},
            format="json",
            **self._auth_headers(self.it_token),
        )
        self.assertEqual(dup.status_code, 400)

    def test_ineligible_employee_blocked_on_desktop_work_report_endpoints(self):
        self.caller.desktop_tracking_enabled = False
        self.caller.save(update_fields=["desktop_tracking_enabled"])

        for method, path, body in [
            ("get", "/api/v1/desktop-tracker/work-reports/", None),
            ("post", "/api/v1/desktop-tracker/work-reports/", {"notes": "hello"}),
            ("post", "/api/v1/desktop-tracker/projects/", {"title": "Test"}),
            ("post", "/api/v1/desktop-tracker/shift/early-end-request/", {"reason": "Need to leave early today"}),
        ]:
            fn = getattr(self.client, method)
            resp = fn(path, body, format="json", **self._auth_headers(self.caller_token)) if body is not None else fn(path, **self._auth_headers(self.caller_token))
            self.assertEqual(resp.status_code, 403, f"{method.upper()} {path} should return 403 for ineligible user")
