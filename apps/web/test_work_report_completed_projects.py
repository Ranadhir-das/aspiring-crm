"""Tests verifying COMPLETED projects are excluded from IT & Video Editor work reports."""

from datetime import timedelta
import uuid

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.activity.desktop_services import register_or_pair_desktop_device
from apps.web.models import Project, ProjectWorkReport


class WorkReportCompletedProjectExclusionTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.today = timezone.localdate()
        self.due_date = self.today + timedelta(days=7)

        self.it_user = User.objects.create_user(
            username="it_worker_test",
            email="it_worker@vaani.test",
            password="SecurePassword123!",
            role=User.Role.IT,
            desktop_tracking_enabled=True,
        )
        self.ve_user = User.objects.create_user(
            username="ve_worker_test",
            email="ve_worker@vaani.test",
            password="SecurePassword123!",
            role=User.Role.VIDEO_EDITOR,
            desktop_tracking_enabled=True,
        )

        self.it_active = Project.objects.create(
            title="Vaani App Active",
            employee=self.it_user,
            status=Project.Status.IN_PROGRESS,
            due_date=self.due_date,
        )
        self.it_pending_review = Project.objects.create(
            title="Quotation System Review",
            employee=self.it_user,
            status=Project.Status.PENDING_REVIEW,
            due_date=self.due_date,
        )
        self.it_completed = Project.objects.create(
            title="Innovation-crm",
            employee=self.it_user,
            status=Project.Status.COMPLETED,
            due_date=self.today - timedelta(days=10),
        )

        self.ve_active = Project.objects.create(
            title="Reels Campaign Dec",
            employee=self.ve_user,
            status=Project.Status.STARTED,
            due_date=self.due_date,
        )
        self.ve_completed = Project.objects.create(
            title="November Promo Video",
            employee=self.ve_user,
            status=Project.Status.COMPLETED,
            due_date=self.today - timedelta(days=15),
        )

    def test_it_work_report_project_list_excludes_completed_but_directory_keeps_them(self):
        self.client.force_authenticate(user=self.it_user)
        # Work-report picker endpoint strictly excludes COMPLETED
        res_wr = self.client.get("/api/v1/mobile/employee/projects/?for_work_report=1")
        self.assertEqual(res_wr.status_code, 200)
        ids_wr = {p["id"] for p in res_wr.data["projects"]}
        self.assertIn(self.it_active.id, ids_wr)
        self.assertIn(self.it_pending_review.id, ids_wr)
        self.assertNotIn(self.it_completed.id, ids_wr)

        # Standard project directory still returns COMPLETED projects for viewing
        res_all = self.client.get("/api/v1/mobile/employee/projects/")
        self.assertEqual(res_all.status_code, 200)
        ids_all = {p["id"] for p in res_all.data["projects"]}
        self.assertIn(self.it_completed.id, ids_all)

    def test_video_editor_work_report_project_list_excludes_completed(self):
        self.client.force_authenticate(user=self.ve_user)
        res_wr = self.client.get("/api/v1/mobile/employee/projects/?for_work_report=1")
        self.assertEqual(res_wr.status_code, 200)
        ids_wr = {p["id"] for p in res_wr.data["projects"]}
        self.assertIn(self.ve_active.id, ids_wr)
        self.assertNotIn(self.ve_completed.id, ids_wr)

    def test_submitting_work_report_against_completed_project_id_is_rejected(self):
        for user, completed_proj in [
            (self.it_user, self.it_completed),
            (self.ve_user, self.ve_completed),
        ]:
            self.client.force_authenticate(user=user)
            res = self.client.post(
                "/api/v1/mobile/employee/reports/",
                {
                    "date": self.today.isoformat(),
                    "project_reports": [
                        {
                            "entry_id": str(uuid.uuid4()),
                            "project_id": completed_proj.id,
                            "project_name": completed_proj.title,
                            "duration_minutes": 60,
                            "status": "In Progress",
                            "expected_completion_date": self.due_date.isoformat(),
                            "notes": "Attempting to log on completed project.",
                        }
                    ],
                },
                format="json",
            )
            self.assertEqual(res.status_code, 400, f"Expected 400 for {user.role}, got {res.status_code}: {res.data}")
            self.assertIn("completed", str(res.data).lower())
            self.assertFalse(ProjectWorkReport.objects.filter(project=completed_proj).exists())

    def test_unlinked_work_report_name_does_not_auto_link_completed_project(self):
        self.client.force_authenticate(user=self.it_user)
        res = self.client.post(
            "/api/v1/mobile/employee/reports/",
            {
                "date": self.today.isoformat(),
                "project_reports": [
                    {
                        "entry_id": str(uuid.uuid4()),
                        "project_name": self.it_completed.title,
                        "duration_minutes": 45,
                        "status": "In Progress",
                        "expected_completion_date": self.due_date.isoformat(),
                        "notes": "Follow-up maintenance notes.",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(ProjectWorkReport.objects.filter(project=self.it_completed).exists())

    def test_desktop_work_report_endpoint_exposes_non_completed_work_report_projects(self):
        self.client.force_authenticate(user=None)
        _, dev_token = register_or_pair_desktop_device(
            user=self.ve_user,
            device_uuid=str(uuid.uuid4()),
            machine_name="VE-PC-01",
            os_version="Windows 11",
            client_version="1.4.0",
        )
        res = self.client.get(
            "/api/v1/desktop-tracker/work-reports/",
            HTTP_X_DEVICE_TOKEN=dev_token,
        )
        self.assertEqual(res.status_code, 200)
        all_ids = {p["id"] for p in res.data["projects"]}
        wr_ids = {p["id"] for p in res.data["work_report_projects"]}
        self.assertIn(self.ve_completed.id, all_ids)
        self.assertIn(self.ve_active.id, wr_ids)
        self.assertNotIn(self.ve_completed.id, wr_ids)
