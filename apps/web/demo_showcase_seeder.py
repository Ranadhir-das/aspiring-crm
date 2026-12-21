"""
Rich, idempotent Client-Demo Showcase Seeder for Vaani Demo CRM (DEMO_MODE=True ONLY).

Populates realistic, cohesive evaluation data across EVERY modern Vaani module so live client
demonstrations shine on every screen:
  1. Leads (60+ across sources, mobile + Indian landlines, 100-pt AI Lead Scores)
  2. Outbound & Inbound Calls (14-day trend, outcomes, conversion funnel, admissions & counselling)
  3. AI Call Recordings Studio (12 playable WAVs with Hinglish/English transcripts, summaries,
     sentiment, key points & objections)
  4. Incoming & Missed Enquiry Calls (10 received/missed calls including B2B landlines + audio)
  5. AiSensy-Grade WhatsApp & Email Sandbox (templates, 3 campaigns, 35+ logs, 2-way Live Chat,
     5 automation rules)
  6. Employee Quizzes & AI Camera Proctoring (2 published quizzes, 4 ranked leaderboard attempts,
     real generated JPEG evidence snapshots for Violations / Face Movement / Checkpoints)
  7. Windows Desktop Tracker & PC Attendance (4 paired PCs, 7-day summaries, today's live buckets
     & foreground apps, PC + Mobile attendance & active shifts)
  8. IT Team Lead & Projects (IT Lead + 2 IT developers, 6 projects, pending review & due-date
     extension request)
  9. Employee Location Tracking (today's live pins & Kolkata field route polyline)
 10. Team Chat, Notices, Daily Work Reports & Gamification Points
"""
from __future__ import annotations

import hashlib
import io
import math
import struct
import uuid
import wave
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.core.files.base import ContentFile
from django.utils import timezone


def _synthetic_wav(duration_seconds: int = 4, freq_hz: float = 440.0) -> bytes:
    sample_rate = 8000
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        total = duration_seconds * sample_rate
        for i in range(total):
            t = i / float(sample_rate)
            env = 0.55 * (1.0 - 0.5 * (t / max(1, duration_seconds)))
            val = (
                math.sin(2.0 * math.pi * freq_hz * t) * 0.55
                + math.sin(2.0 * math.pi * (freq_hz * 1.25) * t) * 0.3
                + math.sin(2.0 * math.pi * (freq_hz * 1.5) * t) * 0.15
            )
            frames.extend(struct.pack("<h", int(max(-32767, min(32767, val * env * 14000)))))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _synthetic_proctor_jpeg(title: str, subtitle: str, bg_rgb: tuple[int, int, int], accent_rgb: tuple[int, int, int]) -> bytes:
    """Generate a crisp, lightweight 480x320 demo camera-frame JPEG for the CRM Evidence Gallery."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (480, 320), color=bg_rgb)
    draw = ImageDraw.Draw(img)
    # Camera HUD frame
    draw.rectangle([14, 14, 466, 306], outline=accent_rgb, width=3)
    # Stylized face silhouette box in center
    draw.ellipse([195, 72, 285, 162], fill=(235, 224, 212), outline=accent_rgb, width=3)
    draw.rounded_rectangle([162, 168, 318, 255], radius=24, fill=(72, 85, 120), outline=accent_rgb, width=2)
    # Top HUD bar
    draw.rectangle([14, 14, 466, 52], fill=(15, 23, 42))
    draw.text((28, 26), f"VAANI AI PROCTOR  |  {title}", fill=(255, 255, 255))
    # Bottom status pill
    draw.rectangle([14, 266, 466, 306], fill=(15, 23, 42))
    draw.text((28, 280), subtitle[:62], fill=accent_rgb)

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=82)
    return out.getvalue()


def seed_client_demo_showcase(
    users: dict, services: dict, today, demo_password: str, *, explicit_password: bool = False
) -> dict:
    """Idempotently enrich the demo DB with client-ready showcase data across all modules."""
    from apps.accounts.location_models import EmployeeLocationPoint
    from apps.accounts.models import CallerSession, User
    from apps.activity.models import (
        ActivityCategory,
        DesktopActivityBucket,
        DesktopAppUsage,
        DesktopDailySummary,
        DesktopDevice,
        DesktopTrackingSession,
        WorkActivitySegment,
        WorkSession,
    )
    from apps.calls.models import Call, CallRecording, IncomingEnquiryCall
    from apps.chat.models import ChatChannel, ChatMessage
    from apps.followups.models import FollowUp
    from apps.leads.models import Admission, Counselling, Lead, LeadImportBatch
    from apps.messaging.models import (
        AutomationRule,
        Campaign,
        ChannelConfig,
        MessageLog,
        MessageTemplate,
    )
    from apps.notifications.models import Notification
    from apps.performance.models import PointsEntry
    from apps.quizzes.models import (
        Quiz,
        QuizAnswer,
        QuizAssignment,
        QuizAttempt,
        QuizProctorEvent,
        QuizQuestion,
    )
    from apps.web.models import (
        Attendance,
        Notice,
        Project,
        ProjectDueDateExtensionRequest,
        WorkReport,
    )

    now = timezone.now()
    tz = timezone.get_current_timezone()
    stats: dict[str, int] = {}

    admin = users["demo_admin"]
    manager = users["demo_manager"]
    caller1 = users["demo_caller1"]
    caller2 = users["demo_caller2"]
    counselor1 = users["demo_counselor1"]
    employee1 = users["demo_employee1"]
    it_lead = users["demo_it_lead"]

    # Ensure IT Lead flags & location tracking flags are set
    if not it_lead.is_it_team_lead:
        it_lead.is_it_team_lead = True
        it_lead.save(update_fields=["is_it_team_lead"])

    # Create 2 IT Team members under demo_it_lead so IT Team Lead workspace is rich
    it_team_specs = [
        ("demo_it_dev1", "Arjun", "Sen", "arjun.dev@demo.vaaniapp.co.in", "+919000000009", "Full-Stack Developer"),
        ("demo_it_dev2", "Meera", "Das", "meera.dev@demo.vaaniapp.co.in", "+919000000010", "QA & Automation Engineer"),
    ]
    it_devs = []
    for uname, fn, ln, email, phone, desig in it_team_specs:
        dev, created = User.objects.update_or_create(
            username=uname,
            defaults={
                "first_name": fn,
                "last_name": ln,
                "email": email,
                "phone": phone,
                "role": User.Role.IT,
                "designation": desig,
                "manager": it_lead,
                "is_active": True,
                "registration_pending": False,
                "shift_workflow_enabled": True,
                "shift_geofence_enforced": False,
                "can_contact_via_message": True,
            },
        )
        if explicit_password or created or not dev.has_usable_password():
            if not explicit_password and admin.has_usable_password():
                dev.password = admin.password
            else:
                dev.set_password(demo_password)
            dev.save(update_fields=["password"])
        users[uname] = dev
        it_devs.append(dev)

    # Enable live location tracking on 3 selected demo employees
    for loc_u in (caller1, caller2, employee1):
        if not loc_u.location_tracking_enabled:
            loc_u.location_tracking_enabled = True
            loc_u.save(update_fields=["location_tracking_enabled"])

    # ------------------------------------------------------------------
    # 1. Rich B2C + B2B Leads (with Indian Landlines & 100-pt AI Scores)
    # ------------------------------------------------------------------
    batch, _ = LeadImportBatch.objects.get_or_create(
        filename="Demo_B2B_and_Student_Campaign_2026.csv",
        defaults={
            "imported_by": admin,
            "total_rows": 36,
            "created_count": 36,
            "duplicate_count": 0,
            "warning_count": 0,
        },
    )

    showcase_leads_spec = [
        # (name, phone, email, city, source, course, status, caller, ai_score, ai_temp, days_ago)
        ("Asparot International Pvt Ltd", "03324809914", "ops@asparot.demo.in", "Kolkata", "B2B Import", "OTHERS", Lead.Status.INTERESTED, caller1, 91, Lead.Temperature.HOT, 1),
        ("Global Opportunities Delhi", "01147141414", "desk@globalopp.demo.in", "New Delhi", "B2B Import", "OTHERS", Lead.Status.INTERESTED, caller1, 88, Lead.Temperature.HOT, 1),
        ("Ambe Consultancy Mumbai", "02262946200", "info@ambe.demo.in", "Mumbai", "B2B Referral", "OTHERS", Lead.Status.FOLLOW_UP_REQUIRED, caller2, 76, Lead.Temperature.WARM, 2),
        ("Amoza Travels Chennai", "04424612898", "visas@amoza.demo.in", "Chennai", "B2B Import", "OTHERS", Lead.Status.CALLED, caller2, 68, Lead.Temperature.WARM, 3),
        ("Career Grids Kochi", "04842961121", "connect@careergrids.demo.in", "Kochi", "B2B Referral", "OTHERS", Lead.Status.INTERESTED, caller1, 84, Lead.Temperature.HOT, 2),
        ("Aarohi Banerjee", "9830112201", "aarohi.b@demo.vaaniapp.co.in", "Kolkata", "Meta Ads", "MBBS", Lead.Status.ADMISSION_DONE, caller1, 96, Lead.Temperature.HOT, 10),
        ("Soham Mukherjee", "9830112202", "soham.m@demo.vaaniapp.co.in", "Howrah", "Google Ads", "MBBS", Lead.Status.ADMISSION_DONE, caller1, 94, Lead.Temperature.HOT, 9),
        ("Diya Chatterjee", "9830112203", "diya.c@demo.vaaniapp.co.in", "Siliguri", "Website", "MBBS", Lead.Status.ADMISSION_DONE, caller2, 92, Lead.Temperature.HOT, 8),
        ("Rishabh Verma", "9830112204", "rishabh.v@demo.vaaniapp.co.in", "Lucknow", "Meta Ads", "BTECH", Lead.Status.ADMISSION_DONE, caller2, 90, Lead.Temperature.HOT, 7),
        ("Ankita Kulkarni", "9830112205", "ankita.k@demo.vaaniapp.co.in", "Pune", "Website", "MBA", Lead.Status.ADMISSION_DONE, caller1, 93, Lead.Temperature.HOT, 6),
        ("Pratiksha Nair", "9830112206", "pratiksha.n@demo.vaaniapp.co.in", "Kochi", "Google Ads", "MBBS", Lead.Status.ADMISSION_DONE, caller2, 91, Lead.Temperature.HOT, 5),
        ("Vivaan Sharma", "9830112207", "vivaan.s@demo.vaaniapp.co.in", "Jaipur", "Walk-in", "MBBS", Lead.Status.ADMISSION_DONE, caller1, 95, Lead.Temperature.HOT, 4),
        ("Shreya Bose", "9830112208", "shreya.b@demo.vaaniapp.co.in", "Kolkata", "Meta Ads", "BDS", Lead.Status.ADMISSION_DONE, caller2, 89, Lead.Temperature.HOT, 3),
        ("Tushar Deshmukh", "9830112209", "tushar.d@demo.vaaniapp.co.in", "Nagpur", "Website", "MBBS", Lead.Status.ADMISSION_DONE, caller1, 92, Lead.Temperature.HOT, 2),
        ("Niharika Rao", "9830112210", "niharika.r@demo.vaaniapp.co.in", "Hyderabad", "Meta Ads", "MBBS", Lead.Status.INTERESTED, caller1, 86, Lead.Temperature.HOT, 1),
        ("Kunal Joshi", "9830112211", "kunal.j@demo.vaaniapp.co.in", "Ahmedabad", "Google Ads", "BTECH", Lead.Status.INTERESTED, caller2, 83, Lead.Temperature.HOT, 1),
        ("Sanya Malhotra", "9830112212", "sanya.m@demo.vaaniapp.co.in", "Chandigarh", "Website", "MBA", Lead.Status.INTERESTED, caller1, 81, Lead.Temperature.HOT, 2),
        ("Devika Menon", "9830112213", "devika.m@demo.vaaniapp.co.in", "Trivandrum", "Meta Ads", "MBBS", Lead.Status.FOLLOW_UP_REQUIRED, caller2, 74, Lead.Temperature.WARM, 2),
        ("Harshit Tiwari", "9830112214", "harshit.t@demo.vaaniapp.co.in", "Kanpur", "Google Ads", "MBBS", Lead.Status.CALL_BACK, caller1, 71, Lead.Temperature.WARM, 3),
        ("Pallavi Sengupta", "9830112215", "pallavi.s@demo.vaaniapp.co.in", "Durgapur", "Website", "B_PHARMA", Lead.Status.FOLLOW_UP_REQUIRED, caller2, 67, Lead.Temperature.WARM, 3),
        ("Gaurav Patel", "9830112216", "gaurav.p@demo.vaaniapp.co.in", "Surat", "Meta Ads", "MBBS", Lead.Status.CALLED, caller1, 63, Lead.Temperature.WARM, 4),
        ("Roshni Gupta", "9830112217", "roshni.g@demo.vaaniapp.co.in", "Patna", "Referral", "MBBS", Lead.Status.CALL_BACK, caller2, 58, Lead.Temperature.INTERESTED, 4),
        ("Manish Pandey", "9830112218", "manish.p@demo.vaaniapp.co.in", "Varanasi", "Google Ads", "BTECH", Lead.Status.CALLED, caller1, 52, Lead.Temperature.INTERESTED, 5),
        ("Aishwarya Iyer", "9830112219", "aishwarya.i@demo.vaaniapp.co.in", "Chennai", "Website", "MBA", Lead.Status.NO_ANSWER, caller2, 44, Lead.Temperature.INTERESTED, 5),
        ("Nikhil Chawla", "9830112220", "nikhil.c@demo.vaaniapp.co.in", "Delhi NCR", "Meta Ads", "MBBS", Lead.Status.BUSY, caller1, 41, Lead.Temperature.INTERESTED, 6),
        ("Ritu Agarwal", "9830112221", "ritu.a@demo.vaaniapp.co.in", "Indore", "Google Ads", "MBBS", Lead.Status.NO_ANSWER, caller2, 34, Lead.Temperature.COLD, 7),
        ("Deepak Yadav", "9830112222", "deepak.y@demo.vaaniapp.co.in", "Bhopal", "Meta Ads", "BTECH", Lead.Status.NOT_INTERESTED, caller1, 22, Lead.Temperature.COLD, 8),
        ("Komal Sinha", "9830112223", "komal.s@demo.vaaniapp.co.in", "Ranchi", "Website", "MBBS", Lead.Status.PENDING, caller1, 48, Lead.Temperature.INTERESTED, 0),
        ("Yash Mehta", "9830112224", "yash.m@demo.vaaniapp.co.in", "Vadodara", "Meta Ads", "MBBS", Lead.Status.PENDING, caller2, 55, Lead.Temperature.INTERESTED, 0),
        ("Subhajit Roy", "9830112225", "subhajit.r@demo.vaaniapp.co.in", "Kolkata", "Google Ads", "OTHERS", Lead.Status.PENDING, caller1, 61, Lead.Temperature.WARM, 0),
        ("Bluesky Education Kolkata", "03335445028", "info@bluesky.demo.in", "Kolkata", "B2B Import", "OTHERS", Lead.Status.PENDING, caller2, 64, Lead.Temperature.WARM, 0),
        ("Future International Hub", "03324201001", "desk@futureintl.demo.in", "Kolkata", "B2B Import", "OTHERS", Lead.Status.CALLED, caller1, 72, Lead.Temperature.WARM, 1),
        ("Tarun Ghosh", "9830112226", "tarun.g@demo.vaaniapp.co.in", "Asansol", "Walk-in", "MBBS", Lead.Status.INTERESTED, caller2, 85, Lead.Temperature.HOT, 0),
        ("Mitali Saha", "9830112227", "mitali.s@demo.vaaniapp.co.in", "Agartala", "Website", "MBBS", Lead.Status.PENDING, None, 50, Lead.Temperature.INTERESTED, 0),
        ("Rajeshwar Singh", "9830112228", "rajeshwar.s@demo.vaaniapp.co.in", "Guwahati", "Meta Ads", "MBA", Lead.Status.PENDING, None, 45, Lead.Temperature.INTERESTED, 0),
        ("Smita Kulkarni", "9830112229", "smita.k@demo.vaaniapp.co.in", "Nashik", "Google Ads", "MBBS", Lead.Status.PENDING, None, 49, Lead.Temperature.INTERESTED, 0),
    ]

    mbbs_srv = services.get("MBBS_ABROAD")
    apostille_srv = services.get("APOSTILLE")
    study_srv = services.get("STUDY_ABROAD")
    showcase_leads: list[Lead] = []

    for idx, (name, phone, email, city, src, course, st, owner, ai_sc, ai_tmp, d_ago) in enumerate(showcase_leads_spec):
        srv = apostille_srv if course == "OTHERS" else (study_srv if course in {"MBA", "BTECH"} else mbbs_srv)
        custom_c = "Apostille" if course == "OTHERS" else ""
        breakdown = [
            {"signal": "Call engagement & intent", "points": min(40, int(ai_sc * 0.45)), "positive": True},
            {"signal": "Budget & intake clarity", "points": min(30, int(ai_sc * 0.30)), "positive": True},
            {"signal": "Follow-up responsiveness", "points": max(5, ai_sc - min(40, int(ai_sc * 0.45)) - min(30, int(ai_sc * 0.30))), "positive": ai_sc >= 50},
        ]
        lead, created = Lead.objects.update_or_create(
            phone=phone,
            defaults={
                "name": name,
                "email": email,
                "location": city,
                "source": src,
                "campaign": f"{src} — Q4 2026 Showcase",
                "service": srv.code if srv else "MBBS_ABROAD",
                "service_type": srv,
                "preferred_course": course,
                "preferred_course_custom": custom_c,
                "preferred_intake": "September 2026" if course != "OTHERS" else "Immediate B2B",
                "status": st,
                "assigned_caller": owner,
                "assigned_at": now - timedelta(days=d_ago, hours=1) if owner else None,
                "import_batch": batch,
                "ai_score": ai_sc,
                "ai_temperature": ai_tmp,
                "ai_score_breakdown": breakdown,
                "ai_scored_at": now - timedelta(hours=idx % 6 + 1),
                "notes": f"Demo showcase lead from {src} ({city}). AI Readiness: {ai_sc}/100 ({ai_tmp}).",
            },
        )
        if created and d_ago > 0:
            Lead.objects.filter(pk=lead.pk).update(created_at=now - timedelta(days=d_ago, hours=3))
        showcase_leads.append(lead)

    # Also score any older demo leads that still have ai_score=0
    for old_idx, old_lead in enumerate(Lead.objects.filter(ai_score=0)[:40]):
        sc = 78 if old_lead.status == Lead.Status.INTERESTED else (90 if old_lead.status == Lead.Status.ADMISSION_DONE else 52 + (old_idx * 7) % 35)
        tmp = Lead.Temperature.HOT if sc >= 80 else (Lead.Temperature.WARM if sc >= 60 else Lead.Temperature.INTERESTED)
        Lead.objects.filter(pk=old_lead.pk).update(
            ai_score=sc,
            ai_temperature=tmp,
            ai_scored_at=now - timedelta(hours=2),
            ai_score_breakdown=[{"signal": "Demo engagement score", "points": sc, "positive": True}],
        )

    stats["showcase_leads"] = len(showcase_leads)

    # ------------------------------------------------------------------
    # 2. Rich 14-Day Call Volume + 12 AI-Transcribed Call Recordings
    # ------------------------------------------------------------------
    ai_call_scripts = [
        (
            "Student confirmed NEET qualification (512 marks) and wants Georgia MBBS admission for Sept 2026. Parents ready for university shortlist.",
            ["NEET 512 score verified", "Budget comfortable up to ₹32L total", "Prefers Tbilisi State Medical University", "Requested WhatsApp fee PDF"],
            ["Concerned about hostel Indian mess availability"],
            CallRecording.Sentiment.POSITIVE,
            "Send Georgia fee breakdown on WhatsApp & book counselor Zoom tomorrow 4 PM",
            "Hinglish",
            "Caller: Namaste! Main Vaani Demo Admissions se Aarav bol raha hoon.\nLead: Ji sir, mujhe Georgia MBBS 2026 intake ke liye fees aur hostel details chahiye thi.\nCaller: Bilkul, aapka NEET score kya hai? Tbilisi aur Batumi dono options share kar deta hoon.\nLead: Mera 512 score hai, bas Indian mess aur safety confirm karna tha.\nCaller: 100% Indian mess available hai, main abhi WhatsApp pe brochure bhej ke kal 4 baje counselor call book kar raha hoon.",
        ),
        (
            "B2B agency in Kolkata needs bulk MEA Apostille processing (35–40 docs/month) for Italy & Spain work visas. Asking for partner rate card.",
            ["Monthly volume: 35–40 MEA apostille documents", "Needs 48-hour express turnaround SLA", "Decision maker spoke directly on landline"],
            ["Comparing courier pickup turnaround vs current vendor"],
            CallRecording.Sentiment.POSITIVE,
            "Email B2B corporate slab pricing & schedule Tuesday 11 AM partnership call",
            "English",
            "Caller: Good afternoon, calling from Vaani Apostille Desk regarding your partner inquiry.\nLead: Hi, we process around 35 to 40 European visa documents monthly from Kolkata.\nCaller: We offer dedicated B2B pricing with 48-hour MEA apostille turnaround and doorstep pickup.\nLead: Great, please share the B2B rate card on email and let us connect Tuesday morning.",
        ),
        (
            "Parent asked detailed questions about Russia MBBS tuition fees in INR, NMC recognition, and loan assistance before deciding.",
            ["Comparing Russia vs Uzbekistan 6-year cost", "Verified NMC FMGL 2021 compliance", "Needs education loan letter format"],
            ["Worried about currency exchange rate fluctuations", "Wants to check with uncle who is a doctor first"],
            CallRecording.Sentiment.HESITANT,
            "Share NMC recognition circular + loan checklist & follow up in 2 days",
            "Hinglish",
            "Caller: Hello ma'am, aapne website par Russia MBBS ke liye enquiry ki thi.\nLead: Haan, humein total INR budget aur NMC guidelines clear chahiye, aur loan ke liye letter mil jayega?\nCaller: Ji bilkul, Kazan aur Orenburg dono NMC-compliant hain aur official admission letter bank loan ke liye valid hota hai.\nLead: Theek hai, main family se discuss karke parso tak confirm karti hoon.",
        ),
        (
            "Candidate finalized seat booking documents for UK MSc Data Science; confirmed passport & IELTS 7.0 scorecard ready.",
            ["IELTS Overall 7.0 already completed", "Targeting September 2026 UK intake", "Ready to submit SOP & transcripts today"],
            [],
            CallRecording.Sentiment.POSITIVE,
            "Forward file to Senior Counselor Rohan for university offer-letter submission",
            "English",
            "Caller: Hi, following up on your UK Masters application shortlist.\nLead: Yes, I have my IELTS 7.0 and transcripts scanned. Ready to apply to University of Leeds and Manchester.\nCaller: Excellent! I am forwarding your profile to our senior counselor Rohan right now for immediate submission.",
        ),
        (
            "Short inquiry about BTech CSE direct admission and scholarship eligibility; asked for callback after college classes at 5 PM.",
            ["JEE Mains 84 percentile", "Looking for Bengaluru / Pune CSE colleges"],
            ["In class right now; requested evening callback"],
            CallRecording.Sentiment.NEUTRAL,
            "Call back today at 5:30 PM with scholarship cutoff sheet",
            "Hinglish",
            "Caller: Hi, calling regarding your BTech CSE inquiry.\nLead: Sir abhi lecture mein hoon, shaam 5:30 baje call kar sakte hain? Scholarship details bhi chahiye.\nCaller: Sure, maine 5:30 PM ka reminder set kar diya hai!",
        ),
        (
            "New Delhi B2B consultancy confirmed they want 15+ seat Vaani CRM onboarding demo with call recording and quiz proctoring.",
            ["Team of 18 telecallers + 4 counselors", "Impressed by AI call summaries & landline support", "Wants 14-day pilot"],
            ["Needs clarity on Android 15 call recording compatibility"],
            CallRecording.Sentiment.POSITIVE,
            "Share demo login credentials and schedule live product walkthrough",
            "English",
            "Caller: Good morning from Vaani Demo Team! Thanks for requesting a B2B walkthrough.\nLead: We have 18 callers in Delhi and need reliable Android call recording plus quiz monitoring.\nCaller: Awesome — we've enabled full demo sandbox credentials for you to test live today.",
        ),
    ]

    outcomes_cycle = [
        Call.Outcome.INTERESTED,
        Call.Outcome.FOLLOW_UP_REQUIRED,
        Call.Outcome.CALL_BACK,
        Call.Outcome.INTERESTED,
        Call.Outcome.NO_ANSWER,
        Call.Outcome.BUSY,
        Call.Outcome.ADMISSION_DONE,
        Call.Outcome.INTERESTED,
        Call.Outcome.NOT_INTERESTED,
        Call.Outcome.CALL_BACK,
    ]

    calls_seeded = 0
    recordings_seeded = 0
    for i in range(72):
        lead = showcase_leads[i % len(showcase_leads)]
        caller = lead.assigned_caller or (caller1 if i % 2 == 0 else caller2)
        ev_uuid = uuid.uuid5(uuid.NAMESPACE_DNS, f"vaani-demo-showcase-call-{i}")
        days_back = i % 14
        hour_slot = 10 + (i % 8)
        minute_slot = (i * 11) % 55
        started = now - timedelta(days=days_back)
        started = started.replace(hour=min(hour_slot, 18), minute=minute_slot, second=0, microsecond=0)
        if started > now:
            started = now - timedelta(minutes=15 + i * 3)
        outcome = outcomes_cycle[i % len(outcomes_cycle)]
        dur = 0 if outcome in {Call.Outcome.NO_ANSWER, Call.Outcome.BUSY} else (75 + (i * 29) % 240)
        direction = Call.Direction.INBOUND if i % 5 == 0 else Call.Direction.OUTBOUND
        call_obj, created = Call.objects.get_or_create(
            caller=caller,
            client_event_id=ev_uuid,
            defaults={
                "lead": lead,
                "phone_number": lead.phone,
                "direction": direction,
                "started_at": started,
                "ended_at": started + timedelta(seconds=dur),
                "duration_seconds": dur,
                "outcome": outcome,
                "selected_course": lead.preferred_course,
                "selected_course_custom": lead.preferred_course_custom,
                "expected_admission_year": 2026 if outcome == Call.Outcome.INTERESTED else None,
                "notes": f"Demo call #{i + 1} with {lead.name}: {outcome.replace('_', ' ').title()}.",
            },
        )
        if created:
            calls_seeded += 1

        # Attach rich AI-transcribed recordings to the first 12 connected calls
        if i < 12 and dur > 0 and not hasattr(call_obj, "recording"):
            script = ai_call_scripts[i % len(ai_call_scripts)]
            wav_bytes = _synthetic_wav(duration_seconds=4, freq_hz=390.0 + (i % 5) * 35.0)
            sha = hashlib.sha256(wav_bytes).hexdigest()
            rec = CallRecording(
                call=call_obj,
                duration_seconds=dur,
                file_size=len(wav_bytes),
                sha256=sha,
                source_sha256=sha,
                source_type=CallRecording.SourceType.OEM_AUTO_SYNC,
                original_filename=f"demo_call_{lead.phone}_{i + 1}.wav",
                original_format="wav",
                content_type="audio/wav",
                transcript_status=CallRecording.TranscriptStatus.COMPLETED,
                transcript_text=script[6],
                transcript_segments=[
                    {"start": 0.0, "end": 8.5, "text": script[6].splitlines()[0]},
                    {"start": 8.5, "end": 19.0, "text": script[6].splitlines()[1]},
                    {"start": 19.0, "end": 31.0, "text": script[6].splitlines()[2]},
                ],
                ai_summary=script[0],
                ai_key_points=script[1],
                ai_objections=script[2],
                ai_sentiment=script[3],
                ai_next_action=script[4],
                ai_language=script[5],
                ai_provider="demo_ai_showcase",
                transcribed_at=started + timedelta(minutes=2),
            )
            rec.file.save(f"demo_showcase_rec_{call_obj.pk}.wav", ContentFile(wav_bytes), save=True)
            recordings_seeded += 1

    # Also enrich any earlier demo recordings that lacked AI summary
    for idx_r, existing_rec in enumerate(CallRecording.objects.filter(ai_summary="")[:10]):
        sc = ai_call_scripts[idx_r % len(ai_call_scripts)]
        existing_rec.transcript_status = CallRecording.TranscriptStatus.COMPLETED
        existing_rec.ai_summary = sc[0]
        existing_rec.ai_key_points = sc[1]
        existing_rec.ai_objections = sc[2]
        existing_rec.ai_sentiment = sc[3]
        existing_rec.ai_next_action = sc[4]
        existing_rec.ai_language = sc[5]
        existing_rec.transcript_text = sc[6]
        existing_rec.ai_provider = "demo_ai_showcase"
        existing_rec.transcribed_at = now - timedelta(hours=1)
        existing_rec.save()

    stats["calls_seeded"] = calls_seeded
    stats["recordings_seeded"] = recordings_seeded

    # ------------------------------------------------------------------
    # 3. Admissions, Counselling & Due/Upcoming Follow-ups
    # ------------------------------------------------------------------
    adm_leads = [l for l in showcase_leads if l.status == Lead.Status.ADMISSION_DONE]
    colleges = [
        ("Tbilisi State Medical University", "Georgia", "MBBS", Decimal("380000.00")),
        ("Kazan Federal University", "Russia", "MBBS", Decimal("340000.00")),
        ("University of Leeds", "United Kingdom", "MBA", Decimal("450000.00")),
        ("Samarkand State Medical University", "Uzbekistan", "MBBS", Decimal("290000.00")),
        ("Manipal Institute of Technology", "India", "B.Tech CSE", Decimal("310000.00")),
        ("Batumi Shota Rustaveli University", "Georgia", "MBBS", Decimal("365000.00")),
        ("SRM Dental College", "India", "BDS", Decimal("275000.00")),
        ("Orenburg State Medical University", "Russia", "MBBS", Decimal("325000.00")),
        ("Al-Farabi Kazakh National University", "Kazakhstan", "MBBS", Decimal("315000.00")),
    ]
    adm_count = 0
    for idx, lead in enumerate(adm_leads):
        col, country, crs, fee = colleges[idx % len(colleges)]
        if not Admission.objects.filter(lead=lead).exists():
            Admission.objects.create(
                lead=lead,
                caller=lead.assigned_caller or caller1,
                created_by=admin,
                candidate_type=Admission.CandidateType.LEAD,
                country=country,
                college=col,
                course=crs,
                admission_date=today - timedelta(days=(idx % 12) + 1),
                fees=fee,
                notes=f"Confirmed showcase admission for {lead.name} ({col}).",
            )
            adm_count += 1

    cns_leads = [l for l in showcase_leads if l.status in {Lead.Status.INTERESTED, Lead.Status.FOLLOW_UP_REQUIRED}][:8]
    for idx, lead in enumerate(cns_leads):
        if not Counselling.objects.filter(lead=lead).exists():
            Counselling.objects.create(
                lead=lead,
                caller=lead.assigned_caller or caller1,
                created_by=counselor1,
                conducted_at=now - timedelta(days=idx % 6 + 1, hours=2),
                college=colleges[idx % len(colleges)][0],
                course=colleges[idx % len(colleges)][2],
                notes=f"1-on-1 video counselling completed with {lead.name} and parents. Shortlisted 2 universities.",
            )

    # Fresh follow-ups due today & tomorrow
    for idx, lead in enumerate(cns_leads[:6]):
        sched = now + timedelta(hours=2 + idx * 3) if idx % 2 == 0 else now - timedelta(minutes=30 + idx * 15)
        if not FollowUp.objects.filter(lead=lead, status=FollowUp.Status.PENDING).exists():
            FollowUp.objects.create(
                lead=lead,
                caller=lead.assigned_caller or caller1,
                scheduled_at=sched,
                status=FollowUp.Status.PENDING,
                notes=f"Demo follow-up: share brochure & confirm application slot with {lead.name}.",
            )
    stats["admissions_added"] = adm_count

    # ------------------------------------------------------------------
    # 4. Incoming & Missed Enquiry Calls (with audio & B2B landlines!)
    # ------------------------------------------------------------------
    enquiry_specs = [
        ("enq-demo-1", caller1, "+919830991101", "9830991101", "Sandeep Chatterjee (Parent)", "", IncomingEnquiryCall.CallType.RECEIVED, IncomingEnquiryCall.Status.PENDING, 118, 25, True, "", ""),
        ("enq-demo-2", caller1, "03324809914", "3324809914", "Kolkata Travel Desk", "", IncomingEnquiryCall.CallType.MISSED, IncomingEnquiryCall.Status.PENDING, 0, 42, False, "", ""),
        ("enq-demo-3", caller2, "+919830991103", "9830991103", "Priyanka Ghosh", "Priyanka Ghosh", IncomingEnquiryCall.CallType.RECEIVED, IncomingEnquiryCall.Status.RESOLVED, 165, 95, True, Call.Outcome.INTERESTED, "Called inquiring about Georgia MBBS 2026 fees. Sent brochure and saved as CRM lead."),
        ("enq-demo-4", caller2, "02262946200", "2262946200", "Mumbai Overseas Agency", "", IncomingEnquiryCall.CallType.MISSED, IncomingEnquiryCall.Status.CALLED_BACK, 0, 140, False, "", "Called back twice; receptionist asked to call at 4 PM."),
        ("enq-demo-5", caller1, "+919830991105", "9830991105", "Dr. Arindam Sen", "Arindam Sen", IncomingEnquiryCall.CallType.RECEIVED, IncomingEnquiryCall.Status.PENDING, 87, 190, True, "", ""),
        ("enq-demo-6", caller2, "+919830991106", "9830991106", "Unknown Incoming", "", IncomingEnquiryCall.CallType.MISSED, IncomingEnquiryCall.Status.PENDING, 0, 260, False, "", ""),
        ("enq-demo-7", caller1, "+919830991107", "9830991107", "Mousumi Dey", "Mousumi Dey", IncomingEnquiryCall.CallType.RECEIVED, IncomingEnquiryCall.Status.RESOLVED, 142, 480, True, Call.Outcome.FOLLOW_UP_REQUIRED, "Requested apostille quote for 6 degree certificates."),
        ("enq-demo-8", caller2, "01147141414", "1147141414", "Delhi Visa Consultants", "", IncomingEnquiryCall.CallType.RECEIVED, IncomingEnquiryCall.Status.CALLED_BACK, 96, 620, True, "", "Discussed corporate partnership; callback scheduled."),
    ]
    enq_added = 0
    for key, owner, ph, pid, cname, sname, ctype, st, dur, mins_ago, has_rec, outc, note in enquiry_specs:
        ev_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"vaani-demo-{key}")
        started = now - timedelta(minutes=mins_ago)
        enq, created = IncomingEnquiryCall.objects.get_or_create(
            caller=owner,
            client_event_id=ev_id,
            defaults={
                "phone_number": ph,
                "phone_identity": pid,
                "caller_contact_name": cname,
                "student_name": sname,
                "call_type": ctype,
                "status": st,
                "started_at": started,
                "ended_at": started + timedelta(seconds=dur) if dur else started,
                "duration_seconds": dur,
                "device_call_log_id": key,
                "outcome": outc,
                "notes": note,
                "callback_attempts": 2 if st == IncomingEnquiryCall.Status.CALLED_BACK else (1 if st == IncomingEnquiryCall.Status.RESOLVED else 0),
                "last_called_back_at": started + timedelta(minutes=12) if st != IncomingEnquiryCall.Status.PENDING else None,
                "resolved_at": started + timedelta(minutes=18) if st == IncomingEnquiryCall.Status.RESOLVED else None,
            },
        )
        if has_rec and not enq.recording_file:
            wav_bytes = _synthetic_wav(duration_seconds=3, freq_hz=460.0)
            sha = hashlib.sha256(wav_bytes).hexdigest()
            enq.recording_duration_seconds = dur
            enq.recording_file_size = len(wav_bytes)
            enq.recording_sha256 = sha
            enq.recording_source_sha256 = sha
            enq.recording_original_filename = f"{key}.wav"
            enq.recording_original_format = "wav"
            enq.recording_content_type = "audio/wav"
            enq.recording_uploaded_at = started + timedelta(minutes=1)
            enq.recording_file.save(f"{key}.wav", ContentFile(wav_bytes), save=True)
        if created:
            enq_added += 1
    stats["enquiries_added"] = enq_added

    # ------------------------------------------------------------------
    # 5. AiSensy-Grade WhatsApp & Email Messaging Sandbox
    # ------------------------------------------------------------------
    from django.core.management import call_command

    ChannelConfig.objects.update_or_create(
        channel=ChannelConfig.Channel.WHATSAPP,
        defaults={
            "provider": ChannelConfig.Provider.WA_SANDBOX,
            "is_enabled": True,
            "from_name": "Vaani Demo Official",
            "whatsapp_display_phone": "+91 90000 00000 (Sandbox)",
            "public_base_url": "https://demo.vaaniapp.co.in",
            "last_tested_at": now - timedelta(hours=1),
            "last_test_ok": True,
            "last_test_message": "Demo Sandbox ready — simulated instant delivery.",
            "updated_by": admin,
        },
    )
    ChannelConfig.objects.update_or_create(
        channel=ChannelConfig.Channel.EMAIL,
        defaults={
            "provider": ChannelConfig.Provider.WA_SANDBOX,
            "is_enabled": True,
            "from_name": "Vaani Demo CRM",
            "from_email": "demo@demo.vaaniapp.co.in",
            "public_base_url": "https://demo.vaaniapp.co.in",
            "last_tested_at": now - timedelta(hours=1),
            "last_test_ok": True,
            "last_test_message": "Demo Email Sandbox active.",
            "updated_by": admin,
        },
    )
    call_command("seed_messaging_defaults")

    # Mark templates as Meta-Approved in sandbox so the 4-step Broadcast Wizard looks production-ready
    MessageTemplate.objects.filter(wa_meta_status=MessageTemplate.MetaStatus.LOCAL).update(
        wa_meta_status=MessageTemplate.MetaStatus.APPROVED,
        wa_meta_synced_at=now - timedelta(hours=4),
    )

    wa_tpl = MessageTemplate.objects.filter(channel__in=[MessageTemplate.Channel.WHATSAPP, MessageTemplate.Channel.BOTH]).first()
    em_tpl = MessageTemplate.objects.filter(channel__in=[MessageTemplate.Channel.EMAIL, MessageTemplate.Channel.BOTH]).first()

    camp1, c1_new = Campaign.objects.get_or_create(
        name="September 2026 MBBS Brochure Broadcast (Demo)",
        defaults={
            "description": "Targeted WhatsApp campaign sent to High-Intent & Warm MBBS leads.",
            "channel": Campaign.Channel.WHATSAPP,
            "template": wa_tpl,
            "body_text": wa_tpl.body_text if wa_tpl else "Hi {{student_name}}, explore our 2026 MBBS Abroad brochure!",
            "cta_label": "Download Fee Guide",
            "cta_url": "https://demo.vaaniapp.co.in/",
            "status": Campaign.Status.COMPLETED,
            "started_at": now - timedelta(days=2, hours=3),
            "completed_at": now - timedelta(days=2, hours=2),
            "total_recipients": 16,
            "sent_count": 2,
            "delivered_count": 4,
            "read_count": 10,
            "replied_count": 6,
            "failed_count": 0,
            "created_by": admin,
        },
    )
    Campaign.objects.get_or_create(
        name="B2B Apostille Partner Rate Card (Omnichannel)",
        defaults={
            "description": "Dual WhatsApp + Email outreach to Kolkata, Delhi & Mumbai B2B agencies.",
            "channel": Campaign.Channel.BOTH,
            "template": em_tpl or wa_tpl,
            "subject": "Partner Rate Card — 48h Express MEA Apostille",
            "body_text": "Hello {{student_name}}, partner with us for 48-hour express MEA apostille & embassy attestation.",
            "status": Campaign.Status.COMPLETED,
            "started_at": now - timedelta(days=1, hours=4),
            "completed_at": now - timedelta(days=1, hours=3),
            "total_recipients": 12,
            "sent_count": 1,
            "delivered_count": 3,
            "read_count": 5,
            "opened_count": 2,
            "clicked_count": 1,
            "replied_count": 3,
            "created_by": manager,
        },
    )
    Campaign.objects.get_or_create(
        name="Weekend Live Counselling Webinar Reminder",
        defaults={
            "description": "Scheduled WhatsApp reminder 24 hours before Saturday parent webinar.",
            "channel": Campaign.Channel.WHATSAPP,
            "template": wa_tpl,
            "body_text": "Reminder: Join our Saturday 6 PM MBBS Abroad Parent Q&A Webinar!",
            "status": Campaign.Status.SCHEDULED,
            "scheduled_at": now + timedelta(days=1, hours=4),
            "total_recipients": 24,
            "queued_count": 24,
            "created_by": admin,
        },
    )

    # Seed campaign delivery logs + lively 2-way WhatsApp Live Chat threads
    if not MessageLog.objects.filter(campaign=camp1).exists():
        status_seq = [
            MessageLog.Status.READ, MessageLog.Status.READ, MessageLog.Status.READ,
            MessageLog.Status.DELIVERED, MessageLog.Status.READ, MessageLog.Status.SENT,
        ]
        for idx, lead in enumerate(showcase_leads[:16]):
            st = status_seq[idx % len(status_seq)]
            sent_ts = now - timedelta(days=2, hours=2, minutes=idx * 2)
            MessageLog.objects.create(
                channel=MessageLog.Channel.WHATSAPP,
                direction=MessageLog.Direction.OUTBOUND,
                mode=MessageLog.Mode.CAMPAIGN,
                lead=lead,
                campaign=camp1,
                template=wa_tpl,
                recipient_name=lead.name,
                recipient_phone=lead.phone,
                body_text=f"Hi {lead.name}, thank you for connecting with Vaani Demo Admissions! Reply YES to receive the 2026 fee & university shortlist.",
                provider_name="sandbox",
                provider_message_id=f"wamid.demo.camp1.{idx}",
                status=st,
                sent_at=sent_ts,
                delivered_at=sent_ts + timedelta(seconds=6) if st in {MessageLog.Status.DELIVERED, MessageLog.Status.READ} else None,
                read_at=sent_ts + timedelta(minutes=4) if st == MessageLog.Status.READ else None,
                sent_by=admin,
            )

    # 6 Two-Way Live Chat Inbox Threads (recent timestamps so Live Chat looks vibrant!)
    live_chats = [
        (showcase_leads[0], "Hi, can you share your B2B apostille turnaround time for Italy work visa documents?", "Sure! We process MEA apostille in 48 hours with Kolkata doorstep pickup. Shall I share the corporate slab PDF?", "Yes please, send it right away. We have 12 files ready this week!"),
        (showcase_leads[1], "Hello, interested in your 15-seat CRM + call recording demo for our Delhi team.", "Welcome! You can test all features live right here on demo.vaaniapp.co.in. Would 4 PM today work for a quick walkthrough?", "4 PM works perfectly, thanks!"),
        (showcase_leads[14], "Hi sir, Georgia MBBS total 6-year budget including Indian hostel kitna padega?", "Namaste Niharika! Tbilisi State Medical University total package ~₹31–33L aata hai hostel & mess ke saath. Brochure bhej diya hai.", "Thank you! Kal parents ke saath counsellor zoom call book kar dijiye."),
        (showcase_leads[15], "Is education loan support available for BTech / Study Abroad admissions?", "Yes Kunal! We provide official university offer letters & fee structures accepted by SBI, HDFC Credila & Axis Bank.", "Awesome, I will share my 12th marksheet tonight."),
        (showcase_leads[16], "Received the MBA UK shortlist email — can we add University of Manchester as well?", "Done Sanya! Added Manchester & Leeds to your counselor profile. Rohan will review your SOP today.", "Super fast, thank you!"),
        (showcase_leads[17], "Hi, missed your call earlier. Please call back after 5:30 PM today.", "No problem Devika! We have scheduled a priority callback for 5:30 PM IST today.", "Great, talk then."),
    ]
    if not MessageLog.objects.filter(direction=MessageLog.Direction.INBOUND).exists():
        for idx, (lead, in1, out1, in2) in enumerate(live_chats):
            base_t = now - timedelta(minutes=18 + idx * 35)
            m1 = MessageLog.objects.create(
                channel=MessageLog.Channel.WHATSAPP,
                direction=MessageLog.Direction.INBOUND,
                mode=MessageLog.Mode.DIRECT,
                lead=lead,
                recipient_name=lead.name,
                recipient_phone=lead.phone,
                body_text=in1,
                provider_name="sandbox",
                provider_message_id=f"wamid.demo.in1.{idx}",
                status=MessageLog.Status.RECEIVED,
                sent_at=base_t,
            )
            MessageLog.objects.filter(pk=m1.pk).update(created_at=base_t)
            m2 = MessageLog.objects.create(
                channel=MessageLog.Channel.WHATSAPP,
                direction=MessageLog.Direction.OUTBOUND,
                mode=MessageLog.Mode.DIRECT,
                lead=lead,
                recipient_name=lead.name,
                recipient_phone=lead.phone,
                body_text=out1,
                provider_name="sandbox",
                provider_message_id=f"wamid.demo.out1.{idx}",
                status=MessageLog.Status.READ,
                sent_at=base_t + timedelta(minutes=3),
                delivered_at=base_t + timedelta(minutes=3, seconds=4),
                read_at=base_t + timedelta(minutes=4),
                sent_by=caller1 if idx % 2 == 0 else manager,
            )
            MessageLog.objects.filter(pk=m2.pk).update(created_at=base_t + timedelta(minutes=3))
            m3 = MessageLog.objects.create(
                channel=MessageLog.Channel.WHATSAPP,
                direction=MessageLog.Direction.INBOUND,
                mode=MessageLog.Mode.DIRECT,
                lead=lead,
                recipient_name=lead.name,
                recipient_phone=lead.phone,
                body_text=in2,
                provider_name="sandbox",
                provider_message_id=f"wamid.demo.in2.{idx}",
                status=MessageLog.Status.RECEIVED,
                sent_at=base_t + timedelta(minutes=7),
            )
            MessageLog.objects.filter(pk=m3.pk).update(created_at=base_t + timedelta(minutes=7))

    stats["msg_templates"] = MessageTemplate.objects.count()
    stats["msg_campaigns"] = Campaign.objects.count()
    stats["msg_logs"] = MessageLog.objects.count()

    # ------------------------------------------------------------------
    # 6. Employee Quizzes + AI Camera Proctoring & Visual Evidence Gallery
    # ------------------------------------------------------------------
    quiz1, _ = Quiz.objects.get_or_create(
        title="Sales Pitch, CRM & Compliance Certification (AI Proctored Demo)",
        defaults={
            "description": "Evaluates product mastery, objection handling, and CRM workflow compliance with live AI Camera Proctoring.",
            "instructions": "Keep your face clearly centered in the front camera. Answer all 6 questions accurately.",
            "status": Quiz.Status.PUBLISHED,
            "camera_proctoring_enabled": True,
            "max_warnings": 5,
            "auto_submit_on_max_warnings": True,
            "reveal_answers_after_submit": True,
            "show_leaderboard_to_employees": True,
            "pass_percentage": 60,
            "due_at": now + timedelta(days=5),
            "created_by": admin,
            "published_at": now - timedelta(days=2),
        },
    )
    if not quiz1.questions.exists():
        q1_specs = [
            ("Which opening builds highest trust on an inbound lead callback?", "Warm greeting + company name + reference their inquiry", "Ask for fees immediately", "Keep them on silent hold", "Send blank SMS", "A", "Referencing the prospect's inquiry boosts connection rate by 3x."),
            ("When a prospect is busy in class/meeting, what is the right CRM action?", "Log outcome as Busy/Call Back and set a dated Follow-Up reminder", "Mark as Not Interested permanently", "Delete the lead", "Ignore without logging", "A", "Dated follow-ups prevent pipeline leakage."),
            ("True or False: Vaani CRM automatically normalizes Indian STD landline numbers (e.g. 033 / 022 / 011) for direct dialing.", "True", "False", "", "", "A", "Excel-stripped 10-digit STD numbers are normalized with leading 0."),
            ("How does AI Call Recording Studio help sales managers coach callers faster?", "Auto-generates Hinglish/English transcript, summary, key points & objections", "Only shows call duration", "Requires manual Excel typing", "Deletes recordings after 1 hour", "A", "Structured AI briefs highlight objections in seconds."),
            ("What triggers an anti-cheat evidence snapshot during a proctored employee quiz?", "Non-OK face status, head/gaze movement, periodic checkpoints & question turns", "Only at final submit", "Never captures images", "Only when Wi-Fi disconnects", "A", "Multi-trigger snapshots prevent cheating while keeping clean audit trails."),
            ("True or False: An IT Team Lead can assign projects and review due-date extension requests for their IT team.", "True", "False", "", "", "A", "Scoped IT Team Lead workflows keep engineering delivery accountable."),
        ]
        for idx, (qtxt, oa, ob, oc, od, corr, expl) in enumerate(q1_specs, start=1):
            QuizQuestion.objects.create(
                quiz=quiz1,
                order=idx,
                question_type=QuizQuestion.QuestionType.TRUE_FALSE if not oc else QuizQuestion.QuestionType.MCQ,
                question_text=qtxt,
                option_a=oa,
                option_b=ob,
                option_c=oc,
                option_d=od,
                correct_option=corr,
                points=1,
                explanation=expl,
            )

    quiz1_questions = list(quiz1.questions.order_by("order"))
    attempt_profiles = [
        # (user, correct_cnt, duration_sec, warnings, integrity, proctor_status, hours_ago)
        (caller1, 6, 138, 0, 98, QuizAttempt.ProctorStatus.CLEAN, 5),
        (counselor1, 5, 164, 0, 94, QuizAttempt.ProctorStatus.CLEAN, 4),
        (caller2, 5, 205, 1, 82, QuizAttempt.ProctorStatus.FLAGGED, 3),
        (employee1, 4, 248, 2, 66, QuizAttempt.ProctorStatus.FLAGGED, 2),
    ]
    for emp_u, corr_cnt, dur_s, warns, integ, pstat, hrs_ago in attempt_profiles:
        assign, _ = QuizAssignment.objects.get_or_create(
            quiz=quiz1,
            employee=emp_u,
            defaults={
                "assigned_by": admin,
                "status": QuizAssignment.Status.COMPLETED,
                "notified_at": now - timedelta(days=1),
            },
        )
        if assign.status != QuizAssignment.Status.COMPLETED:
            assign.status = QuizAssignment.Status.COMPLETED
            assign.save(update_fields=["status"])
        if not QuizAttempt.objects.filter(assignment=assign).exists():
            total_q = len(quiz1_questions)
            wrong_cnt = max(0, total_q - corr_cnt)
            pct = Decimal(str(round((corr_cnt / total_q) * 100, 2))) if total_q else Decimal("0")
            att = QuizAttempt.objects.create(
                assignment=assign,
                quiz=quiz1,
                employee=emp_u,
                question_order=[q.pk for q in quiz1_questions],
                started_at=now - timedelta(hours=hrs_ago, seconds=dur_s),
                submitted_at=now - timedelta(hours=hrs_ago),
                total_duration_seconds=dur_s,
                total_questions=total_q,
                answered_count=total_q,
                correct_count=corr_cnt,
                wrong_count=wrong_cnt,
                skipped_count=0,
                score_points=corr_cnt,
                max_points=total_q,
                score_percentage=pct,
                passed=pct >= Decimal(quiz1.pass_percentage),
                proctoring_enabled=True,
                warning_count=warns,
                integrity_score=integ,
                proctor_status=pstat,
                proctor_summary={"total_events": 4 + warns, "warnings": warns, "integrity_score": integ},
            )
            for qi, qobj in enumerate(quiz1_questions):
                sel = qobj.correct_option if qi < corr_cnt else ("B" if qobj.correct_option == "A" else "A")
                QuizAnswer.objects.create(
                    attempt=att,
                    question=qobj,
                    selected_option=sel,
                    is_correct=(sel == qobj.correct_option),
                    points_earned=qobj.points if sel == qobj.correct_option else 0,
                    duration_seconds=max(12, dur_s // total_q + (qi - 2) * 3),
                    visit_count=1,
                    answered_at=att.started_at + timedelta(seconds=(qi + 1) * (dur_s // total_q)),
                )
            # Generate crisp JPEG evidence snapshots across Checkpoints, Face Movement & Violations!
            ev_specs = [
                (QuizProctorEvent.EventType.BASELINE, QuizProctorEvent.Severity.INFO, 1, 1, 1.2, -0.8, "Session start face check verified OK", (22, 42, 68), (52, 211, 153)),
                (QuizProctorEvent.EventType.CHECKPOINT, QuizProctorEvent.Severity.INFO, 1, 1, 2.5, 1.1, "Periodic 20s checkpoint — single face centered", (22, 42, 68), (96, 165, 250)),
                (QuizProctorEvent.EventType.FACE_MOVEMENT, QuizProctorEvent.Severity.WARNING, 1, 1, -17.6, 5.4, "Head turned left (yaw -17.6°, pitch 5.4°)", (58, 42, 18), (251, 191, 36)),
            ]
            if warns >= 1:
                ev_specs.append((QuizProctorEvent.EventType.LOOKING_AWAY, QuizProctorEvent.Severity.WARNING, 1, 1, 29.4, -12.1, "Sustained gaze away from screen (yaw +29.4°)", (68, 24, 28), (248, 113, 113)))
            if warns >= 2:
                ev_specs.append((QuizProctorEvent.EventType.MULTIPLE_FACES, QuizProctorEvent.Severity.CRITICAL, 2, 2, 4.1, -2.0, "2 faces detected in camera frame", (78, 18, 26), (239, 68, 68)))

            for e_idx, (etype, sev, fc_c, fc_s, yaw, pitch, detail, bg, acc) in enumerate(ev_specs):
                jpeg = _synthetic_proctor_jpeg(
                    f"{emp_u.get_full_name()} • {etype}",
                    f"{detail}  |  Yaw {yaw:+.1f} deg  Pitch {pitch:+.1f} deg",
                    bg,
                    acc,
                )
                QuizProctorEvent.objects.create(
                    attempt=att,
                    question=quiz1_questions[e_idx % len(quiz1_questions)],
                    event_type=etype,
                    severity=sev,
                    face_count_client=fc_c,
                    face_count_server=fc_s,
                    head_yaw=yaw,
                    head_pitch=pitch,
                    details=detail,
                    snapshot=jpeg,
                    snapshot_mime="image/jpeg",
                    ai_analysis={"server_face_count": fc_s, "likely_obstructed": False, "analyzer": "opencv_haar"},
                )

    # Also assign Quiz 1 as pending to demo_it_lead & demo_it_dev1, plus create Quiz 2 ready to take
    for u_pending in (it_lead, it_devs[0]):
        QuizAssignment.objects.get_or_create(quiz=quiz1, employee=u_pending, defaults={"assigned_by": admin})

    quiz2, _ = Quiz.objects.get_or_create(
        title="Quick Product Onboarding Refresher (No Camera)",
        defaults={
            "description": "Fast 4-question refresher quiz without camera proctoring — ready for live demo taking.",
            "status": Quiz.Status.PUBLISHED,
            "camera_proctoring_enabled": False,
            "pass_percentage": 50,
            "due_at": now + timedelta(days=7),
            "created_by": manager,
            "published_at": now - timedelta(hours=6),
        },
    )
    if not quiz2.questions.exists():
        for idx, (qt, oa, ob, oc, od) in enumerate([
            ("Which tab lets callers view missed unknown incoming calls?", "Enquiry Calls", "Salary Records", "Holiday Calendar", "Expenses"),
            ("What automatically happens at 12:00 AM IST if an employee forgets to end their PC/Mobile shift?", "Auto-closed as Missing Checkout", "Counted as 24 hours overtime", "Account deleted", "Nothing"),
            ("Which Excel export provides monthly payable days + shift summary?", "Monthly Payroll Attendance 3-Sheet Excel", "Browser print only", "Raw SQL dump", "Not available"),
            ("Can callers filter lead import previews by Landlines and Invalid rows?", "Yes, with 1-click filter pills", "No preview exists", "Only mobiles work", "CSV unsupported"),
        ], start=1):
            QuizQuestion.objects.create(
                quiz=quiz2, order=idx, question_type=QuizQuestion.QuestionType.MCQ,
                question_text=qt, option_a=oa, option_b=ob, option_c=oc, option_d=od, correct_option="A", points=1,
            )
    for u_q2 in (caller1, caller2, employee1, it_lead):
        QuizAssignment.objects.get_or_create(quiz=quiz2, employee=u_q2, defaults={"assigned_by": manager})

    stats["quizzes"] = Quiz.objects.count()
    stats["quiz_attempts"] = QuizAttempt.objects.count()
    stats["quiz_proctor_events"] = QuizProctorEvent.objects.count()

    # ------------------------------------------------------------------
    # 7. Windows Desktop Tracker, Active Shifts & PC + Mobile Attendance
    # ------------------------------------------------------------------
    cat_default = ActivityCategory.objects.filter(is_active=True).first()
    if not cat_default:
        cat_default, _ = ActivityCategory.objects.get_or_create(
            slug="general-work",
            defaults={"name": "General Work", "is_active": True},
        )
    pc_users = [
        (it_lead, "LAPTOP-SIDDHARTH-IT", "Windows 11 Pro 24H2", {"code.exe": 14400, "chrome.exe": 5400, "postman.exe": 2700, "teams.exe": 1800}),
        (it_devs[0], "DEV-PC-ARJUN-IT", "Windows 11 Pro 24H2", {"code.exe": 16200, "chrome.exe": 4800, "windowsterminal.exe": 2400, "figma.exe": 1200}),
        (employee1, "PC-ANANYA-OPS", "Windows 11 Home 23H2", {"excel.exe": 11400, "chrome.exe": 7800, "winword.exe": 3600, "outlook.exe": 1800}),
        (manager, "WORKSTATION-PRIYA-MGR", "Windows 11 Pro 24H2", {"chrome.exe": 12600, "excel.exe": 6600, "teams.exe": 3600, "powerpnt.exe": 1800}),
    ]

    for idx_pc, (pc_u, mname, os_ver, app_map) in enumerate(pc_users):
        if not getattr(pc_u, "desktop_tracking_enabled", False):
            pc_u.desktop_tracking_enabled = True
            pc_u.save(update_fields=["desktop_tracking_enabled"])
        dev_uuid = f"demo-pc-{pc_u.username}"
        ddev, _ = DesktopDevice.objects.update_or_create(
            user=pc_u,
            device_uuid=dev_uuid,
            defaults={
                "machine_name": mname,
                "os_version": os_ver,
                "client_version": "1.3.1",
                "auth_token_hash": hashlib.sha256(f"demo-token-{pc_u.username}".encode()).hexdigest(),
                "is_approved": True,
                "is_active": True,
                "is_revoked": False,
                "last_seen_at": now - timedelta(seconds=20 + idx_pc * 10),
            },
        )
        # 7 days of DesktopDailySummary + Attendance (PC source)
        for d_off in range(1, 8):
            dt_day = today - timedelta(days=d_off)
            if dt_day.weekday() == 6:
                continue
            act_sec = sum(app_map.values()) - (d_off % 3) * 900
            idle_sec = 1800 + (d_off % 4) * 300
            DesktopDailySummary.objects.update_or_create(
                user=pc_u,
                date=dt_day,
                defaults={
                    "total_active_seconds": act_sec,
                    "total_idle_seconds": idle_sec,
                    "total_break_seconds": 2700,
                    "untracked_seconds": 600,
                    "expected_work_seconds": 28800,
                    "tracking_coverage": 92 + (idx_pc % 6),
                    "app_usage_summary": app_map,
                },
            )
            cin = timezone.make_aware(datetime.combine(dt_day, time(9, 45 + idx_pc * 3)), tz)
            cout = timezone.make_aware(datetime.combine(dt_day, time(18, 20 + idx_pc * 4)), tz)
            Attendance.objects.get_or_create(
                employee=pc_u,
                date=dt_day,
                defaults={
                    "status": "PRESENT",
                    "checked_in": cin,
                    "checked_out": cout,
                    "login_remark": f"Desktop Tracker ({mname})",
                },
            )

        # Active shift TODAY so Live PC Tracking & Attendance show live working employees right now!
        today_start = timezone.make_aware(datetime.combine(today, time(9, 40 + idx_pc * 5)), tz)
        if today_start > now:
            today_start = now - timedelta(hours=2)
        att_today, _ = Attendance.objects.get_or_create(
            employee=pc_u,
            date=today,
            defaults={
                "status": "PRESENT",
                "checked_in": today_start,
                "login_remark": f"Desktop Tracker ({mname})",
            },
        )
        ws = WorkSession.objects.filter(
            user=pc_u, status__in=[WorkSession.Status.ACTIVE, WorkSession.Status.PAUSED]
        ).first()
        if not ws:
            ws = WorkSession.objects.create(
                user=pc_u,
                attendance=att_today,
                date=today,
                status=WorkSession.Status.ACTIVE,
                started_at=today_start,
            )
        if not ws.segments.exists():
            WorkActivitySegment.objects.create(
                session=ws,
                category=cat_default,
                started_at=ws.started_at,
                note=f"Desktop work ({mname})",
            )
        ts, _ = DesktopTrackingSession.objects.get_or_create(
            user=pc_u,
            device=ddev,
            work_session=ws,
            defaults={
                "started_at": today_start,
                "last_heartbeat_at": now - timedelta(seconds=15),
                "total_active_seconds": 12600 + idx_pc * 900,
                "total_idle_seconds": 1140,
            },
        )
        # Seed 8 recent buckets + app usage for today's live timeline
        if not ts.activity_buckets.exists():
            app_names = list(app_map.keys())
            for b_i in range(8):
                b_end = now - timedelta(minutes=b_i * 5)
                b_start = b_end - timedelta(minutes=5)
                is_idle = b_i == 4
                bkt = DesktopActivityBucket.objects.create(
                    tracking_session=ts,
                    device=ddev,
                    work_session=ws,
                    user=pc_u,
                    bucket_id=uuid.uuid5(uuid.NAMESPACE_DNS, f"demo-bkt-{pc_u.username}-{today.isoformat()}-{b_i}"),
                    bucket_start=b_start,
                    bucket_end=b_end,
                    active_seconds=45 if is_idle else 280,
                    idle_seconds=255 if is_idle else 20,
                    state=DesktopActivityBucket.State.IDLE if is_idle else DesktopActivityBucket.State.ACTIVE,
                )
                DesktopAppUsage.objects.create(
                    bucket=bkt,
                    process_name=app_names[b_i % len(app_names)],
                    duration_seconds=220 if not is_idle else 45,
                )

        # Today's DailySummary so today's date filter on /pc-tracking/ shows populated numbers immediately
        DesktopDailySummary.objects.update_or_create(
            user=pc_u,
            date=today,
            defaults={
                "total_active_seconds": 12600 + idx_pc * 900,
                "total_idle_seconds": 1140,
                "total_break_seconds": 900,
                "untracked_seconds": 300,
                "expected_work_seconds": 28800,
                "tracking_coverage": 95,
                "app_usage_summary": {k: v // 2 for k, v in app_map.items()},
            },
        )

    # Active TODAY mobile shifts + attendance for callers too (Mobile APK source)
    for idx_m, mob_u in enumerate((caller1, caller2, counselor1)):
        m_start = timezone.make_aware(datetime.combine(today, time(9, 45 + idx_m * 5)), tz)
        if m_start > now:
            m_start = now - timedelta(hours=2)
        m_att, _ = Attendance.objects.get_or_create(
            employee=mob_u,
            date=today,
            defaults={
                "status": "PRESENT",
                "checked_in": m_start,
                "login_remark": "Mobile APK Attendance (Verified)",
            },
        )
        m_ws = WorkSession.objects.filter(
            user=mob_u, status__in=[WorkSession.Status.ACTIVE, WorkSession.Status.PAUSED]
        ).first()
        if not m_ws:
            m_ws = WorkSession.objects.create(
                user=mob_u,
                attendance=m_att,
                date=today,
                status=WorkSession.Status.ACTIVE,
                started_at=m_start,
            )
        if not m_ws.segments.exists():
            WorkActivitySegment.objects.create(
                session=m_ws,
                category=cat_default,
                started_at=m_ws.started_at,
                note="Mobile APK active shift",
            )

    stats["desktop_devices"] = DesktopDevice.objects.count()
    stats["desktop_summaries"] = DesktopDailySummary.objects.count()

    # ------------------------------------------------------------------
    # 8. IT Team Lead Projects, Completion Reviews & Due-Date Extension
    # ------------------------------------------------------------------
    proj_specs = [
        ("Vaani SaaS Billing & Multi-Tenant Architecture", it_devs[0], it_lead, Project.Status.IN_PROGRESS, 4, "Implement Organization model, workspace routing & subscription guardrails."),
        ("Android Caller App v2.7 Multi-Workspace Chooser", it_devs[0], it_lead, Project.Status.PENDING_REVIEW, 1, "Completed workspace resolver, QR deep-link login & polling optimization. Ready for IT Lead approval."),
        ("Automated Regression Suite for Quizzes & Messaging", it_devs[1], it_lead, Project.Status.IN_PROGRESS, 2, "End-to-end tests covering AI camera proctoring snapshots & Meta webhook verification."),
        ("Windows Desktop Tracker MSIX Store Package", it_devs[1], it_lead, Project.Status.COMPLETED, -3, "Packaged signed MSIX build and verified DPAPI token isolation."),
        ("Q4 Admission Portal SEO & Core Web Vitals", employee1, admin, Project.Status.IN_PROGRESS, 6, "Updated structured JSON-LD schema, WebP hero images, and sitemap."),
    ]
    created_projs = {}
    for title, emp, ab, st, due_off, desc in proj_specs:
        proj, _ = Project.objects.get_or_create(
            title=title,
            employee=emp,
            defaults={
                "description": desc,
                "created_by": ab,
                "assigned_by": ab,
                "due_date": today + timedelta(days=due_off),
                "status": st,
                "completion_requested_at": now - timedelta(hours=3) if st == Project.Status.PENDING_REVIEW else None,
                "completion_reviewed_at": now - timedelta(days=2) if st == Project.Status.COMPLETED else None,
                "reviewed_by": ab if st == Project.Status.COMPLETED else None,
            },
        )
        created_projs[title] = proj

    ext_proj = created_projs.get("Automated Regression Suite for Quizzes & Messaging")
    if ext_proj and not ProjectDueDateExtensionRequest.objects.filter(project=ext_proj, status=ProjectDueDateExtensionRequest.Status.PENDING).exists():
        ProjectDueDateExtensionRequest.objects.create(
            project=ext_proj,
            requested_by=it_devs[1],
            current_due_date=ext_proj.due_date,
            requested_due_date=today + timedelta(days=5),
            reason="Adding extra real-device OnePlus & Poco Android 15 call recording test cases before sign-off.",
            status=ProjectDueDateExtensionRequest.Status.PENDING,
        )
    stats["projects"] = Project.objects.count()

    # ------------------------------------------------------------------
    # 9. Fresh TODAY Employee Location Live Pins & Kolkata Route Trail
    # ------------------------------------------------------------------
    kolkata_routes = {
        caller1: [
            (22.5726, 88.4310), (22.5742, 88.4335), (22.5768, 88.4352),
            (22.5795, 88.4320), (22.5812, 88.4290), (22.5830, 88.4275),
        ],
        caller2: [
            (22.5551, 88.3526), (22.5580, 88.3550), (22.5615, 88.3578),
            (22.5648, 88.3610), (22.5675, 88.3635),
        ],
        employee1: [
            (22.5867, 88.4171), (22.5880, 88.4205), (22.5902, 88.4240),
            (22.5920, 88.4282),
        ],
    }
    loc_added = 0
    for emp_l, coords in kolkata_routes.items():
        sess = CallerSession.objects.filter(caller=emp_l, logged_out_at__isnull=True).order_by("-logged_in_at").first()
        if not sess:
            sess = CallerSession.objects.create(
                caller=emp_l,
                verified_at=now - timedelta(hours=3),
                expires_at=now + timedelta(hours=6),
                last_seen=now - timedelta(seconds=25),
                foreground=True,
                active_seconds=10800,
                latitude=coords[-1][0],
                longitude=coords[-1][1],
                location_state="ACTIVE",
                location_state_at=now - timedelta(seconds=25),
            )
        else:
            sess.last_seen = now - timedelta(seconds=25)
            sess.expires_at = now + timedelta(hours=6)
            sess.latitude = coords[-1][0]
            sess.longitude = coords[-1][1]
            sess.location_state = "ACTIVE"
            sess.location_state_at = now - timedelta(seconds=25)
            sess.save(update_fields=["last_seen", "expires_at", "latitude", "longitude", "location_state", "location_state_at"])

        if not EmployeeLocationPoint.objects.filter(employee=emp_l, recorded_at__date=today).exists():
            for p_idx, (lat, lng) in enumerate(coords):
                rec_at = now - timedelta(minutes=(len(coords) - p_idx) * 14)
                EmployeeLocationPoint.objects.get_or_create(
                    session=sess,
                    recorded_at=rec_at,
                    defaults={
                        "employee": emp_l,
                        "latitude": lat,
                        "longitude": lng,
                        "accuracy": 11.5,
                        "speed": 6.2 if p_idx < len(coords) - 1 else 0.0,
                        "source": "android_gps",
                        "platform": "android",
                        "mocked": False,
                    },
                )
                loc_added += 1
    stats["today_location_points"] = loc_added

    # ------------------------------------------------------------------
    # 10. Work Reports, Notices, Team Chat & Points Leaderboard
    # ------------------------------------------------------------------
    report_entries = [
        (caller1, today - timedelta(days=1), "Completed 42 outbound calls, 6 hot MBBS leads qualified, 2 admissions handed off to counseling."),
        (caller2, today - timedelta(days=1), "Followed up with 34 leads, resolved 4 incoming enquiry callbacks, sent WhatsApp brochures."),
        (it_lead, today - timedelta(days=1), "Reviewed IT team sprint deliverables, finalized SaaS multi-tenant schema & security hardening."),
        (it_devs[0], today - timedelta(days=1), "Implemented single-use WebView SSO tickets, Android workspace resolver & pushed build."),
        (employee1, today - timedelta(days=1), "Verified 18 apostille partner records and reconciled November payroll attendance sheets."),
    ]
    for rep_u, rep_dt, rep_txt in report_entries:
        WorkReport.objects.get_or_create(
            employee=rep_u,
            date=rep_dt,
            defaults={"notes": rep_txt, "submitted_by": rep_u},
        )

    notices_spec = [
        ("Welcome to Vaani Demo — Full 2026 Feature Showcase", "Explore AI Call Recordings, AiSensy WhatsApp Sandbox, Employee Quizzes with AI Proctoring, Incoming Enquiry Calls, Windows PC Tracker, IT Team Lead Projects, and Vaani AI Voice Bot."),
        ("Monthly Target Sprint — Q4 Admissions & B2B Apostille", "All callers who complete 35+ qualified calls/day and keep follow-up SLA under 2 hours earn bonus leaderboard points!"),
        ("Mandatory Quiz: Sales Pitch & Compliance Certification", "Please complete the AI-proctored certification quiz before Friday 6:00 PM via the Vaani Caller App or CRM Quizzes tab."),
    ]
    for n_title, n_body in notices_spec:
        Notice.objects.get_or_create(
            title=n_title,
            defaults={"body": n_body, "created_by": admin},
        )

    general_ch = ChatChannel.objects.filter(kind=ChatChannel.Kind.GENERAL).first()
    if not general_ch:
        general_ch, _ = ChatChannel.objects.get_or_create(
            name="General",
            defaults={
                "kind": ChatChannel.Kind.GENERAL,
                "description": "General coordination channel for the Vaani Demo team.",
                "created_by": admin,
            },
        )
    if general_ch and general_ch.messages.count() < 6:
        chat_lines = [
            (admin, "Good morning team! Welcome to our live Vaani CRM Demo workspace — all modules are synced for today's client walkthrough."),
            (manager, "Morning everyone! 36 fresh B2B & MBBS leads are loaded in the pipeline and our WhatsApp campaign already has 6 inbound replies."),
            (caller1, "Just closed 2 Georgia MBBS admissions and logged 12 AI-transcribed call recordings!"),
            (it_lead, "IT team dashboard is live — Arjun submitted the Android v2.7 build for review and Meera's regression suite is in progress."),
            (counselor1, "Parent counselling slots for 4 PM and 5:30 PM are confirmed. Ready to demonstrate Lead 360° timelines!"),
        ]
        for idx_c, (sender, body) in enumerate(chat_lines):
            ChatMessage.objects.get_or_create(
                channel=general_ch,
                sender=sender,
                text=body,
            )

    # Points Leaderboard entries
    for idx_p, (p_u, pts, lbl) in enumerate([
        (caller1, 45, "Verified MBBS Admission Bonus (Demo)"),
        (caller1, 25, "High-Intent Call Conversion Streak"),
        (caller2, 35, "Verified Study Abroad Admission Bonus"),
        (caller2, 20, "Zero Missed Follow-Up SLA Bonus"),
    ]):
        PointsEntry.objects.get_or_create(
            event_key=f"demo-showcase-pts-{p_u.username}-{idx_p}",
            defaults={
                "caller": p_u,
                "event": PointsEntry.Event.VERIFIED_ADMISSION if "Admission" in lbl else PointsEntry.Event.INTERESTED_LEAD,
                "points": pts,
                "reason": lbl,
                "recorded_by": admin,
            },
        )

    stats["total_leads"] = Lead.objects.count()
    stats["total_calls"] = Call.objects.count()
    stats["total_recordings"] = CallRecording.objects.count()
    stats["total_attendance"] = Attendance.objects.count()
    return stats
