from datetime import timedelta
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.accounts.models import CallerSession, User
from apps.notifications.models import Notification
from apps.web.models import Project, ProjectDueDateExtensionRequest


class ITTeamLeadTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='admin_it_test',
            email='admin_it@vaani.com',
            password='Password123!',
            role=User.Role.ADMIN,
        )
        self.manager = User.objects.create_user(
            username='manager_it_test',
            email='manager_it@vaani.com',
            password='Password123!',
            role=User.Role.MANAGER,
        )
        self.it_lead = User.objects.create_user(
            username='it_lead',
            first_name='Aarav',
            last_name='Lead',
            email='lead@vaani.com',
            password='Password123!',
            role=User.Role.IT,
            is_it_team_lead=True,
        )
        self.it_member = User.objects.create_user(
            username='it_member',
            first_name='Riya',
            last_name='Dev',
            email='riya@vaani.com',
            password='Password123!',
            role=User.Role.IT,
            manager=self.it_lead,
        )
        self.other_it = User.objects.create_user(
            username='other_it',
            first_name='Kabir',
            last_name='Unassigned',
            email='kabir@vaani.com',
            password='Password123!',
            role=User.Role.IT,
            manager=self.manager,
        )
        self.video_editor = User.objects.create_user(
            username='video_ed',
            first_name='Neha',
            last_name='Edit',
            email='neha@vaani.com',
            password='Password123!',
            role=User.Role.VIDEO_EDITOR,
            manager=self.manager,
        )
        self.caller = User.objects.create_user(
            username='caller_user',
            first_name='Vikram',
            last_name='Call',
            email='vikram@vaani.com',
            password='Password123!',
            role=User.Role.CALLER,
            manager=self.manager,
        )

        self.client = Client()

    def _mobile_client(self, user):
        token, _ = Token.objects.get_or_create(user=user)
        CallerSession.objects.create(
            caller=user,
            verified_at=timezone.now(),
            expires_at=timezone.now() + timedelta(hours=8),
        )
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')
        return api

    # ------------------------------------------------------------------
    # 1. Admin Configuration & Team Member Assignment
    # ------------------------------------------------------------------
    def test_admin_can_configure_it_team_lead_and_assign_team_members(self):
        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse('web:employee-edit', args=[self.it_lead.pk]),
            {
                'first_name': 'Aarav',
                'last_name': 'Lead',
                'email': 'lead@vaani.com',
                'phone': '',
                'designation': 'Senior Tech Lead',
                'role': User.Role.IT,
                'manager': self.manager.pk,
                'is_active': 'on',
                'is_it_team_lead': 'on',
                'it_team_members': [str(self.it_member.pk), str(self.other_it.pk)],
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.it_lead.refresh_from_db()
        self.it_member.refresh_from_db()
        self.other_it.refresh_from_db()
        self.assertTrue(self.it_lead.is_it_team_lead)
        self.assertEqual(self.it_member.manager_id, self.it_lead.pk)
        self.assertEqual(self.other_it.manager_id, self.it_lead.pk)

        # Removing other_it from it_team_members unassigns them cleanly
        resp2 = self.client.post(
            reverse('web:employee-edit', args=[self.it_lead.pk]),
            {
                'first_name': 'Aarav',
                'last_name': 'Lead',
                'email': 'lead@vaani.com',
                'phone': '',
                'designation': 'Senior Tech Lead',
                'role': User.Role.IT,
                'manager': self.manager.pk,
                'is_active': 'on',
                'is_it_team_lead': 'on',
                'it_team_members': [str(self.it_member.pk)],
            },
        )
        self.assertEqual(resp2.status_code, 302)
        self.other_it.refresh_from_db()
        self.assertIsNone(self.other_it.manager_id)

    def test_cannot_assign_it_team_lead_as_manager_of_non_it_employee(self):
        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse('web:employee-edit', args=[self.caller.pk]),
            {
                'first_name': 'Vikram',
                'last_name': 'Call',
                'email': 'vikram@vaani.com',
                'phone': '',
                'designation': '',
                'role': User.Role.CALLER,
                'manager': self.it_lead.pk,
                'is_active': 'on',
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'An IT Team Lead can only be assigned as Reporting Manager for IT employees.')
        self.caller.refresh_from_db()
        self.assertEqual(self.caller.manager_id, self.manager.pk)

    def test_role_change_away_from_it_clears_team_lead_and_reports(self):
        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse('web:employee-edit', args=[self.it_lead.pk]),
            {
                'first_name': 'Aarav',
                'last_name': 'Lead',
                'email': 'lead@vaani.com',
                'phone': '',
                'designation': '',
                'role': User.Role.EMPLOYEE,
                'manager': self.manager.pk,
                'is_active': 'on',
                'is_it_team_lead': 'on',
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.it_lead.refresh_from_db()
        self.it_member.refresh_from_db()
        self.assertFalse(self.it_lead.is_it_team_lead)
        self.assertIsNone(self.it_member.manager_id)

    # ------------------------------------------------------------------
    # 2. Web CRM Project Assignment & Visibility Scoping
    # ------------------------------------------------------------------
    def test_it_team_lead_can_assign_project_only_to_assigned_it_members(self):
        self.client.force_login(self.it_lead)
        due = (timezone.localdate() + timedelta(days=5)).isoformat()

        # Assign to assigned IT team member -> succeeds + sends notification
        resp = self.client.post(
            reverse('web:project-new'),
            {
                'title': 'CRM GraphQL Cache Layer',
                'description': 'Implement Redis caching for lead list.',
                'employee': self.it_member.pk,
                'due_date': due,
                'priority': Project.Priority.HIGH,
            },
        )
        self.assertEqual(resp.status_code, 302)
        proj = Project.objects.get(title='CRM GraphQL Cache Layer')
        self.assertEqual(proj.employee_id, self.it_member.pk)
        self.assertEqual(proj.assigned_by_id, self.it_lead.pk)
        self.assertEqual(proj.created_by_id, self.it_lead.pk)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.it_member,
                type=Notification.Type.PROJECT_ASSIGNED,
            ).exists()
        )

        # Attempt to assign to unassigned IT employee -> rejected by form
        resp_other = self.client.post(
            reverse('web:project-new'),
            {
                'title': 'Unauthorized IT Task',
                'description': 'Should fail',
                'employee': self.other_it.pk,
                'due_date': due,
                'priority': Project.Priority.MEDIUM,
            },
        )
        self.assertEqual(resp_other.status_code, 200)
        self.assertFalse(Project.objects.filter(title='Unauthorized IT Task').exists())

        # Attempt to assign to non-IT employee -> rejected by form
        resp_ve = self.client.post(
            reverse('web:project-new'),
            {
                'title': 'Unauthorized Video Task',
                'description': 'Should fail',
                'employee': self.video_editor.pk,
                'due_date': due,
                'priority': Project.Priority.MEDIUM,
            },
        )
        self.assertEqual(resp_ve.status_code, 200)
        self.assertFalse(Project.objects.filter(title='Unauthorized Video Task').exists())

    def test_regular_it_member_cannot_access_project_assign_page(self):
        self.client.force_login(self.it_member)
        resp = self.client.get(reverse('web:project-new'))
        self.assertEqual(resp.status_code, 403)

    def test_it_team_lead_projects_list_and_detail_scoping(self):
        own_proj = Project.objects.create(title='Lead Own Task', employee=self.it_lead, assigned_by=self.admin)
        team_proj = Project.objects.create(title='Riya Backend API', employee=self.it_member, assigned_by=self.it_lead)
        other_it_proj = Project.objects.create(title='Kabir Secret Task', employee=self.other_it, assigned_by=self.admin)
        ve_proj = Project.objects.create(title='Promo Video Cut', employee=self.video_editor, assigned_by=self.admin)

        self.client.force_login(self.it_lead)
        resp = self.client.get(reverse('web:projects'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('Lead Own Task', html)
        self.assertIn('Riya Backend API', html)
        self.assertNotIn('Kabir Secret Task', html)
        self.assertNotIn('Promo Video Cut', html)
        self.assertIn('Assign project', html)

        # Scope=team shows team project only
        team_resp = self.client.get(reverse('web:projects') + '?scope=team')
        team_html = team_resp.content.decode('utf-8')
        self.assertIn('Riya Backend API', team_html)
        self.assertNotIn('Lead Own Task', team_html)

        # Scope=mine shows own project only
        mine_resp = self.client.get(reverse('web:projects') + '?scope=mine')
        mine_html = mine_resp.content.decode('utf-8')
        self.assertIn('Lead Own Task', mine_html)
        self.assertNotIn('Riya Backend API', mine_html)

        # Detail access: allowed for own + team, 404 for unassigned IT and Video Editor
        self.assertEqual(self.client.get(reverse('web:project-detail', args=[own_proj.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('web:project-detail', args=[team_proj.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('web:project-detail', args=[other_it_proj.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('web:project-detail', args=[ve_proj.pk])).status_code, 404)

        # No privilege escalation into Admin/Manager pages
        self.assertEqual(self.client.get(reverse('web:employees')).status_code, 403)
        self.assertEqual(self.client.get(reverse('web:leads')).status_code, 403)

    # ------------------------------------------------------------------
    # 3. Review, Reopen, Due-Date Extensions & Separation of Duties
    # ------------------------------------------------------------------
    def test_it_team_lead_full_team_review_reopen_and_due_date_powers(self):
        today = timezone.localdate()
        team_proj = Project.objects.create(
            title='Payment Webhook Refactor',
            employee=self.it_member,
            assigned_by=self.it_lead,
            created_by=self.it_lead,
            due_date=today + timedelta(days=3),
            status=Project.Status.PENDING_REVIEW,
        )

        # Team member requests due-date extension -> IT Team Lead gets notified
        self.client.force_login(self.it_member)
        with self.captureOnCommitCallbacks(execute=True):
            ext_resp = self.client.post(
                reverse('web:project-due-date-request', args=[team_proj.pk]),
                {
                    'requested_due_date': (today + timedelta(days=7)).isoformat(),
                    'reason': 'Need 4 more days for end-to-end testing',
                },
            )
        self.assertEqual(ext_resp.status_code, 302)
        ext_req = ProjectDueDateExtensionRequest.objects.get(project=team_proj)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.it_lead,
                type=Notification.Type.PROJECT_DUE_DATE,
            ).exists()
        )

        # IT Team Lead approves due-date extension with adjusted date
        self.client.force_login(self.it_lead)
        adjusted_date = (today + timedelta(days=6)).isoformat()
        rev_ext = self.client.post(
            reverse('web:project-due-date-review', args=[team_proj.pk, ext_req.pk]),
            {
                'action': 'APPROVE',
                'approved_due_date': adjusted_date,
                'review_note': 'Approved through Tuesday release freeze.',
            },
        )
        self.assertEqual(rev_ext.status_code, 302)
        team_proj.refresh_from_db()
        ext_req.refresh_from_db()
        self.assertEqual(ext_req.status, ProjectDueDateExtensionRequest.Status.APPROVED)
        self.assertEqual(team_proj.due_date.isoformat(), adjusted_date)

        # IT Team Lead directly adjusts due date
        direct_date = (today + timedelta(days=8)).isoformat()
        adj_resp = self.client.post(
            reverse('web:project-adjust-due-date', args=[team_proj.pk]),
            {'due_date': direct_date, 'reason': 'Client QA shifted'},
        )
        self.assertEqual(adj_resp.status_code, 302)
        team_proj.refresh_from_db()
        self.assertEqual(team_proj.due_date.isoformat(), direct_date)

        # IT Team Lead approves completion
        rev_resp = self.client.post(
            reverse('web:project-review', args=[team_proj.pk]),
            {'action': 'APPROVE', 'comments': 'Clean PR and passing tests.'},
        )
        self.assertEqual(rev_resp.status_code, 302)
        team_proj.refresh_from_db()
        self.assertEqual(team_proj.status, Project.Status.COMPLETED)
        self.assertEqual(team_proj.reviewed_by_id, self.it_lead.pk)

        # IT Team Lead reopens completed team project
        reopen_resp = self.client.post(
            reverse('web:project-reopen', args=[team_proj.pk]),
            {'reopen_reason': 'Add retry metrics dashboard'},
        )
        self.assertEqual(reopen_resp.status_code, 302)
        team_proj.refresh_from_db()
        self.assertEqual(team_proj.status, Project.Status.IN_PROGRESS)

    def test_it_team_lead_cannot_self_approve_or_touch_other_teams(self):
        today = timezone.localdate()
        own_proj = Project.objects.create(
            title='Lead Self Project',
            employee=self.it_lead,
            assigned_by=self.admin,
            due_date=today + timedelta(days=2),
            status=Project.Status.PENDING_REVIEW,
        )
        other_proj = Project.objects.create(
            title='Other IT Member Project',
            employee=self.other_it,
            assigned_by=self.admin,
            due_date=today + timedelta(days=2),
            status=Project.Status.PENDING_REVIEW,
        )
        other_completed = Project.objects.create(
            title='Other IT Completed',
            employee=self.other_it,
            assigned_by=self.admin,
            status=Project.Status.COMPLETED,
        )

        self.client.force_login(self.it_lead)

        # Cannot self-approve own project completion
        self.client.post(
            reverse('web:project-review', args=[own_proj.pk]),
            {'action': 'APPROVE', 'comments': 'Self approve attempt'},
        )
        own_proj.refresh_from_db()
        self.assertEqual(own_proj.status, Project.Status.PENDING_REVIEW)

        # Cannot adjust own due date
        own_adj = self.client.post(
            reverse('web:project-adjust-due-date', args=[own_proj.pk]),
            {'due_date': (today + timedelta(days=10)).isoformat(), 'reason': 'Self extend'},
        )
        self.assertEqual(own_adj.status_code, 403)

        # Cannot review or reopen unassigned IT employee's projects
        self.assertEqual(
            self.client.post(
                reverse('web:project-review', args=[other_proj.pk]),
                {'action': 'APPROVE', 'comments': 'Cross-team attempt'},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse('web:project-reopen', args=[other_completed.pk]),
                {'reopen_reason': 'Cross-team reopen'},
            ).status_code,
            403,
        )

    def test_revoking_it_team_lead_immediately_revokes_access(self):
        team_proj = Project.objects.create(
            title='Revocation Check Project',
            employee=self.it_member,
            assigned_by=self.it_lead,
        )
        self.it_lead.is_it_team_lead = False
        self.it_lead.save(update_fields=['is_it_team_lead'])

        self.client.force_login(self.it_lead)
        self.assertEqual(self.client.get(reverse('web:project-new')).status_code, 403)
        self.assertEqual(self.client.get(reverse('web:project-detail', args=[team_proj.pk])).status_code, 404)

    # ------------------------------------------------------------------
    # 4. REST API Parity
    # ------------------------------------------------------------------
    def test_mobile_api_supports_it_team_lead_assignment_and_reviews(self):
        api = self._mobile_client(self.it_lead)
        today = timezone.localdate()

        # Home endpoint exposes is_it_team_lead and it_team_members
        home_resp = api.get('/api/v1/mobile/employee/')
        self.assertEqual(home_resp.status_code, 200)
        self.assertTrue(home_resp.data['is_it_team_lead'])
        self.assertEqual([m['id'] for m in home_resp.data['it_team_members']], [self.it_member.pk])

        # POST /projects/ with team member employee_id -> 201 ASSIGNED
        create_resp = api.post(
            '/api/v1/mobile/employee/projects/',
            {
                'title': 'API Assigned IT Sprint',
                'description': 'Build analytics sync job',
                'employee_id': self.it_member.pk,
                'due_date': (today + timedelta(days=4)).isoformat(),
                'priority': 'HIGH',
            },
            format='json',
        )
        self.assertEqual(create_resp.status_code, 201)
        self.assertFalse(create_resp.data['self_created'])
        self.assertEqual(create_resp.data['status'], Project.Status.ASSIGNED)
        self.assertEqual(create_resp.data['employee_id'], self.it_member.pk)
        proj_id = create_resp.data['id']

        # POST /projects/ for unassigned IT employee -> 403
        blocked_resp = api.post(
            '/api/v1/mobile/employee/projects/',
            {
                'title': 'Cross Team API Task',
                'employee_id': self.other_it.pk,
            },
            format='json',
        )
        self.assertEqual(blocked_resp.status_code, 403)

        # Team member requests completion -> IT Team Lead approves via API
        proj = Project.objects.get(pk=proj_id)
        proj.status = Project.Status.PENDING_REVIEW
        proj.save(update_fields=['status'])

        review_resp = api.post(
            f'/api/v1/mobile/employee/projects/{proj_id}/review-completion/',
            {'action': 'APPROVE', 'comments': 'Great work via API'},
            format='json',
        )
        self.assertEqual(review_resp.status_code, 200)
        proj.refresh_from_db()
        self.assertEqual(proj.status, Project.Status.COMPLETED)

    # ------------------------------------------------------------------
    # 5. Notification Bell, Completion Notifications & Workspace UI
    # ------------------------------------------------------------------
    def test_completion_request_review_reopen_notifications_and_topbar_bell(self):
        today = timezone.localdate()
        team_proj = Project.objects.create(
            title='Cloud Backup Scheduler',
            employee=self.it_member,
            assigned_by=self.it_lead,
            created_by=self.it_lead,
            due_date=today + timedelta(days=3),
            status=Project.Status.IN_PROGRESS,
        )

        # 1. Team member requests completion -> IT Team Lead & Admin both get PROJECT_COMPLETION notification
        self.client.force_login(self.it_member)
        with self.captureOnCommitCallbacks(execute=True):
            req_resp = self.client.post(
                reverse('web:project-update', args=[team_proj.pk]),
                {'status': Project.Status.PENDING_REVIEW},
            )
        self.assertEqual(req_resp.status_code, 302)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.it_lead,
                type=Notification.Type.PROJECT_COMPLETION,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin,
                type=Notification.Type.PROJECT_COMPLETION,
            ).exists()
        )

        # 2. Team member also requests due-date extension -> IT Team Lead notified
        with self.captureOnCommitCallbacks(execute=True):
            ext_resp = self.client.post(
                reverse('web:project-due-date-request', args=[team_proj.pk]),
                {
                    'requested_due_date': (today + timedelta(days=6)).isoformat(),
                    'reason': 'Waiting for S3 IAM credentials',
                },
            )
        self.assertEqual(ext_resp.status_code, 302)

        # 3. IT Team Lead loads /employee/ -> topbar notification bell is visible with BOTH live requests
        self.client.force_login(self.it_lead)
        emp_resp = self.client.get(reverse('web:employee-home'))
        self.assertEqual(emp_resp.status_code, 200)
        emp_html = emp_resp.content.decode('utf-8')
        self.assertIn('id="notif-toggle"', emp_html)
        self.assertIn('Approve completion: Cloud Backup Scheduler', emp_html)
        self.assertIn('Due-date extension: Cloud Backup Scheduler', emp_html)
        # Shift CSS + JS loaded properly & IT Team Lead workspace polish present
        self.assertIn('shift-controls.css', emp_html)
        self.assertIn('shift-controller.js', emp_html)
        self.assertIn('IT · Team Lead', emp_html)
        self.assertIn('Team Operations &amp; Approval Queue', emp_html)
        # Caller-only links hidden from IT Team Lead
        self.assertNotIn('Feedback Statistics', emp_html)
        self.assertNotIn('href="/performance/"', emp_html)

        # 4. IT Team Lead reviews (NEEDS_CHANGES) -> IT member receives notification
        with self.captureOnCommitCallbacks(execute=True):
            rev_resp = self.client.post(
                reverse('web:project-review', args=[team_proj.pk]),
                {'action': 'NEEDS_CHANGES', 'comments': 'Add unit test for retry backoff.'},
            )
        self.assertEqual(rev_resp.status_code, 302)
        member_notif = Notification.objects.filter(
            recipient=self.it_member,
            type=Notification.Type.PROJECT_COMPLETION,
        ).first()
        self.assertIsNotNone(member_notif)
        self.assertIn('Revisions Requested', member_notif.title)
        self.assertIn('retry backoff', member_notif.body)

        # 5. Member loads /employee/ -> sees notification bell with unread review update, then marks all read
        self.client.force_login(self.it_member)
        member_resp = self.client.get(reverse('web:employee-home'))
        self.assertEqual(member_resp.status_code, 200)
        member_html = member_resp.content.decode('utf-8')
        self.assertIn('id="notif-toggle"', member_html)
        self.assertIn('Revisions Requested: Cloud Backup Scheduler', member_html)

        mark_resp = self.client.post(
            reverse('web:notifications-mark-read'),
            {'notif_id': str(member_notif.pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(mark_resp.status_code, 200)
        self.assertTrue(mark_resp.json()['ok'])
        member_notif.refresh_from_db()
        self.assertTrue(member_notif.is_read)

        # 6. Projects & Assign Project pages render cleanly for IT Team Lead
        self.client.force_login(self.it_lead)
        proj_list_resp = self.client.get(reverse('web:projects'))
        self.assertEqual(proj_list_resp.status_code, 200)
        self.assertIn('IT TEAM LEAD PROJECT HUB', proj_list_resp.content.decode('utf-8'))

        proj_new_resp = self.client.get(reverse('web:project-new'))
        self.assertEqual(proj_new_resp.status_code, 200)
        self.assertIn('Assign Project', proj_new_resp.content.decode('utf-8'))
