from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.notifications.models import Notification
from apps.web.models import AuditEvent, Project, ProjectDueDateExtensionRequest


class ProjectDueDateExtensionTests(TestCase):
    def setUp(self):
        self.superadmin = User.objects.create_user(
            'superadmin-ext', role='SUPER_ADMIN', is_superuser=True, is_staff=True
        )
        self.admin = User.objects.create_user('admin-ext', role='ADMIN', is_staff=True)
        self.manager = User.objects.create_user('manager-ext', role='MANAGER')
        self.it_emp = User.objects.create_user('it-emp-ext', role='IT', first_name='Aarav')
        self.video_emp = User.objects.create_user('video-emp-ext', role='VIDEO_EDITOR', first_name='Meera')
        self.caller = User.objects.create_user('caller-ext', role='CALLER')

        self.today = timezone.localdate()
        self.it_project = Project.objects.create(
            title='CRM Mobile Dialer Upgrade',
            description='Improve call reliability and sync speed.',
            employee=self.it_emp,
            created_by=self.admin,
            assigned_by=self.admin,
            due_date=self.today + timedelta(days=3),
            priority=Project.Priority.HIGH,
            status=Project.Status.IN_PROGRESS,
        )
        self.video_project = Project.objects.create(
            title='Admissions Campaign Reels Batch',
            description='Edit 8 promotional reels.',
            employee=self.video_emp,
            created_by=self.admin,
            assigned_by=self.admin,
            due_date=self.today - timedelta(days=2),  # overdue project
            priority=Project.Priority.URGENT,
            status=Project.Status.STARTED,
        )

    def _api_client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    # =========================================================================
    # 1. Mobile API: Request, Visibility, Validation & Cancel
    # =========================================================================

    @patch('apps.notifications.services.send_push_to_user')
    def test_it_and_video_editor_can_request_due_date_extension_via_mobile_api(self, mock_push):
        it_client = self._api_client(self.it_emp)
        new_date = self.today + timedelta(days=8)

        with self.captureOnCommitCallbacks(execute=True):
            res = it_client.post(
                reverse('mobile-employee-project-due-date-requests', args=[self.it_project.pk]),
                {'requested_due_date': new_date.isoformat(), 'reason': 'Waiting on API vendor sandbox keys.'},
                format='json',
            )

        self.assertEqual(res.status_code, 201)
        payload = res.json()
        self.assertEqual(payload['project_id'], self.it_project.pk)
        self.assertEqual(payload['request']['status'], 'PENDING')
        self.assertEqual(payload['request']['requested_due_date'], new_date.isoformat())
        self.assertEqual(payload['request']['current_due_date'], self.it_project.due_date.isoformat())

        # Audit event logged with project #{pk}
        self.assertTrue(
            AuditEvent.objects.filter(
                category='PROJECT',
                description__icontains=f'project #{self.it_project.pk}',
            ).exists()
        )

        # Management notified in-app, employee not notified for own request
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin, type=Notification.Type.PROJECT_DUE_DATE
            ).exists()
        )
        self.assertFalse(
            Notification.objects.filter(
                recipient=self.it_emp, type=Notification.Type.PROJECT_DUE_DATE
            ).exists()
        )

        # Visible in Mobile Home, Projects List, and Project Detail
        home_res = it_client.get('/api/v1/mobile/employee/')
        self.assertEqual(home_res.status_code, 200)
        home_proj = next(p for p in home_res.json()['projects'] if p['id'] == self.it_project.pk)
        self.assertTrue(home_proj['can_request_due_date_extension'])
        self.assertEqual(home_proj['pending_due_date_request']['requested_due_date'], new_date.isoformat())

        list_res = it_client.get(reverse('mobile-employee-projects'))
        self.assertEqual(list_res.status_code, 200)
        list_proj = next(p for p in list_res.json()['projects'] if p['id'] == self.it_project.pk)
        self.assertEqual(list_proj['pending_due_date_request']['status'], 'PENDING')

        detail_res = it_client.get(reverse('mobile-employee-project-detail', args=[self.it_project.pk]))
        self.assertEqual(detail_res.status_code, 200)
        self.assertEqual(len(detail_res.json()['due_date_requests']), 1)

        # Video editor with overdue project can request today or later
        vid_client = self._api_client(self.video_emp)
        res_vid = vid_client.post(
            reverse('mobile-employee-project-due-date-requests', args=[self.video_project.pk]),
            {'requested_due_date': (self.today + timedelta(days=2)).isoformat(), 'reason': 'Client color grading revisions.'},
            format='json',
        )
        self.assertEqual(res_vid.status_code, 201)

    def test_extension_request_validations_and_duplicate_block(self):
        client = self._api_client(self.it_emp)
        url = reverse('mobile-employee-project-due-date-requests', args=[self.it_project.pk])

        # 1. Past date rejected
        res_past = client.post(
            url,
            {'requested_due_date': (self.today - timedelta(days=1)).isoformat(), 'reason': 'Backdate test'},
            format='json',
        )
        self.assertEqual(res_past.status_code, 400)

        # 2. Same or earlier than current due_date rejected
        res_same = client.post(
            url,
            {'requested_due_date': self.it_project.due_date.isoformat(), 'reason': 'Same date'},
            format='json',
        )
        self.assertEqual(res_same.status_code, 400)

        # 3. Empty reason rejected
        res_empty = client.post(
            url,
            {'requested_due_date': (self.today + timedelta(days=6)).isoformat(), 'reason': '   '},
            format='json',
        )
        self.assertEqual(res_empty.status_code, 400)

        # 4. Valid submission succeeds
        res_ok = client.post(
            url,
            {'requested_due_date': (self.today + timedelta(days=6)).isoformat(), 'reason': 'Need 3 more days for QA.'},
            format='json',
        )
        self.assertEqual(res_ok.status_code, 201)
        req_id = res_ok.json()['request']['id']

        # 5. Second concurrent pending request rejected
        res_dup = client.post(
            url,
            {'requested_due_date': (self.today + timedelta(days=10)).isoformat(), 'reason': 'Another try'},
            format='json',
        )
        self.assertEqual(res_dup.status_code, 400)

        # 6. Cancel pending request frees the project for a new request
        del_url = reverse('mobile-employee-project-due-date-request-detail', args=[self.it_project.pk, req_id])
        res_cancel = client.delete(del_url)
        self.assertEqual(res_cancel.status_code, 200)
        self.assertEqual(res_cancel.json()['request']['status'], 'CANCELLED')

        res_new = client.post(
            url,
            {'requested_due_date': (self.today + timedelta(days=9)).isoformat(), 'reason': 'Updated estimate.'},
            format='json',
        )
        self.assertEqual(res_new.status_code, 201)

    def test_terminal_project_and_unauthorized_user_blocked(self):
        completed_proj = Project.objects.create(
            title='Done Project',
            employee=self.it_emp,
            due_date=self.today + timedelta(days=2),
            status=Project.Status.COMPLETED,
        )
        it_client = self._api_client(self.it_emp)
        res_done = it_client.post(
            reverse('mobile-employee-project-due-date-requests', args=[completed_proj.pk]),
            {'requested_due_date': (self.today + timedelta(days=5)).isoformat(), 'reason': 'Late ask'},
            format='json',
        )
        self.assertEqual(res_done.status_code, 400)

        # Other employee cannot access IT employee's project
        vid_client = self._api_client(self.video_emp)
        res_other = vid_client.post(
            reverse('mobile-employee-project-due-date-requests', args=[self.it_project.pk]),
            {'requested_due_date': (self.today + timedelta(days=7)).isoformat(), 'reason': 'Intrusion'},
            format='json',
        )
        self.assertEqual(res_other.status_code, 404)

    # =========================================================================
    # 2. Admin Approval, Admin Adjusted-Date Approval, Rejection & Direct Adjust
    # =========================================================================

    @patch('apps.notifications.services.send_push_to_user')
    def test_admin_approves_exact_and_adjusted_due_date_requests(self, mock_push):
        it_client = self._api_client(self.it_emp)
        admin_client = self._api_client(self.admin)

        requested = self.today + timedelta(days=10)
        res_req = it_client.post(
            reverse('mobile-employee-project-due-date-requests', args=[self.it_project.pk]),
            {'requested_due_date': requested.isoformat(), 'reason': 'Extra integration testing needed.'},
            format='json',
        )
        req_id = res_req.json()['request']['id']

        # Admin approves with an ADJUSTED due date (7 days instead of 10)
        adjusted = self.today + timedelta(days=7)
        with self.captureOnCommitCallbacks(execute=True):
            res_rev = admin_client.post(
                reverse('mobile-employee-project-due-date-request-review', args=[self.it_project.pk, req_id]),
                {
                    'action': 'APPROVE',
                    'approved_due_date': adjusted.isoformat(),
                    'review_note': 'Approved through Friday sprint cutoff.',
                },
                format='json',
            )
        self.assertEqual(res_rev.status_code, 200)
        self.it_project.refresh_from_db()
        self.assertEqual(self.it_project.due_date, adjusted)

        ext = ProjectDueDateExtensionRequest.objects.get(pk=req_id)
        self.assertEqual(ext.status, ProjectDueDateExtensionRequest.Status.APPROVED)
        self.assertEqual(ext.approved_due_date, adjusted)
        self.assertTrue(ext.was_adjusted)
        self.assertEqual(ext.reviewed_by, self.admin)

        # Employee receives notification
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.it_emp,
                type=Notification.Type.PROJECT_DUE_DATE,
            ).exists()
        )

    def test_admin_reject_requires_note_and_preserves_due_date(self):
        original_due = self.it_project.due_date
        ext = ProjectDueDateExtensionRequest.objects.create(
            project=self.it_project,
            requested_by=self.it_emp,
            current_due_date=original_due,
            requested_due_date=self.today + timedelta(days=12),
            reason='Want extra buffer.',
        )
        admin_client = self._api_client(self.admin)
        review_url = reverse('mobile-employee-project-due-date-request-review', args=[self.it_project.pk, ext.pk])

        # Missing note rejected
        res_missing = admin_client.post(review_url, {'action': 'REJECT', 'review_note': ''}, format='json')
        self.assertEqual(res_missing.status_code, 400)

        # With note succeeds and keeps original due date
        res_ok = admin_client.post(
            review_url,
            {'action': 'REJECT', 'review_note': 'Client launch date is fixed.'},
            format='json',
        )
        self.assertEqual(res_ok.status_code, 200)
        self.it_project.refresh_from_db()
        ext.refresh_from_db()
        self.assertEqual(self.it_project.due_date, original_due)
        self.assertEqual(ext.status, ProjectDueDateExtensionRequest.Status.REJECTED)
        self.assertEqual(ext.review_note, 'Client launch date is fixed.')

    @patch('apps.notifications.services.send_push_to_user')
    def test_admin_direct_due_date_adjustment_and_auto_resolution(self, mock_push):
        # 1. Direct adjustment with NO request (even on project with unset due date)
        no_due_proj = Project.objects.create(
            title='Unscheduled Video Edit',
            employee=self.video_emp,
            status=Project.Status.ASSIGNED,
            due_date=None,
        )
        admin_client = self._api_client(self.admin)
        target_date = self.today + timedelta(days=5)
        with self.captureOnCommitCallbacks(execute=True):
            res_set = admin_client.post(
                reverse('mobile-employee-project-adjust-due-date', args=[no_due_proj.pk]),
                {'due_date': target_date.isoformat(), 'reason': 'Aligned with campaign launch.'},
                format='json',
            )
        self.assertEqual(res_set.status_code, 200)
        no_due_proj.refresh_from_db()
        self.assertEqual(no_due_proj.due_date, target_date)

        # Unchanged date rejected
        res_same = admin_client.post(
            reverse('mobile-employee-project-adjust-due-date', args=[no_due_proj.pk]),
            {'due_date': target_date.isoformat()},
            format='json',
        )
        self.assertEqual(res_same.status_code, 400)

        # 2. Direct adjustment while a pending request exists auto-resolves it cleanly
        ext = ProjectDueDateExtensionRequest.objects.create(
            project=self.it_project,
            requested_by=self.it_emp,
            current_due_date=self.it_project.due_date,
            requested_due_date=self.today + timedelta(days=14),
            reason='Need more time.',
        )
        direct_date = self.today + timedelta(days=9)
        res_direct = admin_client.post(
            reverse('mobile-employee-project-adjust-due-date', args=[self.it_project.pk]),
            {'due_date': direct_date.isoformat(), 'reason': 'Compromise deadline set by admin.'},
            format='json',
        )
        self.assertEqual(res_direct.status_code, 200)
        self.it_project.refresh_from_db()
        ext.refresh_from_db()
        self.assertEqual(self.it_project.due_date, direct_date)
        self.assertEqual(ext.status, ProjectDueDateExtensionRequest.Status.APPROVED)
        self.assertEqual(ext.approved_due_date, direct_date)
        self.assertTrue(ext.was_adjusted)

    def test_role_and_self_review_enforcement(self):
        ext = ProjectDueDateExtensionRequest.objects.create(
            project=self.it_project,
            requested_by=self.it_emp,
            current_due_date=self.it_project.due_date,
            requested_due_date=self.today + timedelta(days=8),
            reason='Needs extra QA.',
        )
        for non_mgmt in [self.it_emp, self.video_emp, self.caller]:
            c = self._api_client(non_mgmt)
            r1 = c.post(
                reverse('mobile-employee-project-due-date-request-review', args=[self.it_project.pk, ext.pk]),
                {'action': 'APPROVE'},
                format='json',
            )
            self.assertEqual(r1.status_code, 403)
            r2 = c.post(
                reverse('mobile-employee-project-adjust-due-date', args=[self.it_project.pk]),
                {'due_date': (self.today + timedelta(days=10)).isoformat()},
                format='json',
            )
            self.assertEqual(r2.status_code, 403)

        # Admin cannot self-approve own extension request (neither via review nor via adjust bypass)
        admin_own_proj = Project.objects.create(
            title='Admin Self Task',
            employee=self.admin,
            due_date=self.today + timedelta(days=2),
            status=Project.Status.IN_PROGRESS,
        )
        own_ext = ProjectDueDateExtensionRequest.objects.create(
            project=admin_own_proj,
            requested_by=self.admin,
            current_due_date=admin_own_proj.due_date,
            requested_due_date=self.today + timedelta(days=6),
            reason='Self request',
        )
        admin_client = self._api_client(self.admin)
        r_self_rev = admin_client.post(
            reverse('mobile-employee-project-due-date-request-review', args=[admin_own_proj.pk, own_ext.pk]),
            {'action': 'APPROVE'},
            format='json',
        )
        self.assertEqual(r_self_rev.status_code, 403)
        r_self_adj = admin_client.post(
            reverse('mobile-employee-project-adjust-due-date', args=[admin_own_proj.pk]),
            {'due_date': (self.today + timedelta(days=7)).isoformat()},
            format='json',
        )
        self.assertEqual(r_self_adj.status_code, 403)

        # Super Admin CAN approve it
        sa_client = self._api_client(self.superadmin)
        r_sa = sa_client.post(
            reverse('mobile-employee-project-due-date-request-review', args=[admin_own_proj.pk, own_ext.pk]),
            {'action': 'APPROVE'},
            format='json',
        )
        self.assertEqual(r_sa.status_code, 200)

    # =========================================================================
    # 3. CRM Web Views & Responsive Native Dialog Templates
    # =========================================================================

    def test_crm_web_projects_and_detail_full_extension_and_adjust_flow(self):
        # Employee submits request via web UI
        self.client.force_login(self.it_emp)
        req_date = self.today + timedelta(days=11)
        res_req = self.client.post(
            reverse('web:project-due-date-request', args=[self.it_project.pk]),
            {'requested_due_date': req_date.isoformat(), 'reason': 'Backend migration dependency.'},
            follow=True,
        )
        self.assertEqual(res_req.status_code, 200)
        self.assertContains(res_req, 'Pending Due-Date Extension Request')
        ext = ProjectDueDateExtensionRequest.objects.get(project=self.it_project, status='PENDING')

        # Admin sees it on /projects/ list with metric & extension filter
        self.client.force_login(self.admin)
        res_list = self.client.get(reverse('web:projects') + '?extension=PENDING')
        self.assertEqual(res_list.status_code, 200)
        self.assertContains(res_list, 'Due Date Requests')
        self.assertContains(res_list, self.it_project.title)
        self.assertNotContains(res_list, self.video_project.title)
        self.assertContains(res_list, '<dialog id="projectsReviewExtDialog" class="ws-dialog" closedby="any"')

        # Admin opens project detail and sees native dialogs + pending banner
        res_detail = self.client.get(reverse('web:project-detail', args=[self.it_project.pk]))
        self.assertEqual(res_detail.status_code, 200)
        self.assertContains(res_detail, 'Review Due Date Request')
        self.assertContains(res_detail, 'Adjust Due Date')
        self.assertContains(res_detail, '<dialog id="dueDateReviewDialog" class="ws-dialog" closedby="any"')
        self.assertContains(res_detail, 'project-detail-grid')

        # Admin approves with adjusted date via web POST
        adj_date = self.today + timedelta(days=9)
        res_approve = self.client.post(
            reverse('web:project-due-date-review', args=[self.it_project.pk, ext.pk]),
            {
                'action': 'APPROVE',
                'approved_due_date': adj_date.isoformat(),
                'review_note': 'Approved with 6-day extension.',
            },
            follow=True,
        )
        self.assertEqual(res_approve.status_code, 200)
        self.it_project.refresh_from_db()
        self.assertEqual(self.it_project.due_date, adj_date)
        self.assertContains(res_approve, 'Approved (Adjusted)')
        # Audit event appears in Project Audit Trail
        self.assertContains(res_approve, f'project #{self.it_project.pk}')

        # Admin directly adjusts due date via web POST
        final_date = self.today + timedelta(days=15)
        res_adj = self.client.post(
            reverse('web:project-adjust-due-date', args=[self.it_project.pk]),
            {'due_date': final_date.isoformat(), 'reason': 'Client pushed milestone.'},
            follow=True,
        )
        self.assertEqual(res_adj.status_code, 200)
        self.it_project.refresh_from_db()
        self.assertEqual(self.it_project.due_date, final_date)
        self.assertContains(res_adj, 'Project due date updated')
