"""
Repeatable, idempotent management command to seed and reset the isolated Vaani Demo CRM.

Usage:
    python manage.py seed_demo_environment
    python manage.py seed_demo_environment --reset

Safety Guarantees:
1. Requires settings.DEMO_MODE == True.
2. Validates all demo isolation settings via config.demo_guard.validate_demo_database_for_seeding().
3. Refuses execution against any production or non-demo database.
4. On --reset, verifies that no non-demo user accounts exist before deleting demo records,
   and never drops the database.
5. Seeds zero Desktop Tracker data and keeps desktop_tracking_enabled=False on all demo users.
"""
import hashlib
import io
import math
import os
import secrets
import struct
import uuid
import wave
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from config.demo_guard import validate_demo_database_for_seeding


DEMO_PERSONAS = (
    {
        "username": "demo_admin",
        "first_name": "Vikram",
        "last_name": "Mehta",
        "email": "vikram.admin@demo.vaaniapp.co.in",
        "phone": "+919000000001",
        "role": "ADMIN",
        "designation": "Demo Operations Director",
        "is_staff": True,
        "is_superuser": False,
        "can_act_as_caller": False,
        "can_act_as_counselor": False,
        "can_contact_via_message": True,
        "shift_workflow_enabled": False,
        "shift_geofence_enforced": False,
    },
    {
        "username": "demo_manager",
        "first_name": "Priya",
        "last_name": "Nair",
        "email": "priya.manager@demo.vaaniapp.co.in",
        "phone": "+919000000002",
        "role": "MANAGER",
        "designation": "Admissions Team Manager",
        "is_staff": False,
        "is_superuser": False,
        "can_act_as_caller": False,
        "can_act_as_counselor": False,
        "can_contact_via_message": True,
        "shift_workflow_enabled": True,
        "shift_geofence_enforced": False,
    },
    {
        "username": "demo_caller1",
        "first_name": "Aarav",
        "last_name": "Sharma",
        "email": "aarav.caller1@demo.vaaniapp.co.in",
        "phone": "+919000000003",
        "role": "CALLER",
        "designation": "Senior Admissions Caller",
        "is_staff": False,
        "is_superuser": False,
        "can_act_as_caller": False,
        "can_act_as_counselor": False,
        "can_contact_via_message": False,
        "shift_workflow_enabled": True,
        "shift_geofence_enforced": False,
    },
    {
        "username": "demo_caller2",
        "first_name": "Neha",
        "last_name": "Verma",
        "email": "neha.caller2@demo.vaaniapp.co.in",
        "phone": "+919000000004",
        "role": "CALLER",
        "designation": "Study Abroad Caller",
        "is_staff": False,
        "is_superuser": False,
        "can_act_as_caller": False,
        "can_act_as_counselor": False,
        "can_contact_via_message": False,
        "shift_workflow_enabled": True,
        "shift_geofence_enforced": False,
    },
    {
        "username": "demo_counselor1",
        "first_name": "Rohan",
        "last_name": "Kapoor",
        "email": "rohan.counselor@demo.vaaniapp.co.in",
        "phone": "+919000000005",
        "role": "COUNSELOR",
        "designation": "Senior Academic Counselor",
        "is_staff": False,
        "is_superuser": False,
        "can_act_as_caller": False,
        "can_act_as_counselor": False,
        "can_contact_via_message": True,
        "shift_workflow_enabled": True,
        "shift_geofence_enforced": False,
    },
    {
        "username": "demo_employee1",
        "first_name": "Ananya",
        "last_name": "Joshi",
        "email": "ananya.employee@demo.vaaniapp.co.in",
        "phone": "+919000000006",
        "role": "EMPLOYEE",
        "designation": "Documentation & Operations Executive",
        "is_staff": False,
        "is_superuser": False,
        "can_act_as_caller": False,
        "can_act_as_counselor": False,
        "can_contact_via_message": False,
        "shift_workflow_enabled": True,
        "shift_geofence_enforced": False,
    },
    {
        "username": "demo_it_lead",
        "first_name": "Siddharth",
        "last_name": "Roy",
        "email": "siddharth.itlead@demo.vaaniapp.co.in",
        "phone": "+919000000008",
        "role": "IT",
        "designation": "IT Team Lead",
        "is_staff": False,
        "is_superuser": False,
        "is_it_team_lead": True,
        "can_act_as_caller": False,
        "can_act_as_counselor": False,
        "can_contact_via_message": True,
        "shift_workflow_enabled": True,
        "shift_geofence_enforced": False,
    },
    {
        "username": "demo_photo_caller",
        "first_name": "Kabir",
        "last_name": "Singh",
        "email": "kabir.photocaller@demo.vaaniapp.co.in",
        "phone": "+919000000007",
        "role": "CALLER",
        "designation": "Domestic Admissions Caller",
        "is_staff": False,
        "is_superuser": False,
        "can_act_as_caller": False,
        "can_act_as_counselor": False,
        "can_contact_via_message": False,
        "shift_workflow_enabled": False,
        "shift_geofence_enforced": False,
    },
)

DEMO_USERNAMES = {p["username"] for p in DEMO_PERSONAS}

DEMO_SERVICES = (
    ("MBBS_ABROAD", "MBBS Abroad", "International medical admissions (Georgia, Russia, Kazakhstan, Uzbekistan)."),
    ("MBBS_INDIA", "MBBS India (NEET)", "Domestic medical counseling and private/deemed college admissions."),
    ("STUDY_ABROAD", "Study Abroad", "Undergraduate and postgraduate programs in UK, Germany, and Canada."),
    ("APOSTILLE", "Document Apostille", "MEA apostille, embassy attestation, and document verification services."),
)

SYNTHETIC_STUDENT_NAMES = (
    ("Riya Deshmukh", "Pune"),
    ("Aditya Kulkarni", "Mumbai"),
    ("Sneha Chatterjee", "Kolkata"),
    ("Karan Malhotra", "Delhi NCR"),
    ("Ishita Nair", "Bengaluru"),
    ("Rahul Tiwari", "Lucknow"),
    ("Pooja Iyer", "Chennai"),
    ("Arjun Reddy", "Hyderabad"),
    ("Meera Choudhary", "Jaipur"),
    ("Devansh Patel", "Ahmedabad"),
    ("Tanvi Saxena", "Bhopal"),
    ("Siddharth Menon", "Kochi"),
    ("Nandini Bose", "Kolkata"),
    ("Harshvardhan Rao", "Visakhapatnam"),
    ("Aditi Kulkarni", "Nagpur"),
    ("Pranav Mishra", "Varanasi"),
    ("Kavya Bansal", "Chandigarh"),
    ("Yashwardhan Chauhan", "Indore"),
    ("Simran Kaur", "Amritsar"),
    ("Nikhil Soni", "Udaipur"),
    ("Shruti Agarwal", "Kanpur"),
    ("Varun Deshpande", "Nashik"),
    ("Ritika Sen", "Siliguri"),
    ("Abhishek Pandey", "Patna"),
)


def _generate_synthetic_wav_bytes(duration_seconds=3, sample_rate=8000):
    """Generates a deterministic, valid PCM WAV audio sample with a pleasant chime chord."""
    buf = io.BytesIO()
    num_samples = duration_seconds * sample_rate
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        frames = bytearray()
        for i in range(num_samples):
            t = i / float(sample_rate)
            envelope = max(0.1, 1.0 - (t / duration_seconds) * 0.7)
            val = (
                math.sin(2.0 * math.pi * 440.0 * t) * 0.5
                + math.sin(2.0 * math.pi * 554.37 * t) * 0.3
                + math.sin(2.0 * math.pi * 659.25 * t) * 0.2
            )
            sample = int(max(-32767, min(32767, val * envelope * 12000)))
            frames.extend(struct.pack("<h", sample))
        wav_file.writeframes(bytes(frames))
    return buf.getvalue()


class Command(BaseCommand):
    help = "Seeds or resets the isolated Vaani Demo CRM with fictional personas and synthetic evaluation data."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Safely clear existing demo records in the verified demo database before re-seeding.",
        )
        parser.add_argument(
            "--password",
            type=str,
            default="",
            help="Optional demo password override (otherwise reads DEMO_DEFAULT_PASSWORD from environment).",
        )

    def _resolve_demo_password(self, options):
        pwd = (options.get("password") or os.environ.get("DEMO_DEFAULT_PASSWORD") or "").strip()
        if not pwd:
            # Generate a strong ephemeral demo password if none was supplied via env or CLI
            pwd = f"DemoEval!{secrets.token_urlsafe(12)}"
        if len(pwd) < 8:
            raise CommandError("Demo password must be at least 8 characters long.")
        return pwd

    def _verify_only_demo_users_present(self):
        from apps.accounts.models import User

        non_demo_users = list(
            User.objects.exclude(username__startswith="demo_")
            .exclude(email__iendswith="@demo.vaaniapp.co.in")
            .values_list("username", flat=True)[:10]
        )
        if non_demo_users:
            raise CommandError(
                f"Refusing to reset: database contains non-demo user account(s) "
                f"({', '.join(non_demo_users)}). Reset is only permitted on a dedicated demo dataset."
            )

    def _reset_demo_dataset(self):
        from rest_framework.authtoken.models import Token
        from apps.accounts.models import CallerSession, EmployeeService, PushDevice, PushReceipt, User
        from apps.accounts.location_models import EmployeeLocationPoint
        from apps.activity.models import (
            ActivityBreak,
            ActivityCategory,
            ActivityLog,
            BreakReasonConfig,
            EmployeeOfficeAssignment,
            OfficeLocation,
            PolicyException,
            WorkActivitySegment,
            WorkSession,
        )
        from apps.calls.models import Call, CallRecording
        from apps.chat.models import ChatAttachment, ChatChannel, ChatMessage
        from apps.followups.models import FollowUp
        from apps.leads.models import (
            Admission,
            AdmissionRequest,
            Apostille,
            ApostilleLeadDetails,
            CallerWorkloadAlert,
            CounselorNote,
            Counselling,
            Lead,
            LeadAssignmentHistory,
            LeadAvailability,
            LeadCounselorAssignment,
            LeadImportBatch,
            Service,
            WebsiteLeadSubmission,
            WebsiteSource,
            WhatsAppActivity,
            WhatsAppTemplate,
        )
        from apps.notifications.models import Notification
        from apps.performance.models import LeadMilestone, PeerAppreciation, PointsAdjustment, PointsEntry
        from apps.web.models import (
            Attendance,
            AttendanceCorrectionRequest,
            AttendancePhotoChallenge,
            AttendancePhotoRequest,
            AuditEvent,
            Customer,
            Expense,
            Holiday,
            Invoice,
            InvoiceItem,
            LeadCollaboration,
            LeadQualification,
            LeaveRequest,
            Notice,
            NoticeAttachment,
            Payment,
            Payroll,
            PayrollQuery,
            Project,
            ProjectWorkReport,
            WorkReport,
        )

        self._verify_only_demo_users_present()

        # Delete in strict child-to-parent order to respect all on_delete=models.PROTECT relations
        PointsEntry.objects.all()._raw_delete(PointsEntry.objects.db)
        LeadMilestone.objects.all()._raw_delete(LeadMilestone.objects.db)
        PointsAdjustment.objects.all()._raw_delete(PointsAdjustment.objects.db)
        PeerAppreciation.objects.all().delete()

        CallRecording.objects.all().delete()
        WhatsAppActivity.objects.all().delete()
        FollowUp.objects.all().delete()
        CounselorNote.objects.all().delete()
        AdmissionRequest.objects.all().delete()
        LeadCounselorAssignment.objects.all().delete()
        Call.objects.all().delete()

        Apostille.objects.all()._raw_delete(Apostille.objects.db)
        ApostilleLeadDetails.objects.all().delete()
        Admission.objects.all().delete()
        Counselling.objects.all().delete()

        WebsiteLeadSubmission.objects.all().delete()
        LeadAvailability.objects.all().delete()
        LeadAssignmentHistory.objects.all().delete()
        LeadCollaboration.objects.all().delete()
        LeadQualification.objects.all().delete()
        CallerWorkloadAlert.objects.all().delete()
        Lead.objects.all().delete()
        LeadImportBatch.objects.all().delete()
        WhatsAppTemplate.objects.all().delete()

        WebsiteSource.objects.all().delete()
        EmployeeService.objects.all().delete()
        Service.objects.all().delete()

        WorkActivitySegment.objects.all().delete()
        ActivityBreak.objects.all().delete()
        AttendanceCorrectionRequest.objects.all().delete()
        WorkSession.objects.all().delete()
        PolicyException.objects.all().delete()
        EmployeeOfficeAssignment.objects.all().delete()
        OfficeLocation.objects.all().delete()
        BreakReasonConfig.objects.all().delete()
        ActivityCategory.objects.all().delete()

        CallerSession.objects.all().delete()
        EmployeeLocationPoint.objects.all().delete()
        AttendancePhotoChallenge.objects.all().delete()
        AttendancePhotoRequest.objects.update(reference=None)
        AttendancePhotoRequest.objects.all().delete()
        Attendance.objects.all().delete()
        LeaveRequest.objects.all().delete()

        ProjectWorkReport.objects.all().delete()
        Project.objects.all().delete()
        WorkReport.objects.all().delete()
        Holiday.objects.all().delete()

        PayrollQuery.objects.all().delete()
        Payroll.objects.all().delete()
        Expense.objects.all().delete()
        Payment.objects.all().delete()
        InvoiceItem.objects.all().delete()
        Invoice.objects.all().delete()
        Customer.objects.all().delete()

        ChatAttachment.objects.all().delete()
        ChatMessage.objects.all().delete()
        ChatChannel.objects.all().delete()
        NoticeAttachment.objects.all().delete()
        Notice.objects.all().delete()
        Notification.objects.all().delete()
        AuditEvent.objects.all().delete()
        ActivityLog.objects.all().delete()

        PushReceipt.objects.all().delete()
        PushDevice.objects.all().delete()
        Token.objects.all().delete()
        User.objects.filter(username__startswith="demo_").delete()

    def handle(self, *args, **options):
        validate_demo_database_for_seeding()
        demo_password = self._resolve_demo_password(options)
        do_reset = bool(options.get("reset"))

        with transaction.atomic():
            if do_reset:
                self._reset_demo_dataset()
            summary = self._seed_all(demo_password)

        self.stdout.write(
            self.style.SUCCESS(
                f"Vaani Demo CRM seeded successfully "
                f"(users={summary['users']}, services={summary['services']}, "
                f"leads={summary['leads']}, calls={summary['calls']}, "
                f"recordings={summary['recordings']}, followups={summary['followups']}, "
                f"work_sessions={summary['work_sessions']})."
            )
        )

    def _seed_all(self, demo_password):
        from apps.accounts.models import EmployeeService, User
        from apps.activity.models import (
            ActivityBreak,
            ActivityCategory,
            BreakReasonConfig,
            EmployeeOfficeAssignment,
            OfficeLocation,
            WorkActivitySegment,
            WorkSession,
        )
        from apps.calls.models import Call, CallRecording
        from apps.chat.models import ChatChannel, ChatMessage
        from apps.followups.models import FollowUp
        from apps.leads.courses import Course
        from apps.leads.models import (
            Admission,
            AdmissionRequest,
            Apostille,
            CounselorNote,
            Counselling,
            Lead,
            LeadAvailability,
            LeadCounselorAssignment,
            LeadImportBatch,
            Service,
            WebsiteSource,
            WhatsAppTemplate,
        )
        from apps.notifications.models import Notification
        from apps.performance.models import PointsEntry
        from apps.web.models import (
            Attendance,
            AttendanceCorrectionRequest,
            AttendancePhotoRequest,
            Customer,
            Expense,
            Holiday,
            Invoice,
            InvoiceItem,
            LeaveRequest,
            Notice,
            Payment,
            Payroll,
            Project,
            ProjectWorkReport,
            WorkReport,
        )

        now = timezone.now()
        today = timezone.localdate(now)

        # 1. Seed Services
        services = {}
        for code, name, desc in DEMO_SERVICES:
            svc, _ = Service.objects.update_or_create(
                code=code,
                defaults={"name": name, "description": desc, "is_active": True},
            )
            services[code] = svc

        # 2. Seed Demo Users (all with desktop_tracking_enabled=False)
        users = {}
        for p in DEMO_PERSONAS:
            env_pwd_key = f"DEMO_{p['username'].upper()}_PASSWORD"
            user_pwd = (os.environ.get(env_pwd_key) or demo_password).strip()
            user, _ = User.objects.update_or_create(
                username=p["username"],
                defaults={
                    "first_name": p["first_name"],
                    "last_name": p["last_name"],
                    "email": p["email"],
                    "phone": p["phone"],
                    "role": p["role"],
                    "designation": p["designation"],
                    "is_active": True,
                    "is_staff": p["is_staff"],
                    "is_superuser": p["is_superuser"],
                    "registration_pending": False,
                    "can_act_as_caller": p["can_act_as_caller"],
                    "can_act_as_counselor": p["can_act_as_counselor"],
                    "can_contact_via_message": p["can_contact_via_message"],
                    "shift_workflow_enabled": p["shift_workflow_enabled"],
                    "shift_geofence_enforced": False,
                    "desktop_tracking_enabled": False,
                },
            )
            user.set_password(user_pwd)
            user.save(update_fields=["password"])
            users[p["username"]] = user

        # Assign manager relationships
        for uname in ("demo_caller1", "demo_caller2", "demo_counselor1", "demo_employee1", "demo_photo_caller"):
            u = users[uname]
            if u.manager_id != users["demo_manager"].pk:
                u.manager = users["demo_manager"]
                u.save(update_fields=["manager"])

        # Assign caller services
        for svc_code in ("MBBS_ABROAD", "MBBS_INDIA", "APOSTILLE"):
            EmployeeService.objects.get_or_create(employee=users["demo_caller1"], service=services[svc_code])
        for svc_code in ("STUDY_ABROAD", "MBBS_ABROAD"):
            EmployeeService.objects.get_or_create(employee=users["demo_caller2"], service=services[svc_code])
        EmployeeService.objects.get_or_create(employee=users["demo_photo_caller"], service=services["MBBS_INDIA"])

        # Create approved enrollment photo record for callers so needs_onboarding is False
        synthetic_badge_png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
            b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        for caller_uname in ("demo_caller1", "demo_caller2", "demo_photo_caller"):
            c_user = users[caller_uname]
            if not AttendancePhotoRequest.objects.filter(employee=c_user, action="ENROLL", status="APPROVED").exists():
                AttendancePhotoRequest.objects.create(
                    employee=c_user,
                    action="ENROLL",
                    photo=synthetic_badge_png,
                    status="APPROVED",
                    reviewer=users["demo_admin"],
                    reviewed_at=now - timedelta(days=7),
                    review_note="Demo pre-approved enrollment record",
                )

        # 3. Seed WebsiteSource & Import Batch
        web_source, _ = WebsiteSource.objects.update_or_create(
            code="demo_portal",
            defaults={
                "name": "Vaani Demo Admissions Portal",
                "default_service": services["MBBS_ABROAD"],
                "allowed_origins": ["https://demo.vaaniapp.co.in"],
                "is_active": True,
            },
        )
        web_source.allowed_services.set(list(services.values()))

        batch, _ = LeadImportBatch.objects.update_or_create(
            filename="demo_admissions_campaign_2026.csv",
            defaults={
                "imported_by": users["demo_admin"],
                "total_rows": len(SYNTHETIC_STUDENT_NAMES),
                "created_count": len(SYNTHETIC_STUDENT_NAMES),
                "duplicate_count": 0,
                "warning_count": 0,
            },
        )

        # 4. Seed Synthetic Leads (24 leads across statuses and queues)
        leads = []
        service_cycle = [
            services["MBBS_ABROAD"],
            services["MBBS_INDIA"],
            services["STUDY_ABROAD"],
            services["APOSTILLE"],
        ]
        for idx, (student_name, city) in enumerate(SYNTHETIC_STUDENT_NAMES, start=1):
            phone = f"+919000000{100 + idx:03d}"
            slug = student_name.lower().replace(" ", ".")
            email = f"{slug}.{idx}@demo.vaaniapp.co.in"
            svc = service_cycle[(idx - 1) % len(service_cycle)]

            if idx <= 6:
                # Pending assigned leads for demo_caller1 and demo_caller2
                status_val = Lead.Status.PENDING
                assigned_caller = users["demo_caller1"] if idx <= 4 else users["demo_caller2"]
                assigned_at = now - timedelta(hours=idx)
                is_unclaimed_website = False
            elif idx <= 10:
                # Unclaimed website leads ready to be claimed in the demo
                status_val = Lead.Status.PENDING
                assigned_caller = None
                assigned_at = None
                is_unclaimed_website = True
            elif idx <= 16:
                # Interested leads (forwarded to demo_counselor1)
                status_val = Lead.Status.INTERESTED
                assigned_caller = users["demo_caller1"] if idx % 2 == 1 else users["demo_caller2"]
                assigned_at = now - timedelta(days=2)
                is_unclaimed_website = False
            elif idx <= 20:
                # Call back / follow-up required leads
                status_val = Lead.Status.CALL_BACK
                assigned_caller = users["demo_caller1"] if idx % 2 == 1 else users["demo_caller2"]
                assigned_at = now - timedelta(days=1)
                is_unclaimed_website = False
            elif idx <= 22:
                # Admission done / converted leads
                status_val = Lead.Status.ADMISSION_DONE
                assigned_caller = users["demo_caller1"]
                assigned_at = now - timedelta(days=5)
                is_unclaimed_website = False
            else:
                status_val = Lead.Status.NOT_INTERESTED
                assigned_caller = users["demo_caller2"]
                assigned_at = now - timedelta(days=3)
                is_unclaimed_website = False

            lead, _ = Lead.objects.update_or_create(
                phone=phone,
                defaults={
                    "name": student_name,
                    "email": email,
                    "location": city,
                    "college": "Demo National Medical College" if "MBBS" in svc.code else "Demo Global University",
                    "neet_status": "Qualified (545 Score)" if "MBBS" in svc.code else "N/A",
                    "pcb_percentage": Decimal("88.50"),
                    "preferred_intake": "September 2026",
                    "preferred_course": Course.MBBS if "MBBS" in svc.code else Course.OTHERS,
                    "preferred_course_custom": "" if "MBBS" in svc.code else svc.name,
                    "source": "website" if is_unclaimed_website else "demo_campaign",
                    "service": svc.name,
                    "service_type": svc,
                    "campaign": "Demo Evaluation Intake 2026",
                    "status": status_val,
                    "assigned_caller": assigned_caller,
                    "assigned_at": assigned_at,
                    "import_batch": None if is_unclaimed_website else batch,
                    "notes": f"Fictional evaluation lead #{idx} for {svc.name} ({city}).",
                },
            )
            leads.append(lead)

            if is_unclaimed_website:
                LeadAvailability.objects.update_or_create(
                    lead=lead,
                    defaults={
                        "claimed_by": None,
                        "claimed_at": None,
                        "call_started_at": None,
                        "available_at": now - timedelta(minutes=15),
                        "retry_count": 0,
                    },
                )

        # 5. Seed Calls, Synthetic Audio Recording, Follow-ups, and Counselor Assignments
        wav_bytes = _generate_synthetic_wav_bytes(duration_seconds=3)
        wav_sha256 = hashlib.sha256(wav_bytes).hexdigest()
        calls_created = 0
        recordings_created = 0
        followups_created = 0

        for idx, lead in enumerate(leads[10:22], start=1):
            caller = lead.assigned_caller or users["demo_caller1"]
            call_start = now - timedelta(hours=idx * 3)
            duration = 120 + (idx * 15)
            outcome = (
                Call.Outcome.INTERESTED
                if lead.status in (Lead.Status.INTERESTED, Lead.Status.ADMISSION_DONE)
                else Call.Outcome.CALL_BACK
            )
            deterministic_event_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"demo-call-{lead.phone}")
            call_obj, _ = Call.objects.update_or_create(
                caller=caller,
                client_event_id=deterministic_event_id,
                defaults={
                    "lead": lead,
                    "phone_number": lead.phone,
                    "started_at": call_start,
                    "ended_at": call_start + timedelta(seconds=duration),
                    "duration_seconds": duration,
                    "outcome": outcome,
                    "selected_course": Course.MBBS,
                    "expected_admission_year": 2026,
                    "notes": f"Synthetic demo call with {lead.name}: discussed eligibility and fee structure.",
                },
            )
            calls_created += 1

            # Attach playable synthetic WAV recording to the first 4 calls
            if idx <= 4:
                rec, created = CallRecording.objects.get_or_create(
                    call=call_obj,
                    defaults={
                        "duration_seconds": 3,
                        "file_size": len(wav_bytes),
                        "sha256": wav_sha256,
                    },
                )
                if created or not rec.file:
                    rec.file.save(f"demo_sample_call_{call_obj.pk}.wav", ContentFile(wav_bytes), save=True)
                recordings_created += 1

            # Forward INTERESTED leads to demo_counselor1
            if lead.status == Lead.Status.INTERESTED:
                assignment, _ = LeadCounselorAssignment.objects.update_or_create(
                    lead=lead,
                    is_active=True,
                    defaults={
                        "counselor": users["demo_counselor1"],
                        "forwarded_by": caller,
                        "caller": caller,
                        "source_call": call_obj,
                        "forwarded_at": call_start + timedelta(minutes=5),
                    },
                )
                note_event_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"demo-counselor-note-{lead.phone}")
                CounselorNote.objects.update_or_create(
                    counselor=users["demo_counselor1"],
                    client_event_id=note_event_id,
                    defaults={
                        "lead": lead,
                        "assignment": assignment,
                        "kind": CounselorNote.Kind.NOTE,
                        "body": f"Demo counselor review for {lead.name}: documents verified, parent zoom session scheduled.",
                        "phone_number": lead.phone,
                    },
                )
                if idx == 1:
                    AdmissionRequest.objects.update_or_create(
                        lead=lead,
                        status=AdmissionRequest.Status.PENDING,
                        defaults={
                            "counselor": users["demo_counselor1"],
                            "assignment": assignment,
                            "message": f"Requesting admission confirmation for {lead.name} (MBBS Abroad 2026 intake).",
                        },
                    )

            # Create FollowUp for interested and call_back leads
            if lead.status in (Lead.Status.INTERESTED, Lead.Status.CALL_BACK):
                if idx % 3 == 0:
                    sched = now - timedelta(hours=2)  # Due / Overdue today
                    f_status = FollowUp.Status.PENDING
                elif idx % 3 == 1:
                    sched = now + timedelta(hours=4)  # Upcoming today
                    f_status = FollowUp.Status.PENDING
                else:
                    sched = now - timedelta(days=1)
                    f_status = FollowUp.Status.COMPLETED

                FollowUp.objects.update_or_create(
                    call=call_obj,
                    defaults={
                        "lead": lead,
                        "caller": caller,
                        "phone_number": lead.phone,
                        "scheduled_at": sched,
                        "status": f_status,
                        "notes": f"Scheduled demo follow-up with {lead.name}.",
                    },
                )
                followups_created += 1

            # Award deterministic demo points
            event_key = f"demo_seed:call:{call_obj.pk}"
            if not PointsEntry.objects.filter(event_key=event_key).exists():
                PointsEntry.objects.create(
                    caller=caller,
                    lead=lead,
                    call=call_obj,
                    event=PointsEntry.Event.INTERESTED_LEAD if outcome == Call.Outcome.INTERESTED else PointsEntry.Event.CONNECTED,
                    points=25 if outcome == Call.Outcome.INTERESTED else 5,
                    reason=f"Demo call outcome logged for {lead.name}",
                    event_key=event_key,
                    occurred_at=call_start,
                    recorded_by=users["demo_admin"],
                )

        # 6. Seed Admission, Counselling & Apostille records
        converted_lead = leads[20]
        Admission.objects.update_or_create(
            lead=converted_lead,
            caller=users["demo_caller1"],
            defaults={
                "candidate_type": Admission.CandidateType.LEAD,
                "country": "Georgia",
                "college": "Tbilisi State Medical University (Demo)",
                "course": "MBBS",
                "admission_date": today - timedelta(days=2),
                "fees": Decimal("450000.00"),
                "notes": "Confirmed demo student admission.",
                "created_by": users["demo_admin"],
            },
        )
        Counselling.objects.update_or_create(
            lead=leads[10],
            caller=users["demo_caller1"],
            defaults={
                "counselling_type": Counselling.CounsellingType.GOOGLE_MEET,
                "college": "Tbilisi State Medical University (Demo)",
                "course": "MBBS Abroad",
                "conducted_at": now - timedelta(days=1),
                "notes": "Completed online counseling walkthrough with student and parents.",
                "created_by": users["demo_counselor1"],
            },
        )
        if not Apostille.objects.filter(lead=leads[19]).exists():
            apostille_obj = Apostille(
                candidate_type=Apostille.CandidateType.EXISTING_LEAD,
                lead=leads[19],
                name="",
                phone="",
                number_of_documents=3,
                country="Germany",
                amount_received=Decimal("4500.00"),
                caller=users["demo_caller1"],
                created_by=users["demo_admin"],
            )
            apostille_obj.save(actor=users["demo_admin"])

        # 7. Seed Activity Categories, Break Reasons, Office Location, Attendance & WorkSessions
        cat_calling, _ = ActivityCategory.objects.update_or_create(
            slug="lead-calling",
            defaults={
                "name": "Lead Calling & Follow-ups",
                "icon_key": "phone",
                "color_hex": "#005DF2",
                "is_active": True,
                "sort_order": 1,
                "is_default_for_caller": True,
            },
        )
        cat_counseling, _ = ActivityCategory.objects.update_or_create(
            slug="student-counseling",
            defaults={
                "name": "Student Counseling",
                "icon_key": "users",
                "color_hex": "#10B981",
                "is_active": True,
                "sort_order": 2,
                "is_default_for_counselor": True,
            },
        )
        cat_general, _ = ActivityCategory.objects.update_or_create(
            slug="general-operations",
            defaults={
                "name": "General Operations & Documentation",
                "icon_key": "briefcase",
                "color_hex": "#8B5CF6",
                "is_active": True,
                "sort_order": 3,
                "is_default_general": True,
            },
        )

        brk_tea, _ = BreakReasonConfig.objects.update_or_create(
            code="TEA_BREAK",
            defaults={
                "name": "Tea / Coffee Break",
                "warning_threshold_minutes": 20,
                "requires_note": False,
                "requires_geofence_resume": False,
                "is_active": True,
                "sort_order": 1,
            },
        )
        BreakReasonConfig.objects.update_or_create(
            code="LUNCH_BREAK",
            defaults={
                "name": "Lunch Break",
                "warning_threshold_minutes": 45,
                "requires_note": False,
                "requires_geofence_resume": False,
                "is_active": True,
                "sort_order": 2,
            },
        )

        office, _ = OfficeLocation.objects.update_or_create(
            code="DEMO_HQ",
            defaults={
                "name": "Vaani Demo Hub (Fictional HQ)",
                "latitude": Decimal("22.572600"),
                "longitude": Decimal("88.363900"),
                "address": "Suite 400, Demo Evaluation Tower, Park Street, Kolkata",
                "notes": "Synthetic demo office branch.",
                "is_active": True,
            },
        )
        for u in users.values():
            EmployeeOfficeAssignment.objects.update_or_create(
                user=u,
                office=office,
                defaults={"is_primary": True, "is_active": True},
            )

        work_sessions_count = 0
        for day_offset in range(1, 5):
            hist_date = today - timedelta(days=day_offset)
            if hist_date.weekday() == 6:
                continue
            for uname, cat in (
                ("demo_caller1", cat_calling),
                ("demo_caller2", cat_calling),
                ("demo_counselor1", cat_counseling),
                ("demo_employee1", cat_general),
            ):
                emp = users[uname]
                start_dt = timezone.make_aware(datetime.combine(hist_date, time(9, 30)))
                end_dt = timezone.make_aware(datetime.combine(hist_date, time(18, 15)))
                att, _ = Attendance.objects.update_or_create(
                    employee=emp,
                    date=hist_date,
                    defaults={
                        "status": "PRESENT",
                        "checked_in": start_dt,
                        "checked_out": end_dt,
                        "login_remark": "Demo historical shift",
                    },
                )
                ws, created = WorkSession.objects.get_or_create(
                    user=emp,
                    date=hist_date,
                    defaults={
                        "attendance": att,
                        "status": WorkSession.Status.COMPLETED,
                        "started_at": start_dt,
                        "ended_at": end_dt,
                        "closure_reason": WorkSession.ClosureReason.MANUAL,
                    },
                )
                if created:
                    WorkActivitySegment.objects.create(
                        session=ws,
                        category=cat,
                        started_at=start_dt,
                        ended_at=start_dt + timedelta(hours=4),
                        note="Morning session",
                    )
                    ActivityBreak.objects.create(
                        session=ws,
                        reason_config=brk_tea,
                        started_at=start_dt + timedelta(hours=4),
                        ended_at=start_dt + timedelta(hours=4, minutes=30),
                        warning_threshold_minutes_snapshot=20,
                        closure_reason=ActivityBreak.ClosureReason.RESUMED,
                    )
                    WorkActivitySegment.objects.create(
                        session=ws,
                        category=cat,
                        started_at=start_dt + timedelta(hours=4, minutes=30),
                        ended_at=end_dt,
                        note="Afternoon session",
                    )
                work_sessions_count += 1

        # Seed Pending LeaveRequest & AttendanceCorrectionRequest for Admin approval demos
        LeaveRequest.objects.update_or_create(
            employee=users["demo_caller2"],
            start_date=today + timedelta(days=5),
            end_date=today + timedelta(days=6),
            defaults={
                "reason": "Demo evaluation leave request: attending family event.",
                "status": LeaveRequest.Status.PENDING,
            },
        )
        AttendanceCorrectionRequest.objects.update_or_create(
            employee=users["demo_employee1"],
            date=today - timedelta(days=1),
            request_type=AttendanceCorrectionRequest.RequestType.LATE_ARRIVAL,
            defaults={
                "reason": "Demo evaluation correction request: metro delay on morning commute.",
                "requested_net_hours": Decimal("8.25"),
                "status": AttendanceCorrectionRequest.Status.PENDING,
            },
        )

        # 8. Seed Projects, WorkReport, Holidays, Notices, Team Chat & Finance sample
        Holiday.objects.update_or_create(
            date=today + timedelta(days=14),
            defaults={"name": "Demo Founders Appreciation Day"},
        )
        proj, _ = Project.objects.update_or_create(
            title="Q4 MBBS Abroad Counseling Brochure Update",
            employee=users["demo_employee1"],
            defaults={
                "description": "Prepare updated synthetic university fee sheets for the interactive demo.",
                "created_by": users["demo_manager"],
                "assigned_by": users["demo_manager"],
                "due_date": today + timedelta(days=7),
                "priority": Project.Priority.HIGH,
                "status": Project.Status.IN_PROGRESS,
            },
        )
        daily_rep, _ = WorkReport.objects.update_or_create(
            employee=users["demo_employee1"],
            date=today,
            defaults={
                "work_link": "https://demo.vaaniapp.co.in/projects/",
                "work_links": ["https://demo.vaaniapp.co.in/projects/"],
                "notes": "Completed verification of 12 synthetic apostille packets.",
                "submitted_by": users["demo_employee1"],
            },
        )
        ProjectWorkReport.objects.update_or_create(
            employee=users["demo_employee1"],
            client_entry_id="demo-proj-entry-001",
            defaults={
                "project": proj,
                "daily_report": daily_rep,
                "work_date": today,
                "duration_minutes": 180,
                "description": "Compiled synthetic university fee tables for Georgia and Russia.",
                "status": ProjectWorkReport.Status.SUBMITTED,
            },
        )

        Notice.objects.update_or_create(
            title="Welcome to the Vaani Interactive Demo Environment",
            defaults={
                "body": (
                    "This environment contains 100% synthetic sample data for prospective customer "
                    "and partner evaluation. All phone numbers, student profiles, and call recordings "
                    "are fictional."
                ),
                "roles": [],
                "created_by": users["demo_admin"],
            },
        )
        channel, _ = ChatChannel.objects.update_or_create(
            name="Admissions Demo Hub",
            defaults={
                "kind": ChatChannel.Kind.GENERAL,
                "description": "General coordination channel for the Vaani Demo team.",
                "created_by": users["demo_admin"],
            },
        )
        if not ChatMessage.objects.filter(channel=channel).exists():
            ChatMessage.objects.create(
                channel=channel,
                sender=users["demo_manager"],
                text="Welcome team! New MBBS Abroad and Study Abroad demo leads are ready in the queue.",
            )
            ChatMessage.objects.create(
                channel=channel,
                sender=users["demo_caller1"],
                text="Claimed two website leads and forwarded Riya Deshmukh to Rohan for counseling!",
            )

        WhatsAppTemplate.objects.update_or_create(
            title="Demo Course Brochure Introduction",
            owner=None,
            defaults={
                "message": "Hello {{student_name}}, thank you for speaking with {{caller_name}} at Vaani Demo Admissions regarding {{service}}.",
                "is_active": True,
                "created_by": users["demo_admin"],
            },
        )

        cust, _ = Customer.objects.update_or_create(
            email="billing.demo@demo.vaaniapp.co.in",
            defaults={
                "name": "Demo Partner Consultancy Pvt. Ltd.",
                "phone": "+919000000290",
                "notes": "Fictional B2B customer account for invoice demonstration.",
            },
        )
        inv, inv_created = Invoice.objects.get_or_create(
            customer=cust,
            date=today - timedelta(days=3),
            defaults={
                "room_number": "DEMO-101",
                "tax_rate": Decimal("18.00"),
                "created_by": users["demo_admin"],
            },
        )
        if inv_created or not inv.items.exists():
            InvoiceItem.objects.create(
                invoice=inv,
                description="Admission Counseling & Documentation Package (Demo)",
                quantity=1,
                unit_price=Decimal("25000.00"),
            )
            Payment.objects.create(
                invoice=inv,
                date=today - timedelta(days=2),
                amount=Decimal("29500.00"),
                mode="ONLINE",
                reference="DEMO-TXN-20261116",
                recorded_by=users["demo_admin"],
            )

        Expense.objects.update_or_create(
            employee=users["demo_admin"],
            date=today - timedelta(days=4),
            description="Demo Education Fair Stall Setup (Fictional Expense)",
            defaults={
                "category": "Other",
                "amount": Decimal("12500.00"),
                "voided": False,
            },
        )
        Payroll.objects.update_or_create(
            employee=users["demo_caller1"],
            month=today.replace(day=1),
            defaults={
                "payment_date": today,
                "amount": Decimal("38000.00"),
                "deduction_amount": Decimal("0.00"),
                "deduction_reason": "",
                "recorded_by": users["demo_admin"],
            },
        )

        if not Notification.objects.filter(recipient=users["demo_caller1"]).exists():
            Notification.objects.create(
                recipient=users["demo_caller1"],
                type=Notification.Type.LEAD_ASSIGNED,
                title="Demo Leads Ready in Queue",
                body="4 synthetic leads are assigned to your queue for evaluation.",
                data={"type": "LEAD_ASSIGNED", "count": 4},
            )

        # Showcase newly added Vaani features (IT Team Lead, Employee Quizzes,
        # AiSensy-style Messaging Sandbox, Incoming Enquiry Calls) cleanly in demo.
        self._seed_modern_demo_showcase(users, today)

        return {
            "users": len(users),
            "services": len(services),
            "leads": len(leads),
            "calls": calls_created,
            "recordings": recordings_created,
            "followups": followups_created,
            "work_sessions": work_sessions_count,
        }

    def _seed_modern_demo_showcase(self, users, today):
        now = timezone.now()
        admin_user = users["demo_admin"]
        it_lead = users.get("demo_it_lead")
        if it_lead:
            it_lead.is_it_team_lead = True
            it_lead.save(update_fields=["is_it_team_lead"])
            from apps.web.models import Project
            Project.objects.get_or_create(
                title="Demo SaaS Landing Page & Analytics Refresh",
                employee=it_lead,
                defaults={
                    "description": "Demonstrates IT Team Lead workspace, due-date tracking & deliverables.",
                    "assigned_by": admin_user,
                    "due_date": today + timedelta(days=5),
                    "status": Project.Status.IN_PROGRESS,
                },
            )

        # 1. Employee Quiz + AI Camera Proctoring Demo
        try:
            from apps.quizzes.models import (
                Quiz,
                QuizAnswer,
                QuizAssignment,
                QuizAttempt,
                QuizQuestion,
            )
            quiz, _ = Quiz.objects.get_or_create(
                title="Sales & Compliance Readiness Quiz (Demo)",
                defaults={
                    "description": "Evaluate product knowledge with timed questions and optional AI Camera Proctoring.",
                    "created_by": admin_user,
                    "status": Quiz.Status.PUBLISHED,
                    "camera_proctoring_enabled": True,
                    "time_limit_minutes": 10,
                    "passing_percentage": 60,
                    "max_warnings": 3,
                    "auto_submit_on_max_warnings": False,
                },
            )
            if not quiz.questions.exists():
                q_specs = [
                    ("Which greeting best opens an inbound inquiry call?", "Warm greeting + company name + ask how to help", "Ask for payment first", "Put caller on hold immediately", "Hang up and send SMS", "A"),
                    ("What should a caller do immediately after an interested call?", "Schedule a dated follow-up & log clear notes", "Delete the lead", "Ignore for 10 days", "Export personal data", "A"),
                    ("True or False: Vaani supports Indian landline numbers with STD codes.", "True", "False", "", "", "A"),
                    ("Which feature lets managers verify live exam integrity?", "AI Camera Proctoring & Evidence Gallery", "Static PDF only", "Manual paper forms", "Disabled camera mode", "A"),
                    ("Where can management review incoming missed inquiry calls?", "Enquiry Calls dashboard & Caller App tab", "Server logs only", "Paper register", "Nowhere", "A"),
                ]
                created_qs = []
                for idx, (prompt, a, b, c, d, corr) in enumerate(q_specs, start=1):
                    created_qs.append(QuizQuestion.objects.create(
                        quiz=quiz,
                        order=idx,
                        question_type=QuizQuestion.QuestionType.TRUE_FALSE if not c else QuizQuestion.QuestionType.MCQ,
                        prompt=prompt,
                        option_a=a,
                        option_b=b,
                        option_c=c,
                        option_d=d,
                        correct_option=corr,
                        points=1,
                    ))
                for uname in ("demo_caller1", "demo_caller2", "demo_employee1"):
                    u = users.get(uname)
                    if u:
                        QuizAssignment.objects.get_or_create(quiz=quiz, employee=u, defaults={"assigned_by": admin_user})
                caller1 = users.get("demo_caller1")
                if caller1 and not QuizAttempt.objects.filter(quiz=quiz, employee=caller1).exists():
                    att = QuizAttempt.objects.create(
                        quiz=quiz,
                        employee=caller1,
                        status=QuizAttempt.Status.SUBMITTED,
                        started_at=now - timedelta(hours=3, minutes=4),
                        submitted_at=now - timedelta(hours=3),
                        total_duration_seconds=215,
                        total_questions=len(created_qs),
                        answered_count=len(created_qs),
                        correct_count=4,
                        score=4,
                        max_score=len(created_qs),
                        percentage=80.0,
                        integrity_score=96,
                        warning_count=0,
                    )
                    for i, qq in enumerate(created_qs):
                        sel = qq.correct_option if i < 4 else "B"
                        QuizAnswer.objects.create(
                            attempt=att,
                            question=qq,
                            selected_option=sel,
                            is_correct=(sel == qq.correct_option),
                            points_earned=1 if sel == qq.correct_option else 0,
                            duration_seconds=35 + i * 4,
                        )
        except Exception:
            pass

        # 2. Messaging Sandbox (WhatsApp & Email)
        try:
            from apps.messaging.models import ChannelConfig, MessageTemplate
            ChannelConfig.objects.get_or_create(
                channel=ChannelConfig.Channel.WHATSAPP,
                defaults={"provider": "sandbox", "is_active": True, "sender_name": "Vaani Demo WhatsApp"},
            )
            ChannelConfig.objects.get_or_create(
                channel=ChannelConfig.Channel.EMAIL,
                defaults={"provider": "sandbox", "is_active": True, "sender_name": "Vaani Demo Email", "sender_email": "demo@demo.vaaniapp.co.in"},
            )
            MessageTemplate.objects.get_or_create(
                slug="demo-whatsapp-welcome",
                defaults={
                    "name": "Demo Welcome Inquiry (WhatsApp)",
                    "channel": ChannelConfig.Channel.WHATSAPP,
                    "category": MessageTemplate.Category.UTILITY,
                    "body_text": "Hi {{name}}, thanks for connecting with Vaani Demo CRM! Reply YES to schedule a quick walkthrough.",
                    "status": MessageTemplate.Status.APPROVED,
                    "created_by": admin_user,
                },
            )
        except Exception:
            pass

        # 3. Incoming & Missed Enquiry Calls Demo
        try:
            from apps.calls.models import IncomingEnquiryCall
            caller1 = users.get("demo_caller1")
            if caller1 and not IncomingEnquiryCall.objects.filter(caller=caller1).exists():
                IncomingEnquiryCall.objects.create(
                    caller=caller1,
                    phone_number="+919000008811",
                    phone_identity="9000008811",
                    caller_contact_name="Prospective Inquiry (Received)",
                    call_type=IncomingEnquiryCall.CallType.RECEIVED,
                    status=IncomingEnquiryCall.Status.NEW,
                    started_at=now - timedelta(hours=2),
                    duration_seconds=94,
                    device_call_key="demo-enq-received-1",
                )
                IncomingEnquiryCall.objects.create(
                    caller=caller1,
                    phone_number="03324809914",
                    phone_identity="3324809914",
                    caller_contact_name="Kolkata B2B Landline (Missed)",
                    call_type=IncomingEnquiryCall.CallType.MISSED,
                    status=IncomingEnquiryCall.Status.NEW,
                    started_at=now - timedelta(minutes=45),
                    duration_seconds=0,
                    device_call_key="demo-enq-missed-2",
                )
        except Exception:
            pass
