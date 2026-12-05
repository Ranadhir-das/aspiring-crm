"""
Vaani CRM Floating AI Search Bot & Voice Assistant Engine.

Architecture:
- Hybrid Intelligence:
  1. Zero-key bilingual (English + Hindi Devanagari + Hinglish) deterministic NLU parser
     that runs in <30ms with zero external API keys required.
  2. Optional cloud LLM intent/slot extractor (Gemini / Groq / OpenAI) when API keys are
     configured in Django settings — sends ONLY the user's command text and non-sensitive
     filter schema (never private CRM lead/call/finance records), and falls back cleanly.
- Multi-Turn Conversation Flow:
  - Clarifies ambiguous employee names or vague report requests with clickable quick chips.
  - Supports short follow-up refinements ("download excel", "yesterday", "only incoming",
    "open that page") against the previous turn context.
- Strict Security & RBAC:
  - 100% read-only queries; never mutates CRM data.
  - Reuses Vaani CRM's exact scoping helpers (visible_leads, visible_calls, visible_followups,
    get_attendance_records, build_payroll_attendance_report, can_view_employee, FINANCE roles).
  - Excel exports use TimestampSigner tokens bound to request.user.pk + live RBAC re-check
    and formula-injection sanitization (sanitize_cell).
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, time, timedelta
import difflib
import json
import logging
import re
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.urls import reverse
from django.utils import timezone

from apps.accounts.capabilities import (
    can_access_calling_workspace,
    is_caller_capable,
    is_management_user,
)
from apps.accounts.models import User
from apps.calls.models import Call, CallRecording
from apps.followups.models import FollowUp
from apps.leads.models import Admission, Lead

from .attendance_services import (
    build_payroll_attendance_report,
    format_seconds_to_hms,
    get_attendance_records,
    parse_month_bounds,
)
from .employee_links import can_view_employee
from .export_utils import (
    export_assistant_table_excel,
    export_attendance_excel,
    export_calls_excel,
    export_leads_excel,
    export_payroll_attendance_excel,
    format_dt as export_format_dt,
    format_duration as export_format_duration,
)
from .forms import ACCESS, MANAGEMENT
from .models import (
    Attendance,
    Expense,
    Invoice,
    LeaveRequest,
    Payment,
    Payroll,
    PayrollQuery,
    Project,
    WorkReport,
)
from .views import visible_calls, visible_followups, visible_leads

logger = logging.getLogger(__name__)

EXPORT_SIGNER_SALT = "vaani-assistant-export-v1"
EXPORT_TOKEN_MAX_AGE = 3600  # 1 hour
FINANCE_ROLES = {"SUPER_ADMIN", "ADMIN", "ACCOUNTANT"}
ADMIN_ROLES = {"SUPER_ADMIN", "ADMIN"}

MONTH_NAME_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

OUTCOME_PATTERNS: list[tuple[str, str, list[str]]] = [
    (Call.Outcome.NOT_INTERESTED, "Not Interested", [r"\bnot\s+interested\b", r"\buninterested\b", r"\bni\b"]),
    (Call.Outcome.INTERESTED, "Interested", [r"\binterested\b", r"\binterest\b"]),
    (Call.Outcome.ADMISSION_DONE, "Admission Done", [r"\badmission\s+done\b", r"\badmitted\b", r"\benrolled\b"]),
    (Call.Outcome.CALL_BACK, "Call Back", [r"\bcall\s*back\b", r"\bcallback\b", r"\bcall\s+later\b"]),
    (Call.Outcome.NO_ANSWER, "No Answer", [r"\bno\s+answer\b", r"\bunanswered\b", r"\bnot\s+picked\b", r"\bmissed\s+call\b"]),
    (Call.Outcome.BUSY, "Busy", [r"\bbusy\b"]),
    (Call.Outcome.WRONG_NUMBER, "Wrong Number", [r"\bwrong\s+number\b", r"\bwrong\s+no\b"]),
    (Call.Outcome.NOT_REACHABLE, "Not Reachable", [r"\bnot\s+reachable\b", r"\bunreachable\b", r"\bswitched\s+off\b"]),
    (Call.Outcome.DISCONNECTED, "Disconnected", [r"\bdisconnected\b", r"\bcut\s+call\b"]),
    (Call.Outcome.RINGING, "Ringing", [r"\bringing\b"]),
    (Call.Outcome.CONVERTED, "Converted", [r"\bconverted\b"]),
    (Call.Outcome.FOLLOW_UP_REQUIRED, "Follow-up Required", [r"\bfollow[\s-]*up\s+required\b"]),
    (Call.Outcome.B2B, "B2B", [r"\bb2b\b"]),
]

LEAD_STATUS_PATTERNS: list[tuple[str, str, list[str]]] = [
    (Lead.Status.NOT_INTERESTED, "Not Interested", [r"\bnot\s+interested\b", r"\buninterested\b"]),
    (Lead.Status.INTERESTED, "Interested", [r"\binterested\b"]),
    (
        Lead.Status.PENDING,
        "Pending",
        [
            r"\bpending\b",
            r"\buncalled\b",
            r"\buncontacted\b",
            r"\bnot\s+called(?:\s+yet)?\b",
            r"\byet\s+to\s+(?:be\s+)?called\b",
            r"\bto\s+be\s+called\b",
            r"\bleft\s+to\s+call\b",
            r"\bcalls?\s+left\b",
            r"\bremaining\s+calls?\b",
            r"\bcalls?\s+remaining\b",
            r"\bfresh\s+leads?\b",
            r"\bnew\s+leads?\b",
        ],
    ),
    (Lead.Status.CALL_BACK, "Call Back", [r"\bcall\s*back\b", r"\bcallback\b"]),
    (Lead.Status.ADMISSION_DONE, "Admission Done", [r"\badmission\s+done\b", r"\badmitted\b"]),
    (Lead.Status.CONVERTED, "Converted", [r"\bconverted\b"]),
    (Lead.Status.NO_ANSWER, "No Answer", [r"\bno\s+answer\b", r"\bunanswered\b", r"\bnot\s+picked\b"]),
    (Lead.Status.BUSY, "Busy", [r"\bbusy\b"]),
    (Lead.Status.WRONG_NUMBER, "Wrong Number", [r"\bwrong\s+number\b", r"\bwrong\s+no\b"]),
    (Lead.Status.NOT_REACHABLE, "Not Reachable", [r"\bnot\s+reachable\b", r"\bunreachable\b", r"\bswitched\s+off\b"]),
    (Lead.Status.DISCONNECTED, "Disconnected", [r"\bdisconnected\b"]),
    (Lead.Status.RINGING, "Ringing", [r"\bringing\b"]),
    (Lead.Status.NO_CANDIDATE, "No Candidate", [r"\bno\s+candidate\b"]),
    (Lead.Status.ALL_WAITING, "Call Waiting", [r"\bcall\s+waiting\b"]),
    (Lead.Status.FORWARDED_CALLS, "Forwarded Calls", [r"\bforwarded\s+calls?\b"]),
    (Lead.Status.FOLLOW_UP_REQUIRED, "Follow-up Required", [r"\bfollow[\s-]*up\s+required\b"]),
    (Lead.Status.B2B, "B2B", [r"\bb2b\b"]),
    (Lead.Status.CALLED, "Called", [r"\bcalled\s+leads?\b"]),
]

STOPWORDS = {
    "a", "an", "the", "of", "for", "to", "in", "on", "at", "by", "from", "with", "about",
    "me", "my", "mine", "our", "us", "i", "please", "plz", "pls", "give", "get", "show",
    "tell", "find", "search", "list", "fetch", "pull", "generate", "create", "make", "export",
    "download", "file", "excel", "xlsx", "sheet", "spreadsheet", "csv", "report", "reports",
    "data", "details", "detail", "info", "information", "summary", "status", "stats",
    "count", "total", "how", "many", "much", "who", "what", "which", "where", "is", "are",
    "was", "were", "be", "been", "have", "has", "had", "did", "do", "does", "can", "could",
    "would", "want", "need", "open", "go", "take", "forward", "redirect", "navigate", "visit",
    "page", "screen", "today", "todays", "yesterday", "tomorrow", "week", "month", "year",
    "day", "days", "this", "last", "past", "previous", "current", "all", "any", "every",
    "everyone", "overall", "lifetime", "ever", "time", "lead", "leads", "prospect", "prospects",
    "student", "students", "call", "calls", "called", "calling", "dialed", "dialled", "caller",
    "callers", "employee", "employees", "staff", "team", "member", "members", "user", "users",
    "interested", "uninterested", "not", "no", "hot", "warm", "cold", "incoming", "inbound",
    "outgoing", "outbound", "external", "unlisted", "direct", "recording", "recordings",
    "transcript", "transcripts", "ai", "insights", "sentiment", "objection", "objections",
    "attendance", "present", "absent", "leave", "leaves", "payroll", "payment", "salary",
    "payable", "followup", "followups", "follow", "up", "ups", "overdue", "pending", "missed",
    "scheduled", "due", "upcoming", "completed", "remaining", "left", "uncalled", "uncontacted",
    "fresh", "new", "yet", "still", "callback", "callbacks", "answer", "unanswered", "busy",
    "wrong", "number", "reachable", "unreachable", "disconnected", "ringing", "candidate",
    "waiting", "forwarded", "required", "converted", "admitted", "enrolled", "unassigned",
    "assigned", "admission", "admissions", "counselling", "counseling", "pc", "desktop",
    "tracker", "tracking", "work", "project", "projects", "finance", "revenue", "expense",
    "expenses", "invoice", "invoices", "most", "highest", "maximum", "max", "top", "best",
    "least", "lowest", "wise", "breakdown", "per", "each", "ranking", "compare", "vs",
    "instead", "actually", "meant", "mean", "switch", "filter", "more", "less",
    "ka", "ki", "ke", "ko", "se", "mein", "me", "aaj", "kal", "ab", "tak", "baki", "baaki",
    "kitne", "kitna", "kitni", "kul", "nahi", "hua", "hue", "hai", "hain", "dikhao", "batao",
    "bhejo", "chahiye", "kholo", "nikalo", "karo", "wala", "wale", "wali", "check", "see",
    "view", "only", "just", "also", "and", "or", "now", "right", "their", "his", "her", "same",
}


# ---------------------------------------------------------------------------
# Role-Aware CRM Sitemap Registry
# ---------------------------------------------------------------------------

def _perm_any(user: User) -> bool:
    return bool(user and user.is_authenticated and getattr(user, "role", None) in ACCESS)


def _perm_call(user: User) -> bool:
    return can_access_calling_workspace(user)


def _perm_manage(user: User) -> bool:
    return is_management_user(user)


def _perm_admin(user: User) -> bool:
    return getattr(user, "role", None) in ADMIN_ROLES


def _perm_finance(user: User) -> bool:
    return getattr(user, "role", None) in FINANCE_ROLES


def _perm_staff(user: User) -> bool:
    return bool(getattr(user, "is_staff", False))


CRM_PAGES: list[dict[str, Any]] = [
    {
        "key": "dashboard",
        "title": "Overview Dashboard",
        "url_name": "web:dashboard",
        "desc": "Main CRM KPI overview, call trends, lead pipeline, and top performers.",
        "keywords": ["overview", "dashboard", "home", "main page", "kpi"],
        "perm": _perm_call,
    },
    {
        "key": "employee-reports",
        "title": "Employee Reports",
        "url_name": "web:employee-reports",
        "desc": "Visual employee activity and call breakdown reports.",
        "keywords": ["employee report", "employee reports", "visual report", "staff report"],
        "perm": _perm_any,
    },
    {
        "key": "leads",
        "title": "Lead Directory",
        "url_name": "web:leads",
        "desc": "Search, filter, assign, and export all leads with AI readiness scores.",
        "keywords": ["lead", "leads", "lead directory", "hot leads", "pipeline", "prospects"],
        "perm": _perm_call,
    },
    {
        "key": "lead-import",
        "title": "Import Leads",
        "url_name": "web:lead-import",
        "desc": "Upload CSV/Excel lead sheets or paste numbers to import into CRM.",
        "keywords": ["import leads", "upload leads", "bulk import", "lead upload"],
        "perm": _perm_manage,
    },
    {
        "key": "lead-routing",
        "title": "Lead Routing",
        "url_name": "web:lead-routing",
        "desc": "Configure automatic lead routing and service assignment rules.",
        "keywords": ["lead routing", "routing", "auto assign", "lead distribution"],
        "perm": _perm_manage,
    },
    {
        "key": "website-integrations",
        "title": "Website Integrations",
        "url_name": "web:website-integrations",
        "desc": "Manage inbound website form sources and API credentials.",
        "keywords": ["website integration", "website integrations", "webhook", "api key", "form source"],
        "perm": _perm_manage,
    },
    {
        "key": "calls",
        "title": "Call Activity",
        "url_name": "web:calls",
        "desc": "All outgoing and incoming calls with outcomes, durations, recordings, and Excel export.",
        "keywords": ["calls", "call activity", "call log", "call logs", "incoming calls", "outgoing calls"],
        "perm": _perm_call,
    },
    {
        "key": "enquiry-calls",
        "title": "Enquiry Calls (Incoming & Missed)",
        "url_name": "web:enquiry-calls",
        "desc": "New incoming and missed enquiry calls scanned from callers' devices with recordings, callback tracking, and lead conversion.",
        "keywords": ["enquiry call", "enquiry calls", "inquiry call", "inquiry calls", "missed calls", "missed enquiries", "incoming enquiries"],
        "perm": _perm_manage,
    },
    {
        "key": "external-calls",
        "title": "External Calls / Feedback",
        "url_name": "web:external-calls",
        "desc": "Direct / unlisted external phone calls and feedback outside CRM leads.",
        "keywords": ["external call", "external calls", "unlisted calls", "direct calls"],
        "perm": _perm_manage,
    },
    {
        "key": "recordings",
        "title": "Call Recordings & AI Insights",
        "url_name": "web:call-recordings",
        "desc": "Audio playback vault, AI transcripts, call summaries, sentiment, and objections.",
        "keywords": ["recording", "recordings", "call recordings", "audio", "transcript", "ai insights"],
        "perm": _perm_call,
    },
    {
        "key": "followups",
        "title": "Follow-ups",
        "url_name": "web:followups",
        "desc": "Scheduled, due today, and overdue lead follow-ups.",
        "keywords": ["follow up", "follow-up", "followups", "follow-ups", "callbacks", "reminders"],
        "perm": _perm_call,
    },
    {
        "key": "admissions",
        "title": "Admissions",
        "url_name": "web:admissions",
        "desc": "Enrolled students, lead conversions, external admissions, and fee values.",
        "keywords": ["admission", "admissions", "enrollments", "conversions", "enrolled students"],
        "perm": _perm_call,
    },
    {
        "key": "counselling",
        "title": "Counselling",
        "url_name": "web:counselling",
        "desc": "Walk-in, online, and Google Meet counselling sessions.",
        "keywords": ["counselling", "counseling", "counselling list"],
        "perm": _perm_manage,
    },
    {
        "key": "counselor-desk",
        "title": "Counselor Desk",
        "url_name": "web:counselor-desk",
        "desc": "Counselor lead assignments and desk notes.",
        "keywords": ["counselor desk", "counsellor desk"],
        "perm": _perm_manage,
    },
    {
        "key": "admission-requests",
        "title": "Admission Requests",
        "url_name": "web:admission-requests",
        "desc": "Pending admission approval requests from counselors.",
        "keywords": ["admission request", "admission requests"],
        "perm": _perm_manage,
    },
    {
        "key": "apostilles",
        "title": "Apostille",
        "url_name": "web:apostilles",
        "desc": "Apostille records and processing.",
        "keywords": ["apostille", "apostilles"],
        "perm": _perm_admin,
    },
    {
        "key": "apostille-leads",
        "title": "Apostille Leads",
        "url_name": "web:apostille-leads",
        "desc": "Dedicated apostille leads pipeline.",
        "keywords": ["apostille lead", "apostille leads"],
        "perm": _perm_admin,
    },
    {
        "key": "employees",
        "title": "All Employees",
        "url_name": "web:employees",
        "desc": "Employee accounts, roles, designations, and activation management.",
        "keywords": ["all employees", "employees", "staff list", "staff directory", "accounts"],
        "perm": _perm_manage,
    },
    {
        "key": "people-overview",
        "title": "People Overview",
        "url_name": "web:people-overview",
        "desc": "Team attendance pulse, work reports, projects, and active shifts.",
        "keywords": ["people overview", "people", "workforce overview", "hr overview"],
        "perm": _perm_manage,
    },
    {
        "key": "team",
        "title": "Caller Team",
        "url_name": "web:team",
        "desc": "Caller directory with live shifts, incoming/outgoing calls, recordings, and hot leads.",
        "keywords": ["caller team", "team", "callers", "calling team"],
        "perm": _perm_manage,
    },
    {
        "key": "performance",
        "title": "Performance Leaderboard",
        "url_name": "web:performance",
        "desc": "Caller and staff performance rankings, calls, recordings, points, and PC hours.",
        "keywords": ["performance", "leaderboard", "rankings", "points", "top performers"],
        "perm": _perm_manage,
    },
    {
        "key": "reports",
        "title": "Work Reports",
        "url_name": "web:reports",
        "desc": "Daily employee work reports and project time entries.",
        "keywords": ["work report", "work reports", "daily report", "daily reports"],
        "perm": _perm_any,
    },
    {
        "key": "attendance",
        "title": "Attendance & Monthly Payment Report",
        "url_name": "web:attendance",
        "desc": "Monthly payment attendance summary, 3-sheet Excel export, and daily shift logs.",
        "keywords": ["attendance", "payment report", "monthly attendance", "shift log", "shifts", "absent", "present"],
        "perm": _perm_any,
    },
    {
        "key": "pc-tracking",
        "title": "PC Work Tracking",
        "url_name": "web:pc-tracking-dashboard",
        "desc": "Live desktop tracker status, active hours, and daily/monthly PC reports.",
        "keywords": ["pc tracking", "pc work tracking", "desktop tracker", "workstation", "computer activity"],
        "perm": _perm_any,
    },
    {
        "key": "workforce-activity",
        "title": "Workforce Activity",
        "url_name": "web:workforce-activity",
        "desc": "Live shift sessions, breaks, and activity timelines.",
        "keywords": ["workforce activity", "shift sessions", "breaks"],
        "perm": _perm_any,
    },
    {
        "key": "caller-sessions",
        "title": "Employee Sessions",
        "url_name": "web:caller-sessions",
        "desc": "Active mobile and desktop app login sessions.",
        "keywords": ["employee sessions", "caller sessions", "active sessions", "devices"],
        "perm": _perm_manage,
    },
    {
        "key": "employee-locations",
        "title": "Employee Locations",
        "url_name": "web:employee-locations",
        "desc": "Branch geofence and shift location check-ins.",
        "keywords": ["employee location", "employee locations", "gps", "geofence"],
        "perm": _perm_admin,
    },
    {
        "key": "messaging",
        "title": "Messaging & Campaigns",
        "url_name": "messaging:hub",
        "desc": "WhatsApp and messaging campaigns hub.",
        "keywords": ["messaging", "campaigns", "whatsapp", "bulk message"],
        "perm": lambda u: _perm_manage(u) or _perm_call(u),
    },
    {
        "key": "chat",
        "title": "Team Chat",
        "url_name": "web:chat-home",
        "desc": "Internal team chat channels.",
        "keywords": ["team chat", "chat", "channels"],
        "perm": _perm_any,
    },
    {
        "key": "notices",
        "title": "Notices",
        "url_name": "web:notices",
        "desc": "Company notices and announcements.",
        "keywords": ["notices", "notice", "announcements"],
        "perm": _perm_any,
    },
    {
        "key": "employee-home",
        "title": "My Workspace",
        "url_name": "web:employee-home",
        "desc": "Personal shift status, attendance, PC time, calls, and work reports.",
        "keywords": ["my workspace", "workspace", "employee home", "my dashboard"],
        "perm": _perm_any,
    },
    {
        "key": "leaves",
        "title": "Leave Requests",
        "url_name": "web:leaves",
        "desc": "Apply for or review employee leave requests.",
        "keywords": ["leave", "leaves", "leave requests", "time off"],
        "perm": _perm_any,
    },
    {
        "key": "holidays",
        "title": "Holiday Calendar",
        "url_name": "web:holidays",
        "desc": "Company holiday calendar.",
        "keywords": ["holiday", "holidays", "holiday calendar"],
        "perm": _perm_any,
    },
    {
        "key": "projects",
        "title": "Projects",
        "url_name": "web:projects",
        "desc": "Assigned projects, due dates, and completion reviews.",
        "keywords": ["project", "projects", "tasks"],
        "perm": _perm_any,
    },
    {
        "key": "finance-overview",
        "title": "Finance Overview",
        "url_name": "web:finance-overview",
        "desc": "Receipts, expenses, salary payouts, and open payroll queries.",
        "keywords": ["finance", "finance overview", "accounts", "revenue overview"],
        "perm": _perm_finance,
    },
    {
        "key": "expenses",
        "title": "Expenses",
        "url_name": "web:expenses",
        "desc": "Company expenses ledger.",
        "keywords": ["expense", "expenses", "spending"],
        "perm": _perm_finance,
    },
    {
        "key": "invoices",
        "title": "Invoices & Revenue",
        "url_name": "web:invoices",
        "desc": "Customer invoices and payment receipts.",
        "keywords": ["invoice", "invoices", "revenue", "payments", "billing"],
        "perm": _perm_finance,
    },
    {
        "key": "customers",
        "title": "Customers",
        "url_name": "web:customers",
        "desc": "Billing customer directory.",
        "keywords": ["customer", "customers"],
        "perm": _perm_finance,
    },
    {
        "key": "payroll",
        "title": "Salary Records",
        "url_name": "web:payroll",
        "desc": "Recorded salary payments and payroll queries.",
        "keywords": ["payroll", "salary", "salary records", "payslip", "salaries"],
        "perm": _perm_any,
    },
    {
        "key": "branches",
        "title": "Branches & Offices",
        "url_name": "web:branches",
        "desc": "Office locations, geofences, and branch assignments.",
        "keywords": ["branch", "branches", "office", "offices"],
        "perm": _perm_admin,
    },
    {
        "key": "services",
        "title": "Service Catalog",
        "url_name": "web:services",
        "desc": "Configured CRM services and caller eligibility.",
        "keywords": ["service catalog", "services", "caller eligibility"],
        "perm": _perm_manage,
    },
    {
        "key": "photo-attendance",
        "title": "Attendance Photo Review",
        "url_name": "web:photo-attendance",
        "desc": "Pending attendance selfie & enrollment photo verifications.",
        "keywords": ["photo attendance", "photo review", "selfie review"],
        "perm": _perm_manage,
    },
    {
        "key": "activity-log",
        "title": "Activity Log",
        "url_name": "web:activity-log",
        "desc": "System-wide audit events and activity log.",
        "keywords": ["activity log", "audit log", "audit events"],
        "perm": _perm_admin,
    },
]


def _page_url(page_def: dict[str, Any], params: dict[str, Any] | None = None) -> str:
    try:
        base = reverse(page_def["url_name"])
    except Exception:
        base = "/dashboard/"
    if params:
        clean = {k: str(v) for k, v in params.items() if v not in (None, "")}
        if clean:
            return f"{base}?{urlencode(clean)}"
    return base


def _user_display_name(u: User | None) -> str:
    if not u:
        return "Unassigned"
    return (u.get_full_name() or "").strip() or u.username


def _format_duration_short(seconds: int | float | None) -> str:
    sec = max(0, int(seconds or 0))
    if sec >= 3600:
        return f"{sec // 3600}h {(sec % 3600) // 60}m"
    if sec >= 60:
        return f"{sec // 60}m {sec % 60}s"
    return f"{sec}s"


def _slug_part(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return s[:32] or "all"


# ---------------------------------------------------------------------------
# Signed Export Token Helpers
# ---------------------------------------------------------------------------

def create_export_token(user: User, kind: str, params: dict[str, Any]) -> str:
    payload = {
        "uid": user.pk,
        "kind": kind,
        "params": params,
    }
    return signing.dumps(payload, salt=EXPORT_SIGNER_SALT)


def build_export_url(user: User, kind: str, params: dict[str, Any]) -> str:
    token = create_export_token(user, kind, params)
    return f"{reverse('web:assistant-export')}?{urlencode({'token': token})}"


def verify_export_token(user: User, token: str) -> dict[str, Any]:
    if not token:
        raise PermissionDenied("Missing export token.")
    try:
        payload = signing.loads(token, salt=EXPORT_SIGNER_SALT, max_age=EXPORT_TOKEN_MAX_AGE)
    except signing.SignatureExpired as exc:
        raise PermissionDenied("Export link expired. Ask Vaani AI to generate a fresh Excel file.") from exc
    except signing.BadSignature as exc:
        raise PermissionDenied("Invalid export token.") from exc

    if not isinstance(payload, dict) or payload.get("uid") != user.pk:
        raise PermissionDenied("This export link belongs to another account.")
    return payload


# ---------------------------------------------------------------------------
# Role-Tailored Starter Suggestions
# ---------------------------------------------------------------------------

def get_starter_suggestions(user: User) -> list[dict[str, str]]:
    can_manage = is_management_user(user)
    can_call = can_access_calling_workspace(user)
    can_finance = getattr(user, "role", None) in FINANCE_ROLES

    if can_manage:
        chips = [
            {"label": "Interested calls today (Excel)", "prompt": "Give me an excel file of interested leads calls today"},
            {"label": "Who is absent today?", "prompt": "Who is absent today?"},
            {"label": "Monthly payment attendance Excel", "prompt": "Give me monthly payment attendance excel report"},
            {"label": "Incoming calls & recordings today", "prompt": "Show incoming calls and recordings today"},
            {"label": "Hot AI leads (Excel)", "prompt": "Give me an excel of hot AI leads"},
            {"label": "Overdue follow-ups", "prompt": "Show overdue follow-ups"},
        ]
        if can_finance:
            chips.append({"label": "Finance summary this month", "prompt": "Show finance summary this month"})
        return chips

    if can_call:
        return [
            {"label": "My interested calls today (Excel)", "prompt": "Give me an excel of my interested calls today"},
            {"label": "My hot AI leads", "prompt": "Show my hot AI leads"},
            {"label": "My overdue follow-ups", "prompt": "Show my overdue follow-ups"},
            {"label": "My attendance this month", "prompt": "Show my attendance this month"},
            {"label": "Open call recordings", "prompt": "Open call recordings"},
        ]

    return [
        {"label": "My attendance this month", "prompt": "Show my attendance this month"},
        {"label": "My work reports", "prompt": "Show my work reports this month"},
        {"label": "My active projects", "prompt": "Show my projects"},
        {"label": "My PC tracking hours", "prompt": "Show my PC tracking today"},
        {"label": "Open My Workspace", "prompt": "Open my workspace"},
    ]


# ---------------------------------------------------------------------------
# Bilingual Text Normalization & Date / Entity Extraction
# ---------------------------------------------------------------------------

HINGLISH_VOICE_REPLACEMENTS: list[tuple[str, str]] = [
    (r"\b(intarested|intrested|intareste?d)\b", "interested"),
    (r"\b(panding|pendings|pnding)\b", "pending"),
    (r"\b(baki|baaki|baqi)\s+(calls?|kols?)\b", "pending calls"),
    (r"\b(baki|baaki|baqi)\s+(leads?|lids?)\b", "pending leads"),
    (r"\b(calls?|kols?)\s+(baki|baaki|baqi)\b", "pending calls"),
    (r"\b(leads?|lids?)\s+(baki|baaki|baqi)\b", "pending leads"),
    (r"\bcall\s+nahi\s+(?:hua|kiya|kiye|huye)\b", "uncalled"),
    (r"\bab\s+tak\b", "all time"),
    (r"\b(kitne|kitna|kitni)\b", "how many"),
    (r"\b(kul)\b", "total"),
    (r"\b(kols|kaals|kauls)\b", "calls"),
    (r"\b(kol|kaal|kaul)\b", "call"),
    (r"\b(eksel|eksail|exel|excell)\b", "excel"),
    (r"\b(rikordings|rikording|rekording)\b", "recordings"),
    (r"\b(atendens|atendence|haajiri|hajiri|upasthiti)\b", "attendance"),
    (r"\b(riports|riport)\b", "report"),
    (r"\b(leeds|lids)\b", "leads"),
    (r"\b(leed|lid)\b", "lead"),
    (r"\b(pholoaps?|foloaps?)\b", "followups"),
    (r"\b(edamishan|edmishan|admishan)\b", "admission"),
    (r"\b(inakaming|inkaming)\b", "incoming"),
    (r"\b(autgoing|aautgoing)\b", "outgoing"),
    (r"\b(emploe|employi|karmchari)\b", "employee"),
    (r"\b(sailari|seleri|vetan)\b", "salary"),
    (r"\b(pement|bhugtan)\b", "payment"),
    (r"\b(phaail|phail)\b", "file"),
    (r"\b(dikhaao|dikhao|bataao|batao)\b", "show"),
    (r"\b(kholo|kholiye)\b", "open"),
    (r"\b(kaa)\b", "ka"),
    (r"\b(kee)\b", "ki"),
]


def _normalize_query(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    # Transliterate Devanagari Hindi voice dictation to Hinglish if present
    if re.search(r"[\u0900-\u097F]", text):
        try:
            from apps.calls.ai_transcription import devanagari_to_hinglish
            text = devanagari_to_hinglish(text)
        except Exception:
            pass
    # Normalize common voice/typing & Hindi transliteration variants
    text = re.sub(r"\bto\s+day\b", "today", text, flags=re.I)
    text = re.sub(r"\bfollow\s+ups?\b", "followups", text, flags=re.I)
    text = re.sub(r"\bfollow-ups?\b", "followups", text, flags=re.I)
    text = re.sub(r"\bcall\s+backs?\b", "callback", text, flags=re.I)
    for pattern, repl in HINGLISH_VOICE_REPLACEMENTS:
        text = re.sub(pattern, repl, text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _parse_date_range(text_lower: str, today: date) -> dict[str, Any]:
    """
    Returns dict: {start_date, end_date, label, preset, month_key, explicit}
    """
    # Explicit YYYY-MM-DD (one or two dates)
    iso_matches = re.findall(r"\b(20\d{2}-\d{2}-\d{2})\b", text_lower)
    if iso_matches:
        try:
            d1 = date.fromisoformat(iso_matches[0])
            d2 = date.fromisoformat(iso_matches[1]) if len(iso_matches) > 1 else d1
            if d2 < d1:
                d1, d2 = d2, d1
            label = d1.strftime("%d %b %Y") if d1 == d2 else f"{d1.strftime('%d %b')} – {d2.strftime('%d %b %Y')}"
            return {
                "start_date": d1.isoformat(),
                "end_date": d2.isoformat(),
                "label": label,
                "preset": "custom",
                "month_key": f"{d1.year:04d}-{d1.month:02d}",
                "explicit": True,
            }
        except ValueError:
            pass

    if re.search(r"\b(today|todays|today's|aaj)\b", text_lower):
        return {
            "start_date": today.isoformat(),
            "end_date": today.isoformat(),
            "label": f"Today ({today.strftime('%d %b')})",
            "preset": "today",
            "month_key": f"{today.year:04d}-{today.month:02d}",
            "explicit": True,
        }

    if re.search(r"\b(yesterday|yesterdays|yesterday's|kal)\b", text_lower):
        y = today - timedelta(days=1)
        return {
            "start_date": y.isoformat(),
            "end_date": y.isoformat(),
            "label": f"Yesterday ({y.strftime('%d %b')})",
            "preset": "yesterday",
            "month_key": f"{y.year:04d}-{y.month:02d}",
            "explicit": True,
        }

    m_days = re.search(r"\b(?:last|past|pichle)\s+(\d{1,3})\s+(?:days?|din)\b", text_lower)
    if m_days:
        n = max(1, min(365, int(m_days.group(1))))
        d1 = today - timedelta(days=n - 1)
        return {
            "start_date": d1.isoformat(),
            "end_date": today.isoformat(),
            "label": f"Last {n} days",
            "preset": f"last_{n}_days",
            "month_key": f"{today.year:04d}-{today.month:02d}",
            "explicit": True,
        }

    if re.search(r"\b(this\s+week|current\s+week|iss?\s+hafte|is\s+week)\b", text_lower):
        mon = today - timedelta(days=today.weekday())
        return {
            "start_date": mon.isoformat(),
            "end_date": today.isoformat(),
            "label": f"This week ({mon.strftime('%d %b')} – {today.strftime('%d %b')})",
            "preset": "this_week",
            "month_key": f"{today.year:04d}-{today.month:02d}",
            "explicit": True,
        }

    if re.search(r"\b(last\s+week|previous\s+week|pichle\s+hafte)\b", text_lower):
        prev_sun = today - timedelta(days=today.weekday() + 1)
        prev_mon = prev_sun - timedelta(days=6)
        return {
            "start_date": prev_mon.isoformat(),
            "end_date": prev_sun.isoformat(),
            "label": f"Last week ({prev_mon.strftime('%d %b')} – {prev_sun.strftime('%d %b')})",
            "preset": "last_week",
            "month_key": f"{prev_mon.year:04d}-{prev_mon.month:02d}",
            "explicit": True,
        }

    if re.search(r"\b(last\s+month|previous\s+month|pichle\s+mahine)\b", text_lower):
        first_this = today.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        first_prev = last_prev.replace(day=1)
        return {
            "start_date": first_prev.isoformat(),
            "end_date": last_prev.isoformat(),
            "label": first_prev.strftime("%B %Y"),
            "preset": "last_month",
            "month_key": f"{first_prev.year:04d}-{first_prev.month:02d}",
            "explicit": True,
        }

    if re.search(r"\b(this\s+month|current\s+month|iss?\s+mahine|monthly|mtd)\b", text_lower):
        first = today.replace(day=1)
        return {
            "start_date": first.isoformat(),
            "end_date": today.isoformat(),
            "label": first.strftime("%B %Y"),
            "preset": "this_month",
            "month_key": f"{first.year:04d}-{first.month:02d}",
            "explicit": True,
        }

    # Named month e.g. "November", "Nov 2026", "for October"
    m_month = re.search(
        r"\b(" + "|".join(MONTH_NAME_MAP.keys()) + r")\b(?:\s+(20\d{2}))?",
        text_lower,
    )
    if m_month:
        mo = MONTH_NAME_MAP[m_month.group(1)]
        yr = int(m_month.group(2)) if m_month.group(2) else today.year
        if not m_month.group(2) and mo > today.month:
            yr = today.year - 1
        last_day = calendar.monthrange(yr, mo)[1]
        d1 = date(yr, mo, 1)
        d2 = date(yr, mo, last_day)
        if yr == today.year and mo == today.month:
            d2 = min(d2, today)
        return {
            "start_date": d1.isoformat(),
            "end_date": d2.isoformat(),
            "label": d1.strftime("%B %Y"),
            "preset": "named_month",
            "month_key": f"{yr:04d}-{mo:02d}",
            "explicit": True,
        }

    if re.search(r"\b(all\s+time|overall|lifetime|ever)\b", text_lower):
        return {
            "start_date": "",
            "end_date": "",
            "label": "All time",
            "preset": "all",
            "month_key": f"{today.year:04d}-{today.month:02d}",
            "explicit": True,
        }

    return {
        "start_date": "",
        "end_date": "",
        "label": "",
        "preset": "",
        "month_key": f"{today.year:04d}-{today.month:02d}",
        "explicit": False,
    }


def _candidate_employees(user: User) -> list[User]:
    if is_management_user(user) or getattr(user, "role", None) in FINANCE_ROLES:
        return list(User.objects.filter(is_active=True).order_by("first_name", "last_name", "username"))
    return [user]


def _resolve_employee(text_norm: str, user: User) -> dict[str, Any]:
    """
    Resolves employee reference from query text strictly within RBAC scope.
    Returns:
      {
        "mode": "none" | "self" | "all" | "matched" | "ambiguous" | "unmatched",
        "user": User | None,
        "candidates": list[User],
        "raw_mention": str,
      }
    """
    text_lower = text_norm.lower()
    candidates = _candidate_employees(user)

    # Explicit "any employee" / "all employees" / "everyone"
    if re.search(
        r"\b(any\s+(?:employee|caller|staff|agent|member|one)|all\s+(?:employees?|callers?|staff|agents?|team)|everyone|every\s+(?:employee|caller)|koi\s+bhi|sabhi)\b",
        text_lower,
    ):
        if is_management_user(user) or getattr(user, "role", None) in FINANCE_ROLES:
            return {"mode": "all", "user": None, "candidates": [], "raw_mention": "all employees"}
        return {"mode": "self", "user": user, "candidates": [], "raw_mention": "my"}

    # Explicit self-reference
    if re.search(r"\b(my|mine|myself|mera|meri|mere|apna|apni)\b", text_lower) and not re.search(
        r"\b(?:by|for|of)\s+[a-z]{3,}", text_lower
    ):
        return {"mode": "self", "user": user, "candidates": [], "raw_mention": "my"}

    if not is_management_user(user) and getattr(user, "role", None) not in FINANCE_ROLES:
        # Regular employee/caller is always scoped to themselves; check if they explicitly tried another person's name
        m_other = re.search(r"\b(?:by|of|for)\s+([a-z][a-z0-9._-]{2,})(?:\s+([a-z][a-z0-9._-]{2,}))?", text_lower)
        if m_other:
            word1 = m_other.group(1)
            self_tokens = {
                (user.username or "").lower(),
                (user.first_name or "").lower(),
                (user.last_name or "").lower(),
                "me", "myself", "my",
            }
            if word1 not in STOPWORDS and word1 not in self_tokens:
                return {"mode": "restricted_other", "user": user, "candidates": [], "raw_mention": word1}
        return {"mode": "self", "user": user, "candidates": [], "raw_mention": "self"}

    # 1. Exact full name or username match anywhere in text (longest first)
    exact_matches: list[User] = []
    for emp in candidates:
        full = (emp.get_full_name() or "").strip().lower()
        uname = (emp.username or "").strip().lower()
        if full and len(full) >= 3 and re.search(r"\b" + re.escape(full) + r"\b", text_lower):
            exact_matches.append(emp)
        elif uname and len(uname) >= 3 and re.search(r"\b" + re.escape(uname) + r"\b", text_lower):
            exact_matches.append(emp)

    if len(exact_matches) == 1:
        return {"mode": "matched", "user": exact_matches[0], "candidates": exact_matches, "raw_mention": _user_display_name(exact_matches[0])}
    if len(exact_matches) > 1:
        # Prefer longest full name match
        exact_matches.sort(key=lambda u: len(_user_display_name(u)), reverse=True)
        top_len = len(_user_display_name(exact_matches[0]))
        top_group = [u for u in exact_matches if len(_user_display_name(u)) == top_len]
        if len(top_group) == 1:
            return {"mode": "matched", "user": top_group[0], "candidates": top_group, "raw_mention": _user_display_name(top_group[0])}
        return {"mode": "ambiguous", "user": None, "candidates": exact_matches[:6], "raw_mention": _user_display_name(exact_matches[0])}

    # 2. First-name / last-name token match anywhere in text
    first_matches: list[User] = []
    matched_token = ""
    tokens_in_text = set(re.findall(r"\b[a-z][a-z0-9._-]{2,}\b", text_lower))
    useful_tokens = [t for t in tokens_in_text if t not in STOPWORDS and t not in MONTH_NAME_MAP]
    for emp in candidates:
        fn = (emp.first_name or "").strip().lower()
        ln = (emp.last_name or "").strip().lower()
        un = (emp.username or "").strip().lower()
        for tok in useful_tokens:
            if (fn and len(fn) >= 3 and tok == fn) or (ln and len(ln) >= 3 and tok == ln) or (un and len(un) >= 3 and tok == un):
                if emp not in first_matches:
                    first_matches.append(emp)
                    matched_token = tok

    if len(first_matches) == 1:
        return {"mode": "matched", "user": first_matches[0], "candidates": first_matches, "raw_mention": matched_token}
    if len(first_matches) > 1:
        return {"mode": "ambiguous", "user": None, "candidates": first_matches[:6], "raw_mention": matched_token}

    # 3. Explicit preposition extraction ("by Rahul", "for Priya", "Rahul's calls", "employee Vikram")
    mention_patterns = [
        r"\b(?:by|for|of|from|caller|employee|agent)\s+([a-z][a-z0-9._-]{2,}(?:\s+[a-z][a-z0-9._-]{2,})?)",
        r"\b([a-z][a-z0-9._-]{2,})'s\b",
        r"\b([a-z][a-z0-9._-]{2,})\s+(?:ka|ki|ke)\b",
    ]
    extracted_raw = ""
    for pat in mention_patterns:
        for m in re.finditer(pat, text_lower):
            cand_phrase = m.group(1).strip()
            parts = [p for p in cand_phrase.split() if p not in STOPWORDS and p not in MONTH_NAME_MAP]
            if parts:
                extracted_raw = " ".join(parts)
                break
        if extracted_raw:
            break

    if extracted_raw:
        # Prefix / substring / fuzzy match against candidates
        fuzzy_hits: list[tuple[float, User]] = []
        for emp in candidates:
            full = _user_display_name(emp).lower()
            fn = (emp.first_name or "").lower()
            un = (emp.username or "").lower()
            if extracted_raw in full or extracted_raw in un:
                fuzzy_hits.append((0.95, emp))
            else:
                ratio = max(
                    difflib.SequenceMatcher(None, extracted_raw, full).ratio(),
                    difflib.SequenceMatcher(None, extracted_raw, fn).ratio() if fn else 0.0,
                    difflib.SequenceMatcher(None, extracted_raw, un).ratio() if un else 0.0,
                )
                if ratio >= 0.78:
                    fuzzy_hits.append((ratio, emp))
        if fuzzy_hits:
            fuzzy_hits.sort(key=lambda pair: -pair[0])
            best_score = fuzzy_hits[0][0]
            close = [u for sc, u in fuzzy_hits if sc >= best_score - 0.06]
            if len(close) == 1:
                return {"mode": "matched", "user": close[0], "candidates": close, "raw_mention": extracted_raw}
            return {"mode": "ambiguous", "user": None, "candidates": close[:6], "raw_mention": extracted_raw}
        return {"mode": "unmatched", "user": None, "candidates": [], "raw_mention": extracted_raw}

    return {"mode": "none", "user": None, "candidates": [], "raw_mention": ""}


def _extract_outcome(text_lower: str) -> tuple[str, str]:
    for code, label, patterns in OUTCOME_PATTERNS:
        for pat in patterns:
            if re.search(pat, text_lower):
                return code, label
    return "", ""


def _extract_lead_status(text_lower: str) -> tuple[str, str]:
    for code, label, patterns in LEAD_STATUS_PATTERNS:
        for pat in patterns:
            if re.search(pat, text_lower):
                return code, label
    return "", ""


def _extract_direction(text_lower: str) -> str:
    if re.search(r"\b(incoming|inbound|received)\b", text_lower):
        return Call.Direction.INBOUND
    if re.search(r"\b(outgoing|outbound|dialed|dialled)\b", text_lower):
        return Call.Direction.OUTBOUND
    return ""


def _extract_temperature(text_lower: str) -> str:
    if re.search(r"\bhot\b", text_lower):
        return Lead.Temperature.HOT
    if re.search(r"\bwarm\b", text_lower):
        return Lead.Temperature.WARM
    if re.search(r"\bcold\b", text_lower):
        return Lead.Temperature.COLD
    return ""


def _extract_phone(text_norm: str) -> str:
    m = re.search(r"(?:\+?\d[\d\s-]{8,14}\d)", text_norm)
    if not m:
        return ""
    digits = re.sub(r"\D", "", m.group(0))
    return digits[-10:] if len(digits) >= 10 else (digits if len(digits) >= 6 else "")


def _detect_page_match(text_lower: str, user: User) -> tuple[dict[str, Any] | None, bool]:
    """
    Returns (matched_page_def, permitted).
    """
    best_page = None
    best_score = 0
    for page_def in CRM_PAGES:
        score = 0
        title_l = page_def["title"].lower()
        if title_l in text_lower:
            score = max(score, 100 + len(title_l))
        for kw in page_def["keywords"]:
            if re.search(r"\b" + re.escape(kw) + r"\b", text_lower):
                score = max(score, 50 + len(kw) * 2)
        if score > best_score:
            best_score = score
            best_page = page_def
    if not best_page or best_score < 54:
        return None, False
    return best_page, bool(best_page["perm"](user))


# ---------------------------------------------------------------------------
# Optional Privacy-Safe Cloud LLM Slot Extractor (Auto-Fallback)
# ---------------------------------------------------------------------------

def _get_configured_llm_provider() -> tuple[str, str]:
    """Returns (provider_name, api_key) if any cloud LLM key is configured, else ('', '')."""
    gemini_key = (getattr(settings, "AI_GEMINI_API_KEY", "") or "").strip()
    groq_key = (getattr(settings, "AI_GROQ_API_KEY", "") or "").strip()
    openai_key = (getattr(settings, "AI_OPENAI_API_KEY", "") or "").strip()
    if gemini_key:
        return "gemini", gemini_key
    if groq_key:
        return "groq", groq_key
    if openai_key:
        return "openai", openai_key
    return "", ""


def _try_llm_parse(message: str, today: date) -> tuple[dict[str, Any] | None, str]:
    """
    Optionally uses Gemini / Groq / OpenAI ONLY when an API key is configured in settings.
    Sends ONLY the user's natural language command + allowed intent taxonomy (ZERO CRM rows).
    Returns (parsed_slots_dict | None, ai_mode).
    """
    provider, api_key = _get_configured_llm_provider()
    if not provider or not api_key:
        return None, "smart_nlu"

    system_prompt = (
        "You are an intent and filter parser for Vaani CRM (telecalling & workforce CRM). "
        f"Today is {today.isoformat()}. "
        "CRITICAL DOMAIN RULES: "
        "1. 'pending calls', 'calls pending', 'left to call', 'remaining calls', 'uncalled' mean uncalled/pending LEADS -> intent='leads_search', lead_status='PENDING' (NOT calls_report). "
        "2. 'overdue calls', 'scheduled calls', 'pending callbacks', 'due callbacks' mean Follow-ups -> intent='followups_report'. "
        "3. 'interested leads calls today' or completed call logs -> intent='calls_report'. "
        "4. 'total ...' without 'today'/'yesterday'/'this week'/'this month' -> date_preset='all'. "
        "Return ONLY valid JSON with keys: "
        "intent (one of: calls_report, leads_search, recordings_search, employee_lookup, "
        "performance_summary, attendance_report, followups_report, admissions_report, "
        "pc_tracking, work_reports, projects_report, finance_summary, navigate, global_search, clarify_report), "
        "export_excel (bool), wants_navigate (bool), employee_name (string or empty), "
        "date_preset (today|yesterday|this_week|last_week|this_month|last_month|all|empty), "
        "outcome (INTERESTED|NOT_INTERESTED|CALL_BACK|NO_ANSWER|BUSY|ADMISSION_DONE|CONVERTED|empty), "
        "lead_status (PENDING|CALLED|INTERESTED|NOT_INTERESTED|CALL_BACK|NO_ANSWER|BUSY|WRONG_NUMBER|ADMISSION_DONE|CONVERTED|empty), "
        "direction (INBOUND|OUTBOUND|empty), temperature (HOT|WARM|COLD|empty)."
    )

    try:
        import requests

        raw_text = ""
        if provider == "gemini":
            model = getattr(settings, "AI_GEMINI_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash"
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            resp = requests.post(
                url,
                json={
                    "contents": [{"parts": [{"text": f"{system_prompt}\nUser command: {message}"}]}],
                    "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
                },
                timeout=5,
            )
            if resp.ok:
                data = resp.json()
                raw_text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
        elif provider == "groq":
            model = (
                getattr(settings, "AI_GROQ_LLM_MODEL", None)
                or getattr(settings, "AI_GROQ_CHAT_MODEL", None)
                or "llama-3.3-70b-versatile"
            )
            resp = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "temperature": 0,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": message},
                    ],
                },
                timeout=5,
            )
            if resp.ok:
                raw_text = resp.json()["choices"][0]["message"]["content"]
        elif provider == "openai":
            model = (
                getattr(settings, "AI_OPENAI_LLM_MODEL", None)
                or getattr(settings, "AI_OPENAI_CHAT_MODEL", None)
                or "gpt-4o-mini"
            )
            resp = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "temperature": 0,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": message},
                    ],
                },
                timeout=5,
            )
            if resp.ok:
                raw_text = resp.json()["choices"][0]["message"]["content"]

        if raw_text:
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict) and parsed.get("intent"):
                return parsed, provider
    except Exception as exc:
        logger.debug("Optional LLM assistant parser fallback to deterministic NLU: %s", exc)

    return None, "smart_nlu"


# ---------------------------------------------------------------------------
# Intent Classification & Slot Parsing
# ---------------------------------------------------------------------------

def _classify_intent(
    text_norm: str,
    user: User,
    today: date,
    llm_hint: dict[str, Any] | None = None,
    current_path: str = "",
) -> dict[str, Any]:
    tl = text_norm.lower()
    date_info = _parse_date_range(tl, today)
    emp_info = _resolve_employee(text_norm, user)
    outcome_code, outcome_label = _extract_outcome(tl)
    lead_status_code, lead_status_label = _extract_lead_status(tl)
    direction = _extract_direction(tl)
    temperature = _extract_temperature(tl)
    phone = _extract_phone(text_norm)

    export_excel = bool(re.search(
        r"\b(excel|xlsx|xls|spreadsheet|sheet|export|download|csv|file)\b", tl
    ))
    wants_navigate = bool(re.search(
        r"^(?:open|go\s+to|goto|take\s+me(?:\s+to)?|forward(?:\s+me)?(?:\s+to)?|redirect(?:\s+me)?(?:\s+to)?|navigate(?:\s+to)?|visit|jump\s+to|kholo)\b|"
        r"\b(?:open\s+(?:the\s+)?page|take\s+me\s+to|forward\s+me\s+to|go\s+to\s+(?:the\s+)?|kholo|le\s+chalo)\b",
        tl,
    ))
    external_only = bool(re.search(r"\b(external\s+calls?|unlisted\s+calls?|direct\s+calls?)\b", tl))
    has_recording = bool(re.search(r"\b(with\s+recording|recorded|has\s+recording)\b", tl))
    wants_breakdown = bool(re.search(
        r"\b(who\s+has\s+(?:the\s+)?(?:most|highest|max|maximum|more)|caller[\s-]*wise|employee[\s-]*wise|"
        r"by\s+caller|by\s+employee\s+breakdown|breakdown|ranking|per\s+caller|per\s+employee|each\s+caller|each\s+employee)\b",
        tl,
    ))
    wants_total_all_time = bool(
        not date_info.get("explicit")
        and re.search(r"\b(total|overall|all\s+(?:calls?|leads?|recordings?|admissions?|followups?)|ever|lifetime)\b", tl)
    )

    # Greeting / Help
    if re.fullmatch(r"(hi|hello|hey|namaste|hii+|help|what\s+can\s+you\s+do|menu|commands|\?)", tl):
        return {
            "intent": "help",
            "date": date_info,
            "emp": emp_info,
            "export_excel": False,
            "wants_navigate": False,
        }

    # Semantic detectors for telecalling domain disambiguation
    is_explicit_followup = bool(re.search(
        r"\b(followups?|overdue\s+(?:follow|calls?|callbacks?)|due\s+(?:today|callbacks?|calls?)|"
        r"scheduled\s+(?:calls?|callbacks?)|upcoming\s+(?:calls?|callbacks?)|"
        r"pending\s+callbacks?|callbacks?\s+pending|callbacks?\s+due|missed\s+callbacks?|reminders?)\b",
        tl,
    ))
    # In telecalling CRMs, "pending calls", "calls pending", "left to call", "remaining calls",
    # "calls left", "uncalled", "not called yet" ALWAYS refer to uncalled/pending Leads (NOT completed Call logs).
    is_pending_calls_phrase = bool(
        not is_explicit_followup
        and not direction
        and not external_only
        and re.search(
            r"\b(pending\s+calls?|calls?\s+pending|calls?\s+left|left\s+to\s+call|"
            r"remaining\s+calls?|calls?\s+remaining|pending\s+to\s+call|"
            r"uncalled|uncontacted|not\s+called(?:\s+yet)?|yet\s+to\s+(?:be\s+)?called|to\s+be\s+called)\b",
            tl,
        )
    )
    from_pending_calls = False

    # Strip lead-status phrases that happen to contain the word "call"/"called" before testing for Call logs
    tl_for_call_check = re.sub(
        r"\b(call\s*backs?|callbacks?|call\s+waiting|forwarded\s+calls?|called\s+leads?|"
        r"uncalled|not\s+called(?:\s+yet)?|left\s+to\s+call|pending\s+calls?|calls?\s+pending|"
        r"calls?\s+left|remaining\s+calls?|calls?\s+remaining|to\s+be\s+called|yet\s+to\s+(?:be\s+)?called)\b",
        " ",
        tl,
    )
    has_lead_noun = bool(re.search(r"\b(leads?|prospects?|students?|unassigned)\b", tl))
    has_call_log_noun = bool(re.search(r"\b(calls?|calling|dialed|dialled|talk\s+time)\b", tl_for_call_check))
    if not has_lead_noun and re.search(r"\bcalled\b", tl_for_call_check):
        has_call_log_noun = True

    # Determine core intent with careful priority ordering
    intent = ""

    # 1. Explicit navigation without data/export request (e.g. "open recordings", "take me to lead import")
    page_match, page_allowed = _detect_page_match(tl, user)
    if wants_navigate and not export_excel:
        if is_pending_calls_phrase:
            # "open pending calls of putul" -> navigate directly to filtered Pending Lead Directory!
            intent = "leads_search"
            lead_status_code = Lead.Status.PENDING
            lead_status_label = "Pending"
            from_pending_calls = True
        elif emp_info["mode"] in ("matched", "ambiguous") and re.search(
            r"\b(profile|page|details|performance|account)\b", tl
        ) and not re.search(r"\b(attendance|recording|call|lead|pc)\b", tl):
            intent = "employee_lookup"
        elif page_match:
            intent = "navigate"

    # 2. Recordings & AI insights
    if not intent and re.search(
        r"\b(recording|recordings|transcript|transcripts|audio|objection|objections|sentiment|ai\s+summary|ai\s+call)\b",
        tl,
    ):
        intent = "recordings_search"

    # 3. Attendance & Monthly Payment Attendance
    if not intent and re.search(
        r"\b(attendance|absent|present|on\s+shift|on\s+leave|missing\s+checkout|checked\s+in|late\s+today|payable\s+days?|payment\s+attendance|payroll\s+attendance|shift\s+status|half\s+day)\b",
        tl,
    ):
        intent = "attendance_report"

    # 4. Finance (expenses, revenue, invoices, payments, salary payouts)
    if not intent and re.search(
        r"\b(finance|revenue|expense|expenses|invoice|invoices|receipts?|salary\s+paid|payroll\s+queries|payroll\s+summary)\b",
        tl,
    ):
        if re.search(r"\b(attendance|payable|days)\b", tl):
            intent = "attendance_report"
        else:
            intent = "finance_summary"

    # 5. Pending Calls / Uncalled / Left to Call -> Pending Leads (+ live Follow-ups & Calls Today summary!)
    if not intent and is_pending_calls_phrase:
        intent = "leads_search"
        lead_status_code = Lead.Status.PENDING
        lead_status_label = "Pending"
        from_pending_calls = True

    # 6. Follow-ups & Overdue / Scheduled / Pending Callbacks (checked BEFORE completed Calls!)
    if not intent and is_explicit_followup:
        intent = "followups_report"

    # 7. Calls (completed call logs: "interested leads calls today", "incoming calls", "external calls", "total calls of X")
    if not intent and (has_call_log_noun or external_only or direction):
        intent = "calls_report"

    # 8. Admissions
    if not intent and re.search(r"\b(admissions?|enrolled\s+students?|conversions?)\b", tl):
        intent = "admissions_report"

    # 9. PC / Desktop Tracking
    if not intent and re.search(r"\b(pc\s+track|desktop|workstation|tracker|computer\s+active|pc\s+hours|pc\s+online|who\s+is\s+online)\b", tl):
        intent = "pc_tracking"

    # 10. Work Reports
    if not intent and re.search(r"\b(work\s+reports?|daily\s+reports?|submitted\s+report|missing\s+report)\b", tl):
        intent = "work_reports"

    # 11. Projects
    if not intent and re.search(r"\b(projects?|assigned\s+tasks?|pending\s+review\s+projects?)\b", tl):
        intent = "projects_report"

    # 12. Performance / Leaderboard / Top performers
    if not intent and re.search(r"\b(performance|leaderboard|top\s+performers?|ranking|points|best\s+caller|caller\s+stats)\b", tl):
        intent = "performance_summary"

    # 13. Leads search (hot leads, interested leads, pending leads, call back leads, unassigned leads, phone lookup)
    if not intent and (has_lead_noun or temperature or lead_status_code):
        # If user is currently on /follow-ups/ and only said "pending" without "lead", prefer followups_report!
        if (
            not has_lead_noun
            and not temperature
            and lead_status_code == Lead.Status.PENDING
            and (current_path or "").startswith("/follow-ups")
        ):
            intent = "followups_report"
        else:
            intent = "leads_search"

    # 14. Salary / Payroll keyword without finance specifics -> payroll attendance
    if not intent and re.search(r"\b(salary|payroll|payment)\b", tl):
        intent = "attendance_report"

    # 15. Page-context (current_path) smart tie-breaker for short entity-less queries (e.g. "how many for Putul?" on /leads/ or /recordings/)
    if not intent and current_path and (emp_info["mode"] in ("matched", "ambiguous") or date_info.get("explicit") or export_excel):
        cp = current_path.lower()
        if cp.startswith("/follow-ups") and re.search(r"\b(how\s+many|count|total|show|excel|overdue|pending|due)\b", tl):
            intent = "followups_report"
        elif cp.startswith("/recordings") and re.search(r"\b(how\s+many|count|total|show|excel|today|yesterday)\b", tl):
            intent = "recordings_search"
        elif cp.startswith("/attendance") and re.search(r"\b(how\s+many|count|total|show|excel|month)\b", tl):
            intent = "attendance_report"

    # 16. Direct Employee lookup (user typed an employee's name or "tell me about Priya")
    if not intent and emp_info["mode"] in ("matched", "ambiguous"):
        intent = "employee_lookup"

    # 17. Vague Excel / Report request -> Clarify!
    if not intent and (export_excel or re.search(r"\b(report|reports|summary|analytics)\b", tl)):
        intent = "clarify_report"

    # 18. Direct CRM page mention (even without "open", e.g., "holiday calendar" or "lead routing")
    if not intent and page_match:
        intent = "navigate"

    # 19. Optional LLM tie-breaker when deterministic NLU fell through
    if not intent and llm_hint and llm_hint.get("intent"):
        hint_intent = str(llm_hint["intent"])
        allowed_intents = {
            "calls_report", "leads_search", "recordings_search", "employee_lookup",
            "performance_summary", "attendance_report", "followups_report",
            "admissions_report", "pc_tracking", "work_reports", "projects_report",
            "finance_summary", "navigate", "global_search", "clarify_report",
        }
        if hint_intent in allowed_intents:
            intent = hint_intent
        if llm_hint.get("export_excel"):
            export_excel = True
        if llm_hint.get("wants_navigate"):
            wants_navigate = True
        if not lead_status_code and llm_hint.get("lead_status") in Lead.Status.values:
            lead_status_code = llm_hint["lead_status"]
            lead_status_label = Lead.Status(lead_status_code).label

    if not intent:
        intent = "global_search"

    # Detect whether both "lead" and "interested" appeared in a calls query ("interested leads calls")
    interested_leads_calls = (
        intent == "calls_report"
        and outcome_code == Call.Outcome.INTERESTED
        and bool(re.search(r"\bleads?\b", tl))
    )

    return {
        "intent": intent,
        "text_norm": text_norm,
        "text_lower": tl,
        "date": date_info,
        "emp": emp_info,
        "outcome_code": outcome_code,
        "outcome_label": outcome_label,
        "interested_leads_calls": interested_leads_calls,
        "lead_status_code": lead_status_code,
        "lead_status_label": lead_status_label,
        "from_pending_calls": from_pending_calls,
        "wants_total_all_time": wants_total_all_time,
        "wants_breakdown": wants_breakdown,
        "direction": direction,
        "temperature": temperature,
        "external_only": external_only,
        "has_recording": has_recording,
        "phone": phone,
        "export_excel": export_excel,
        "wants_navigate": wants_navigate,
        "page_match": page_match,
        "page_allowed": page_allowed,
    }


def _extract_free_search_terms(text_norm: str, matched_emp: User | None = None) -> str:
    tl = text_norm.lower()
    if matched_emp:
        for part in [
            (matched_emp.get_full_name() or "").lower(),
            (matched_emp.first_name or "").lower(),
            (matched_emp.last_name or "").lower(),
            (matched_emp.username or "").lower(),
        ]:
            if part and len(part) >= 2:
                tl = re.sub(r"\b" + re.escape(part) + r"\b", " ", tl)
    # Remove ISO dates
    tl = re.sub(r"\b20\d{2}-\d{2}-\d{2}\b", " ", tl)
    words = [w for w in re.findall(r"[a-z0-9@.+_-]+", tl) if w not in STOPWORDS and w not in MONTH_NAME_MAP and len(w) >= 2]
    return " ".join(words[:5]).strip()


# ---------------------------------------------------------------------------
# Multi-Turn Clarification & Follow-up Context Resolution
# ---------------------------------------------------------------------------

def _apply_pending_or_followup(
    text_norm: str,
    user: User,
    today: date,
    context: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """
    Handles:
      1. Direct answers to a pending clarification question (e.g. choosing an employee from ambiguous matches,
         or picking a report type after "give me an excel file").
      2. Short conversational follow-ups on the previous result ("download excel", "yesterday",
         "only incoming", "open page", or naming an employee).
    Returns a parsed dict ready for dispatch, or None to fall through to fresh classification.
    """
    if not isinstance(context, dict):
        return None

    tl = text_norm.lower().strip()
    pending = context.get("pending")
    last_query = context.get("last_query")

    # 1. Pending clarification: choosing an employee
    if isinstance(pending, dict) and pending.get("awaiting") == "employee":
        saved = pending.get("parsed") or {}
        candidate_ids = pending.get("candidate_ids") or []
        if re.search(r"\b(all|everyone|any|sabhi|both)\b", tl):
            saved["emp"] = {"mode": "all", "user": None, "candidates": [], "raw_mention": "all"}
            return saved

        # Match against candidate IDs or names
        candidates = list(User.objects.filter(pk__in=candidate_ids, is_active=True)) if candidate_ids else _candidate_employees(user)
        # Direct ID match e.g. "#12"
        m_id = re.search(r"#(\d+)", tl)
        chosen = None
        if m_id:
            cid = int(m_id.group(1))
            chosen = next((u for u in candidates if u.pk == cid), None)
        if not chosen:
            hits = []
            for u in candidates:
                full = _user_display_name(u).lower()
                if tl == full or tl == u.username.lower() or tl in full or full in tl:
                    hits.append(u)
            if len(hits) == 1:
                chosen = hits[0]
        if chosen:
            saved["emp"] = {
                "mode": "matched",
                "user": chosen,
                "candidates": [chosen],
                "raw_mention": _user_display_name(chosen),
            }
            return saved

    # 2. Pending clarification: choosing a report type after vague "give me an excel"
    if isinstance(pending, dict) and pending.get("awaiting") == "report_type":
        parsed = _classify_intent(text_norm, user, today)
        if parsed["intent"] not in ("help", "clarify_report", "global_search"):
            if pending.get("export_excel"):
                parsed["export_excel"] = True
            if not parsed["date"]["explicit"] and isinstance(pending.get("date"), dict) and pending["date"].get("explicit"):
                parsed["date"] = pending["date"]
            if parsed["emp"]["mode"] == "none" and pending.get("employee_id"):
                emp = User.objects.filter(pk=pending["employee_id"], is_active=True).first()
                if emp and (is_management_user(user) or emp.pk == user.pk):
                    parsed["emp"] = {"mode": "matched", "user": emp, "candidates": [emp], "raw_mention": _user_display_name(emp)}
            return parsed

    # 3. Short follow-up refinement against last_query (<= 6 words)
    word_count = len(tl.split())
    refinable_intents = {
        "calls_report", "leads_search", "recordings_search", "attendance_report",
        "followups_report", "admissions_report", "pc_tracking", "work_reports",
        "projects_report", "performance_summary",
    }
    if isinstance(last_query, dict) and last_query.get("intent") in refinable_intents and word_count <= 6:
        prev_intent = last_query["intent"]
        has_entity_switch = bool(re.search(
            r"\b(call|calls|lead|leads|recording|recordings|attendance|followup|followups|admission|admissions|pc|desktop|report|reports|project|projects|finance)\b",
            tl,
        ))
        is_short_excel = bool(re.fullmatch(
            r"(?:give\s+me\s+|download\s+|export\s+|send\s+|get\s+)?(?:the\s+|this\s+|an?\s+)?(?:excel|xlsx|sheet|file)(?:\s+(?:file|please|plz|now|too))?",
            tl,
        ))
        short_date = _parse_date_range(tl, today)
        is_short_date_only = short_date["explicit"] and not has_entity_switch
        is_short_dir_only = bool(re.fullmatch(r"(?:only\s+)?(incoming|inbound|outgoing|outbound)(?:\s+only)?", tl))
        is_short_open = bool(re.fullmatch(r"(?:open|go\s+to|take\s+me\s+there|open\s+(?:this|that)\s+page|open\s+it)", tl))

        # Short status / temperature refinement ("only pending", "only interested", "only hot", "only unassigned", "only overdue")
        short_temp = _extract_temperature(tl) if not has_entity_switch else ""
        short_status_code, short_status_label = _extract_lead_status(tl) if not has_entity_switch else ("", "")
        short_outcome_code, short_outcome_label = _extract_outcome(tl) if not has_entity_switch else ("", "")
        short_unassigned = bool(re.fullmatch(r"(?:only\s+)?unassigned(?:\s+only)?", tl))
        is_short_status_only = bool(
            not has_entity_switch
            and word_count <= 4
            and (short_temp or short_status_code or short_outcome_code or short_unassigned)
            and prev_intent in ("leads_search", "calls_report", "followups_report")
        )

        # Short employee switch ("what about Amit", "and Priya Sharma", "for Putul Mondal", "all employees")
        short_emp = None
        if not has_entity_switch and not is_short_excel and not is_short_date_only and not is_short_dir_only and not is_short_open and not is_short_status_only:
            if re.match(r"^(?:what\s+about|how\s+about|and|for|by|of|now|switch\s+to|only|check|show)\b", tl) or re.fullmatch(r"(?:all|any|everyone)(?:\s+employees?|\s+callers?)?", tl):
                cand_emp = _resolve_employee(text_norm, user)
                if cand_emp["mode"] in ("matched", "ambiguous", "all"):
                    short_emp = cand_emp

        if is_short_excel or is_short_date_only or is_short_dir_only or is_short_open or is_short_status_only or short_emp:
            rebuilt = dict(last_query)
            # Rehydrate employee User object if saved
            emp_id = rebuilt.pop("employee_id", None)
            if short_emp is not None:
                rebuilt["emp"] = short_emp
                if short_emp["mode"] in ("matched", "all"):
                    rebuilt["unassigned"] = False
            elif emp_id and (is_management_user(user) or emp_id == user.pk):
                emp_obj = User.objects.filter(pk=emp_id, is_active=True).first()
                rebuilt["emp"] = {"mode": "matched", "user": emp_obj, "candidates": [emp_obj] if emp_obj else [], "raw_mention": _user_display_name(emp_obj) if emp_obj else ""}
            else:
                rebuilt["emp"] = {"mode": "all" if is_management_user(user) else "self", "user": None if is_management_user(user) else user, "candidates": [], "raw_mention": ""}

            if is_short_excel:
                rebuilt["export_excel"] = True
            if is_short_date_only:
                rebuilt["date"] = short_date
                if short_date.get("preset") == "all":
                    rebuilt["wants_total_all_time"] = True
            if is_short_dir_only:
                rebuilt["direction"] = _extract_direction(tl)
            if is_short_open:
                rebuilt["wants_navigate"] = True
            if is_short_status_only:
                if prev_intent == "leads_search":
                    if short_temp:
                        rebuilt["temperature"] = short_temp
                    if short_status_code:
                        rebuilt["lead_status_code"] = short_status_code
                        rebuilt["lead_status_label"] = short_status_label
                    if short_unassigned:
                        rebuilt["unassigned"] = True
                elif prev_intent == "calls_report" and short_outcome_code:
                    rebuilt["outcome_code"] = short_outcome_code
                    rebuilt["outcome_label"] = short_outcome_label
            rebuilt["text_norm"] = text_norm
            rebuilt["text_lower"] = tl
            return rebuilt

    return None


def _serialize_last_query(parsed: dict[str, Any]) -> dict[str, Any]:
    emp_user = parsed.get("emp", {}).get("user")
    return {
        "intent": parsed.get("intent", ""),
        "date": parsed.get("date") or {},
        "employee_id": emp_user.pk if emp_user else None,
        "outcome_code": parsed.get("outcome_code", ""),
        "outcome_label": parsed.get("outcome_label", ""),
        "interested_leads_calls": bool(parsed.get("interested_leads_calls")),
        "lead_status_code": parsed.get("lead_status_code", ""),
        "lead_status_label": parsed.get("lead_status_label", ""),
        "from_pending_calls": bool(parsed.get("from_pending_calls")),
        "wants_total_all_time": bool(parsed.get("wants_total_all_time")),
        "wants_breakdown": bool(parsed.get("wants_breakdown")),
        "unassigned": bool(parsed.get("unassigned")),
        "search": parsed.get("search", ""),
        "direction": parsed.get("direction", ""),
        "temperature": parsed.get("temperature", ""),
        "external_only": bool(parsed.get("external_only")),
        "has_recording": bool(parsed.get("has_recording")),
        "phone": parsed.get("phone", ""),
        "export_excel": bool(parsed.get("export_excel")),
        "wants_navigate": False,
    }


# ---------------------------------------------------------------------------
# Reusable Query Builders (Shared by Live Preview + Signed Excel Exports)
# ---------------------------------------------------------------------------

def _date_bounds_from_spec(spec: dict[str, Any], default_today: bool = False) -> tuple[date | None, date | None, str]:
    today = timezone.localdate()
    sd_str = (spec.get("start_date") or "").strip()
    ed_str = (spec.get("end_date") or "").strip()
    sd = date.fromisoformat(sd_str) if sd_str else None
    ed = date.fromisoformat(ed_str) if ed_str else None
    if not sd and not ed and default_today:
        sd = ed = today
        return sd, ed, f"Today ({today.strftime('%d %b')})"
    label = spec.get("label") or ""
    if not label:
        if sd and ed and sd == ed:
            label = f"Today ({sd.strftime('%d %b')})" if sd == today else sd.strftime("%d %b %Y")
        elif sd and ed:
            label = f"{sd.strftime('%d %b')} – {ed.strftime('%d %b %Y')}"
        else:
            label = "All time"
    return sd, ed, label


def _build_calls_queryset(user: User, spec: dict[str, Any]):
    qs = visible_calls(user).select_related("lead", "lead__import_batch", "caller", "recording", "followup")
    sd, ed, _ = _date_bounds_from_spec(spec, default_today=False)
    if sd:
        qs = qs.filter(started_at__date__gte=sd)
    if ed:
        qs = qs.filter(started_at__date__lte=ed)

    emp_id = spec.get("employee_id")
    if emp_id and is_management_user(user):
        qs = qs.filter(caller_id=int(emp_id))

    outcome_code = (spec.get("outcome_code") or "").strip()
    if spec.get("interested_leads_calls"):
        qs = qs.filter(Q(outcome=Call.Outcome.INTERESTED) | Q(lead__status=Lead.Status.INTERESTED))
    elif outcome_code in Call.Outcome.values:
        qs = qs.filter(outcome=outcome_code)

    direction = (spec.get("direction") or "").strip().upper()
    if direction in Call.Direction.values:
        qs = qs.filter(direction=direction)

    if spec.get("external_only"):
        qs = qs.filter(lead__isnull=True)

    if spec.get("has_recording"):
        qs = qs.filter(recording__isnull=False)

    q_text = (spec.get("search") or "").strip()
    if q_text:
        qs = qs.filter(
            Q(lead__name__icontains=q_text)
            | Q(lead__phone__icontains=q_text)
            | Q(phone_number__icontains=q_text)
            | Q(notes__icontains=q_text)
        )

    return qs.order_by("-started_at", "-pk")


def _build_leads_queryset(user: User, spec: dict[str, Any]):
    qs = visible_leads(user)
    sd, ed, _ = _date_bounds_from_spec(spec, default_today=False)
    if sd:
        qs = qs.filter(created_at__date__gte=sd)
    if ed:
        qs = qs.filter(created_at__date__lte=ed)

    emp_id = spec.get("employee_id")
    if spec.get("unassigned") and is_management_user(user):
        qs = qs.filter(assigned_caller__isnull=True)
    elif emp_id and is_management_user(user):
        qs = qs.filter(assigned_caller_id=int(emp_id))

    status_code = (spec.get("lead_status_code") or "").strip()
    if status_code in Lead.Status.values:
        qs = qs.filter(status=status_code)

    temp = (spec.get("temperature") or "").strip().upper()
    if temp == Lead.Temperature.HOT:
        qs = qs.filter(Q(ai_temperature=Lead.Temperature.HOT) | Q(ai_score__gte=80))
    elif temp in Lead.Temperature.values:
        qs = qs.filter(ai_temperature=temp)

    q_text = (spec.get("search") or "").strip()
    if q_text:
        qf = (
            Q(name__icontains=q_text)
            | Q(phone__icontains=q_text)
            | Q(email__icontains=q_text)
            | Q(preferred_course__icontains=q_text)
            | Q(preferred_course_custom__icontains=q_text)
            | Q(location__icontains=q_text)
        )
        digits = re.sub(r"\D", "", q_text)
        if len(digits) >= 6:
            qf |= Q(phone__icontains=digits[-10:])
        qs = qs.filter(qf)

    return qs.order_by("-ai_score", "-updated_at", "-pk")


def _build_recordings_queryset(user: User, spec: dict[str, Any]):
    qs = CallRecording.objects.select_related("call", "call__lead", "call__caller")
    if not is_management_user(user):
        if not is_caller_capable(user):
            return qs.none()
        qs = qs.filter(call__caller=user).filter(
            Q(call__lead__isnull=True) | Q(call__lead__assigned_caller=user)
        )

    sd, ed, _ = _date_bounds_from_spec(spec, default_today=False)
    if sd:
        qs = qs.filter(call__started_at__date__gte=sd)
    if ed:
        qs = qs.filter(call__started_at__date__lte=ed)

    emp_id = spec.get("employee_id")
    if emp_id and is_management_user(user):
        qs = qs.filter(call__caller_id=int(emp_id))

    direction = (spec.get("direction") or "").strip().upper()
    if direction in Call.Direction.values:
        qs = qs.filter(call__direction=direction)

    ai_filter = (spec.get("ai_filter") or "").strip().lower()
    if ai_filter == "objections":
        qs = qs.filter(transcript_status=CallRecording.TranscriptStatus.COMPLETED).exclude(ai_objections=[]).exclude(ai_objections__isnull=True)
    elif ai_filter in ("positive", "negative", "hesitant"):
        qs = qs.filter(transcript_status=CallRecording.TranscriptStatus.COMPLETED, ai_sentiment=ai_filter.upper())
    elif ai_filter == "analyzed":
        qs = qs.filter(transcript_status=CallRecording.TranscriptStatus.COMPLETED)

    q_text = (spec.get("search") or "").strip()
    if q_text:
        qs = qs.filter(
            Q(call__lead__name__icontains=q_text)
            | Q(call__lead__phone__icontains=q_text)
            | Q(call__phone_number__icontains=q_text)
            | Q(ai_summary__icontains=q_text)
            | Q(transcript_text__icontains=q_text)
        )

    return qs.order_by("-call__started_at", "-created_at")


def _build_followups_queryset(user: User, spec: dict[str, Any]):
    qs = visible_followups(user)
    now = timezone.now()
    mode = (spec.get("mode") or "pending").lower()
    if mode == "overdue":
        qs = qs.filter(status=FollowUp.Status.PENDING, scheduled_at__lt=now)
    elif mode == "completed":
        qs = qs.filter(status=FollowUp.Status.COMPLETED)
    elif mode == "all":
        pass
    else:
        qs = qs.filter(status=FollowUp.Status.PENDING)

    sd, ed, _ = _date_bounds_from_spec(spec, default_today=False)
    if sd:
        qs = qs.filter(scheduled_at__date__gte=sd)
    if ed:
        qs = qs.filter(scheduled_at__date__lte=ed)

    emp_id = spec.get("employee_id")
    if emp_id and is_management_user(user):
        qs = qs.filter(caller_id=int(emp_id))

    return qs.order_by("scheduled_at", "pk")


def _build_admissions_queryset(user: User, spec: dict[str, Any]):
    qs = Admission.objects.select_related("lead", "caller")
    if not is_management_user(user):
        if is_caller_capable(user):
            qs = qs.filter(caller=user)
        else:
            return qs.none()

    sd, ed, _ = _date_bounds_from_spec(spec, default_today=False)
    if sd:
        qs = qs.filter(admission_date__gte=sd)
    if ed:
        qs = qs.filter(admission_date__lte=ed)

    emp_id = spec.get("employee_id")
    if emp_id and is_management_user(user):
        qs = qs.filter(caller_id=int(emp_id))

    return qs.order_by("-admission_date", "-created_at")


# ---------------------------------------------------------------------------
# Intent Handlers
# ---------------------------------------------------------------------------

def _employee_ambiguity_response(parsed: dict[str, Any], ai_mode: str) -> dict[str, Any]:
    emp_info = parsed["emp"]
    candidates: list[User] = emp_info.get("candidates") or []
    raw_name = emp_info.get("raw_mention") or "that name"
    serialized = _serialize_last_query(parsed)
    chips = []
    for u in candidates[:5]:
        name = _user_display_name(u)
        chips.append({
            "label": f"{name} ({u.get_role_display()})",
            "prompt": f"{name} #{u.pk}",
        })
    chips.append({"label": "All employees", "prompt": "All employees"})

    return {
        "reply": f"I found {len(candidates)} active employees matching **\"{raw_name}\"**. Which one would you like me to use?",
        "intent": "clarify_employee",
        "needs_clarification": True,
        "summary_pills": [],
        "table": None,
        "items": [],
        "downloads": [],
        "actions": [],
        "auto_navigate": None,
        "suggestions": chips,
        "pending_context": {
            "pending": {
                "awaiting": "employee",
                "candidate_ids": [u.pk for u in candidates],
                "parsed": {
                    **serialized,
                    "text_norm": parsed.get("text_norm", ""),
                    "text_lower": parsed.get("text_lower", ""),
                },
            },
            "last_query": serialized,
        },
        "ai_mode": ai_mode,
    }


def _employee_unmatched_response(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    raw_name = parsed["emp"].get("raw_mention") or "that employee"
    active_callers = list(
        User.objects.filter(is_active=True)
        .filter(Q(role=User.Role.CALLER) | Q(can_act_as_caller=True))
        .distinct()
        .order_by("first_name", "username")[:5]
    )
    serialized = _serialize_last_query(parsed)
    chips = [
        {"label": _user_display_name(u), "prompt": f"{_user_display_name(u)} #{u.pk}"}
        for u in active_callers
    ]
    chips.append({"label": "Show all employees instead", "prompt": "All employees"})
    return {
        "reply": f"I couldn't find an active employee named **\"{raw_name}\"**. Please pick an employee below or choose **All employees**.",
        "intent": "clarify_employee",
        "needs_clarification": True,
        "summary_pills": [],
        "table": None,
        "items": [],
        "downloads": [],
        "actions": [{"label": "All Employees", "url": reverse("web:employees")}],
        "auto_navigate": None,
        "suggestions": chips,
        "pending_context": {
            "pending": {
                "awaiting": "employee",
                "candidate_ids": [u.pk for u in active_callers],
                "parsed": {
                    **serialized,
                    "text_norm": parsed.get("text_norm", ""),
                    "text_lower": parsed.get("text_lower", ""),
                },
            },
            "last_query": serialized,
        },
        "ai_mode": ai_mode,
    }


def _restricted_employee_response(user: User, raw_name: str, ai_mode: str) -> dict[str, Any]:
    return {
        "reply": (
            f"For privacy and role-access rules, your account ({user.get_role_display()}) can only view "
            f"your own records — I cannot pull data for **\"{raw_name}\"**."
        ),
        "intent": "restricted",
        "needs_clarification": False,
        "summary_pills": [{"label": "Scope", "value": "My Account Only", "tone": "amber"}],
        "table": None,
        "items": [],
        "downloads": [],
        "actions": [{"label": "My Workspace", "url": reverse("web:employee-home")}],
        "auto_navigate": None,
        "suggestions": get_starter_suggestions(user)[:4],
        "pending_context": {},
        "ai_mode": ai_mode,
    }


def _handle_help(user: User, ai_mode: str) -> dict[str, Any]:
    name = _user_display_name(user)
    return {
        "reply": (
            f"Hi **{name}**! I'm **Vaani AI** — your instant CRM search & report assistant. "
            "Ask by typing or using the **Voice Mic** (English or Hindi/Hinglish) to:\n"
            "• Pull instant **Excel (.xlsx)** files (e.g. *\"Excel of interested leads calls today by Priya\"*)\n"
            "• Check **Attendance**, **Absentees**, or download the **3-sheet Monthly Payment Excel**\n"
            "• Search **Leads**, **Calls**, **Incoming Recordings & AI Insights**, or any **Employee**\n"
            "• Jump directly to any CRM page (e.g. *\"Open call recordings\"*)"
        ),
        "intent": "help",
        "needs_clarification": False,
        "summary_pills": [],
        "table": None,
        "items": [],
        "downloads": [],
        "actions": [],
        "auto_navigate": None,
        "suggestions": get_starter_suggestions(user),
        "pending_context": {},
        "ai_mode": ai_mode,
    }


def _handle_clarify_report(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    can_manage = is_management_user(user)
    can_call = can_access_calling_workspace(user)
    date_label = parsed["date"].get("label")
    date_suffix = f" for **{date_label}**" if date_label else ""
    emp_user = parsed["emp"].get("user")
    emp_suffix = f" for **{_user_display_name(emp_user)}**" if emp_user else ""

    chips = []
    if can_call:
        chips.extend([
            {"label": "Interested calls today (Excel)", "prompt": "Excel of interested leads calls today"},
            {"label": "All calls today (Excel)", "prompt": "Excel of all calls today"},
            {"label": "Hot AI leads (Excel)", "prompt": "Excel of hot AI leads"},
            {"label": "Overdue follow-ups (Excel)", "prompt": "Excel of overdue follow-ups"},
            {"label": "Admissions this month (Excel)", "prompt": "Excel of admissions this month"},
        ])
    chips.append({"label": "Monthly payment attendance (Excel)", "prompt": "Monthly payment attendance excel report"})
    if can_manage:
        chips.append({"label": "Work reports today (Excel)", "prompt": "Work reports today excel"})

    return {
        "reply": f"Sure! Which Excel report would you like me to prepare{emp_suffix}{date_suffix}?",
        "intent": "clarify_report",
        "needs_clarification": True,
        "summary_pills": [],
        "table": None,
        "items": [],
        "downloads": [],
        "actions": [],
        "auto_navigate": None,
        "suggestions": chips[:6],
        "pending_context": {
            "pending": {
                "awaiting": "report_type",
                "export_excel": True,
                "date": parsed["date"],
                "employee_id": emp_user.pk if emp_user else None,
            },
            "last_query": _serialize_last_query(parsed),
        },
        "ai_mode": ai_mode,
    }


def _handle_calls_report(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    if not can_access_calling_workspace(user):
        return {
            "reply": "Call activity is only available for calling workspace roles.",
            "intent": "calls_report",
            "needs_clarification": False,
            "summary_pills": [],
            "table": None,
            "items": [],
            "downloads": [],
            "actions": [{"label": "My Workspace", "url": reverse("web:employee-home")}],
            "auto_navigate": None,
            "suggestions": get_starter_suggestions(user)[:4],
            "pending_context": {},
            "ai_mode": ai_mode,
        }

    emp_info = parsed["emp"]
    if emp_info["mode"] == "ambiguous":
        return _employee_ambiguity_response(parsed, ai_mode)
    if emp_info["mode"] == "unmatched":
        return _employee_unmatched_response(parsed, user, ai_mode)
    if emp_info["mode"] == "restricted_other":
        return _restricted_employee_response(user, emp_info["raw_mention"], ai_mode)

    emp_user: User | None = emp_info.get("user") if is_management_user(user) else user
    today = timezone.localdate()
    date_spec = dict(parsed["date"])
    if not date_spec.get("explicit") and not parsed.get("phone"):
        if parsed.get("wants_total_all_time"):
            # Explicit "total calls" / "all calls" without a specific day -> query All time (and show Today alongside!)
            date_spec = {
                "start_date": "",
                "end_date": "",
                "label": "All time",
                "preset": "all",
                "month_key": f"{today.year:04d}-{today.month:02d}",
                "explicit": False,
            }
        else:
            date_spec = {
                "start_date": today.isoformat(),
                "end_date": today.isoformat(),
                "label": f"Today ({today.strftime('%d %b')})",
                "preset": "today",
                "month_key": f"{today.year:04d}-{today.month:02d}",
                "explicit": False,
            }

    spec = {
        "start_date": date_spec.get("start_date", ""),
        "end_date": date_spec.get("end_date", ""),
        "label": date_spec.get("label", ""),
        "employee_id": emp_user.pk if emp_user else None,
        "outcome_code": parsed.get("outcome_code", ""),
        "interested_leads_calls": bool(parsed.get("interested_leads_calls")),
        "direction": parsed.get("direction", ""),
        "external_only": bool(parsed.get("external_only")),
        "has_recording": bool(parsed.get("has_recording")),
        "search": parsed.get("phone", ""),
    }

    qs = _build_calls_queryset(user, spec)
    stats = qs.aggregate(
        total=Count("id"),
        talk_sec=Sum("duration_seconds"),
        inbound=Count("id", filter=Q(direction=Call.Direction.INBOUND)),
        outbound=Count("id", filter=Q(direction=Call.Direction.OUTBOUND)),
        recordings=Count("id", filter=Q(recording__isnull=False)),
    )
    total = stats["total"] or 0
    talk_sec = stats["talk_sec"] or 0
    inbound_cnt = stats["inbound"] or 0
    outbound_cnt = stats["outbound"] or 0
    rec_cnt = stats["recordings"] or 0

    # Context helper counts: Today count when viewing All time, or All-time count when Today returned 0
    today_sub_cnt = None
    all_time_hint_cnt = None
    if date_spec.get("preset") == "all":
        today_sub_cnt = qs.filter(started_at__date=today).count()
    elif date_spec.get("preset") == "today" and total == 0:
        all_time_spec = {**spec, "start_date": "", "end_date": "", "label": "All time"}
        all_time_hint_cnt = _build_calls_queryset(user, all_time_spec).count()

    # Per-employee breakdown when management didn't filter to a single caller
    caller_breakdown = []
    if is_management_user(user) and not emp_user and total > 0:
        rows_by_caller = (
            qs.values("caller_id", "caller__first_name", "caller__last_name", "caller__username")
            .annotate(
                cnt=Count("id"),
                talk_sec=Sum("duration_seconds"),
                interested=Count("id", filter=Q(outcome=Call.Outcome.INTERESTED)),
                recs=Count("id", filter=Q(recording__isnull=False)),
            )
            .order_by("-cnt")[:6]
        )
        for row in rows_by_caller:
            if row["caller_id"]:
                cname = (f"{row['caller__first_name'] or ''} {row['caller__last_name'] or ''}").strip() or row["caller__username"]
                caller_breakdown.append({
                    "id": row["caller_id"],
                    "name": cname,
                    "cnt": row["cnt"],
                    "talk_sec": row["talk_sec"] or 0,
                    "interested": row["interested"] or 0,
                    "recs": row["recs"] or 0,
                })

    wants_breakdown_table = bool(parsed.get("wants_breakdown") and caller_breakdown)
    if wants_breakdown_table:
        table_headers = ["Caller", "Calls", "Interested", "Talk Time", "Rec"]
        table_rows = []
        for cb in caller_breakdown:
            cb_params = {
                "caller": cb["id"],
                **({"start_date": spec["start_date"]} if spec["start_date"] else {}),
                **({"end_date": spec["end_date"]} if spec["end_date"] else {}),
                **({"outcome": spec["outcome_code"]} if spec["outcome_code"] else {}),
                **({"direction": spec["direction"]} if spec["direction"] else {}),
            }
            table_rows.append({
                "cells": [
                    {"text": cb["name"], "url": f"{reverse('web:calls')}?{urlencode(cb_params)}"},
                    {"text": str(cb["cnt"]), "badge": "violet"},
                    {"text": str(cb["interested"]), "badge": "mint" if cb["interested"] else "slate"},
                    {"text": _format_duration_short(cb["talk_sec"])},
                    {"text": str(cb["recs"])},
                ]
            })
        table_caption = f"Caller-wise breakdown ({len(table_rows)} callers · {total} total calls)"
    else:
        table_headers = ["Lead / Number", "Caller", "Dir", "Outcome", "Duration", "Rec"]
        preview_calls = list(qs[:6])
        table_rows = []
        for c in preview_calls:
            lead_name = c.lead.name if c.lead else "External Call"
            lead_url = reverse("web:lead-detail", args=[c.lead_id]) if c.lead_id else ""
            caller_name = _user_display_name(c.caller)
            rec_tag = "Rec" if getattr(c, "recording", None) else "-"
            table_rows.append({
                "cells": [
                    {"text": lead_name, "url": lead_url, "sub": c.lead.phone if c.lead else c.phone_number},
                    {"text": caller_name},
                    {"text": c.get_direction_display(), "badge": "blue" if c.direction == Call.Direction.INBOUND else "slate"},
                    {"text": c.get_outcome_display() or "No outcome", "badge": "mint" if c.outcome == Call.Outcome.INTERESTED else "violet"},
                    {"text": _format_duration_short(c.duration_seconds), "sub": timezone.localtime(c.started_at).strftime("%d %b, %I:%M %p") if date_spec.get("preset") != "today" else timezone.localtime(c.started_at).strftime("%I:%M %p")},
                    {"text": rec_tag},
                ]
            })
        table_caption = f"Top {len(table_rows)} of {total} matching calls"

    # Descriptor text
    parts = []
    if spec["direction"] == Call.Direction.INBOUND:
        parts.append("incoming")
    elif spec["direction"] == Call.Direction.OUTBOUND:
        parts.append("outgoing")
    if spec["external_only"]:
        parts.append("external")
    if spec["interested_leads_calls"]:
        parts.append("interested lead")
    elif parsed.get("outcome_label"):
        parts.append(parsed["outcome_label"].lower())
    desc_prefix = " ".join(parts)
    call_noun = f"{desc_prefix} calls".strip() if desc_prefix else "calls"
    who_txt = f" by **{_user_display_name(emp_user)}**" if emp_user else (" across **all employees**" if is_management_user(user) else "")
    when_txt = f" ({date_spec['label']})" if date_spec.get("label") else ""

    if total > 0:
        today_extra = f" · **{today_sub_cnt} today**" if today_sub_cnt is not None else ""
        reply = (
            f"Found **{total} {call_noun}**{who_txt}{when_txt}{today_extra} — "
            f"total talk time **{_format_duration_short(talk_sec)}** "
            f"({outbound_cnt} Out · {inbound_cnt} In · {rec_cnt} recordings)."
        )
        if wants_breakdown_table and caller_breakdown:
            reply += f"\nHighest: **{caller_breakdown[0]['name']}** ({caller_breakdown[0]['cnt']} calls)."
        if parsed.get("export_excel"):
            reply += "\nYour **Excel (.xlsx)** file is ready below — click to download immediately."
    else:
        if all_time_hint_cnt:
            reply = (
                f"No **{call_noun}** found{who_txt}{when_txt} "
                f"(**{all_time_hint_cnt}** found across all time). Tap **All time** below to view them."
            )
        else:
            reply = f"No **{call_noun}** found{who_txt}{when_txt}. You can widen the date range or switch employee below."

    # Build filename & signed export URL
    slug_parts = [
        "interested_lead_calls" if spec["interested_leads_calls"] else (
            f"{_slug_part(parsed.get('outcome_label') or 'all')}_calls"
        ),
        _slug_part(_user_display_name(emp_user)) if emp_user else "all_employees",
        spec["start_date"] or ("all_time" if date_spec.get("preset") == "all" else today.isoformat()),
    ]
    filename = "_".join(slug_parts) + ".xlsx"
    downloads = []
    if total > 0 or parsed.get("export_excel"):
        downloads.append({
            "label": f"Download Excel ({total} rows)",
            "filename": filename,
            "url": build_export_url(user, "calls", {**spec, "filename": filename}),
        })

    # Deep link to /calls/ with exact filters
    page_params: dict[str, Any] = {}
    if spec["outcome_code"]:
        page_params["outcome"] = spec["outcome_code"]
    if spec["direction"]:
        page_params["direction"] = spec["direction"]
    if spec["start_date"]:
        page_params["start_date"] = spec["start_date"]
    if spec["end_date"]:
        page_params["end_date"] = spec["end_date"]
    if emp_user and is_management_user(user):
        page_params["caller"] = emp_user.pk
    if spec["has_recording"]:
        page_params["has_recording"] = "yes"
    if spec["search"]:
        page_params["q"] = spec["search"]

    calls_url = reverse("web:external-calls") if spec["external_only"] and is_management_user(user) else (
        f"{reverse('web:calls')}?{urlencode(page_params)}" if page_params else reverse("web:calls")
    )
    actions = [{"label": "Open Filtered Calls Page", "url": calls_url}]
    if emp_user and can_view_employee(user, emp_user):
        actions.append({"label": f"{_user_display_name(emp_user)}'s Profile", "url": reverse("web:caller-detail", args=[emp_user.pk])})

    pills = [
        {"label": "Matching Calls", "value": str(total), "tone": "mint" if total else "slate"},
        {"label": "Talk Time", "value": _format_duration_short(talk_sec), "tone": "violet"},
        {"label": "Out / In", "value": f"{outbound_cnt} / {inbound_cnt}", "tone": "blue"},
        {"label": "Today" if today_sub_cnt is not None else "Recordings", "value": str(today_sub_cnt if today_sub_cnt is not None else rec_cnt), "tone": "amber"},
    ]

    # Follow-up chips (including 1-tap per-employee filter when showing all employees!)
    suggestions = []
    for cb in caller_breakdown[:3]:
        date_tok = date_spec.get("preset") or "today"
        if date_tok == "all":
            date_tok = "all time"
        suggestions.append({
            "label": f"Only {cb['name']} ({cb['cnt']}) · Excel",
            "prompt": f"Excel of {call_noun} {date_tok} by {cb['name']}",
        })
    if not parsed.get("export_excel") and total > 0:
        suggestions.append({"label": "Download Excel", "prompt": "Download excel"})
    if date_spec.get("preset") == "today":
        if all_time_hint_cnt:
            suggestions.append({"label": f"All time ({all_time_hint_cnt})", "prompt": "All time"})
        suggestions.append({"label": "Try Yesterday", "prompt": "Yesterday"})
        suggestions.append({"label": "This Week", "prompt": "This week"})
    else:
        suggestions.append({"label": "Today only", "prompt": "Today"})
    if spec["direction"] != Call.Direction.INBOUND:
        suggestions.append({"label": "Only Incoming", "prompt": "Only incoming"})

    auto_nav = {"url": calls_url, "title": "Filtered Call Activity"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None
    parsed["date"] = date_spec

    return {
        "reply": reply,
        "intent": "calls_report",
        "needs_clarification": False,
        "summary_pills": pills,
        "table": {
            "caption": table_caption,
            "headers": table_headers,
            "rows": table_rows,
        } if table_rows else None,
        "items": [],
        "downloads": downloads,
        "actions": actions,
        "auto_navigate": auto_nav,
        "suggestions": suggestions[:5],
        "pending_context": {"last_query": _serialize_last_query(parsed)},
        "ai_mode": ai_mode,
    }


def _handle_leads_search(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    if not can_access_calling_workspace(user):
        return {
            "reply": "Lead directory access is available for calling and management roles.",
            "intent": "leads_search",
            "needs_clarification": False,
            "summary_pills": [],
            "table": None,
            "items": [],
            "downloads": [],
            "actions": [{"label": "My Workspace", "url": reverse("web:employee-home")}],
            "auto_navigate": None,
            "suggestions": get_starter_suggestions(user)[:4],
            "pending_context": {},
            "ai_mode": ai_mode,
        }

    emp_info = parsed["emp"]
    if emp_info["mode"] == "ambiguous":
        return _employee_ambiguity_response(parsed, ai_mode)
    if emp_info["mode"] == "unmatched":
        return _employee_unmatched_response(parsed, user, ai_mode)
    if emp_info["mode"] == "restricted_other":
        return _restricted_employee_response(user, emp_info["raw_mention"], ai_mode)

    emp_user = emp_info.get("user") if is_management_user(user) else user
    unassigned = bool(parsed.get("unassigned") or re.search(r"\bunassigned\b", parsed["text_lower"]))
    if parsed.get("search"):
        free_q = str(parsed["search"]).strip()
    else:
        free_q = parsed.get("phone") or _extract_free_search_terms(parsed["text_norm"], emp_user)

    spec = {
        "start_date": parsed["date"].get("start_date", ""),
        "end_date": parsed["date"].get("end_date", ""),
        "label": parsed["date"].get("label", ""),
        "employee_id": None if unassigned else (emp_user.pk if emp_user else None),
        "unassigned": unassigned,
        "lead_status_code": parsed.get("lead_status_code", ""),
        "temperature": parsed.get("temperature", ""),
        "search": free_q,
    }
    parsed["unassigned"] = unassigned
    parsed["search"] = free_q

    qs = _build_leads_queryset(user, spec)
    agg = qs.aggregate(
        total=Count("id"),
        hot=Count("id", filter=Q(ai_temperature=Lead.Temperature.HOT) | Q(ai_score__gte=80)),
        interested=Count("id", filter=Q(status=Lead.Status.INTERESTED)),
        pending=Count("id", filter=Q(status=Lead.Status.PENDING)),
    )
    total = agg["total"] or 0
    hot_cnt = agg["hot"] or 0
    interested_cnt = agg["interested"] or 0
    pending_cnt = agg["pending"] or 0

    # Cross-domain intelligence for Pending Leads / "pending calls" queries:
    # also fetch total assigned queue, pending/overdue follow-up callbacks, and today's completed calls!
    is_pending_focus = bool(spec["lead_status_code"] == Lead.Status.PENDING or parsed.get("from_pending_calls"))
    owner_total_leads_cnt = None
    fu_pending_cnt = None
    fu_overdue_cnt = None
    calls_today_cnt = None
    if is_pending_focus:
        now = timezone.now()
        today = timezone.localdate()
        if emp_user and not unassigned:
            owner_total_leads_cnt = visible_leads(user).filter(assigned_caller=emp_user).count()
        fu_qs = visible_followups(user).filter(status=FollowUp.Status.PENDING)
        if emp_user and not unassigned and is_management_user(user):
            fu_qs = fu_qs.filter(caller=emp_user)
        fu_agg = fu_qs.aggregate(
            pending=Count("id"),
            overdue=Count("id", filter=Q(scheduled_at__lt=now)),
        )
        fu_pending_cnt = fu_agg["pending"] or 0
        fu_overdue_cnt = fu_agg["overdue"] or 0

        calls_qs = visible_calls(user).filter(started_at__date=today)
        if emp_user and not unassigned and is_management_user(user):
            calls_qs = calls_qs.filter(caller=emp_user)
        calls_today_cnt = calls_qs.count()

    # Caller-wise breakdown when management queries across all employees
    caller_breakdown = []
    unassigned_in_qs = 0
    if is_management_user(user) and not emp_user and not unassigned and total > 0:
        unassigned_in_qs = qs.filter(assigned_caller__isnull=True).count()
        rows_by_owner = (
            qs.filter(assigned_caller__isnull=False)
            .values(
                "assigned_caller_id",
                "assigned_caller__first_name",
                "assigned_caller__last_name",
                "assigned_caller__username",
            )
            .annotate(
                cnt=Count("id"),
                pending=Count("id", filter=Q(status=Lead.Status.PENDING)),
                interested=Count("id", filter=Q(status=Lead.Status.INTERESTED)),
                hot=Count("id", filter=Q(ai_temperature=Lead.Temperature.HOT) | Q(ai_score__gte=80)),
            )
            .order_by("-cnt")[:6]
        )
        for row in rows_by_owner:
            cname = (
                f"{row['assigned_caller__first_name'] or ''} {row['assigned_caller__last_name'] or ''}"
            ).strip() or row["assigned_caller__username"]
            caller_breakdown.append({
                "id": row["assigned_caller_id"],
                "name": cname,
                "cnt": row["cnt"],
                "pending": row["pending"] or 0,
                "interested": row["interested"] or 0,
                "hot": row["hot"] or 0,
            })

    wants_breakdown_table = bool(parsed.get("wants_breakdown") and caller_breakdown)
    if wants_breakdown_table:
        table_headers = ["Caller", "Matching", "Pending", "Interested", "Hot AI"]
        table_rows = []
        for cb in caller_breakdown:
            cb_params = {
                "owner": cb["id"],
                **({"status": spec["lead_status_code"]} if spec["lead_status_code"] else {}),
                **({"temperature": spec["temperature"]} if spec["temperature"] else {}),
                **({"q": spec["search"]} if spec["search"] else {}),
            }
            table_rows.append({
                "cells": [
                    {"text": cb["name"], "url": f"{reverse('web:leads')}?{urlencode(cb_params)}"},
                    {"text": str(cb["cnt"]), "badge": "violet"},
                    {"text": str(cb["pending"]), "badge": "amber" if cb["pending"] else "slate"},
                    {"text": str(cb["interested"]), "badge": "mint" if cb["interested"] else "slate"},
                    {"text": str(cb["hot"]), "badge": "rose" if cb["hot"] else "slate"},
                ]
            })
        if unassigned_in_qs:
            un_params = {
                "owner": "unassigned",
                **({"status": spec["lead_status_code"]} if spec["lead_status_code"] else {}),
                **({"temperature": spec["temperature"]} if spec["temperature"] else {}),
            }
            table_rows.append({
                "cells": [
                    {"text": "Unassigned", "url": f"{reverse('web:leads')}?{urlencode(un_params)}"},
                    {"text": str(unassigned_in_qs), "badge": "slate"},
                    {"text": "-", "badge": "slate"},
                    {"text": "-", "badge": "slate"},
                    {"text": "-", "badge": "slate"},
                ]
            })
        table_caption = f"Caller-wise breakdown ({len(caller_breakdown)} callers · {total} total leads)"
    else:
        table_headers = ["Lead", "Status", "AI Score", "Assigned To", "Course / Source"]
        preview = list(qs[:6])
        table_rows = []
        for lead in preview:
            temp_tone = "rose" if lead.ai_temperature == Lead.Temperature.HOT or (lead.ai_score or 0) >= 80 else (
                "amber" if lead.ai_temperature == Lead.Temperature.WARM else "slate"
            )
            table_rows.append({
                "cells": [
                    {"text": lead.name, "url": reverse("web:lead-detail", args=[lead.pk]), "sub": lead.phone},
                    {"text": lead.get_status_display(), "badge": "mint" if lead.status == Lead.Status.INTERESTED else ("amber" if lead.status == Lead.Status.PENDING else "violet")},
                    {"text": f"{int(lead.ai_score or 0)} ({lead.get_ai_temperature_display()})", "badge": temp_tone},
                    {"text": _user_display_name(lead.assigned_caller)},
                    {"text": lead.preferred_course_label or lead.source or "-"},
                ]
            })
        table_caption = f"Top {len(table_rows)} of {total} matching leads"

    desc_bits = []
    if spec["temperature"]:
        desc_bits.append(f"{spec['temperature'].title()} AI")
    if parsed.get("lead_status_label"):
        desc_bits.append(parsed["lead_status_label"].lower())
    if unassigned:
        desc_bits.append("unassigned")
    lead_desc = (" ".join(desc_bits) + " leads").strip()
    search_txt = f" matching **\"{spec['search']}\"**" if spec["search"] else ""
    who_txt = f" assigned to **{_user_display_name(emp_user)}**" if (emp_user and not unassigned) else ""
    when_txt = f" ({parsed['date']['label']})" if parsed["date"].get("label") else ""

    if is_pending_focus:
        uncalled_note = " (uncalled / to be called)" if parsed.get("from_pending_calls") else ""
        out_of_txt = f" out of **{owner_total_leads_cnt:,}** assigned leads" if owner_total_leads_cnt is not None else ""
        if total > 0:
            reply = f"Found **{total:,} {lead_desc}**{uncalled_note}{search_txt}{who_txt}{when_txt}{out_of_txt}."
        else:
            reply = f"No **{lead_desc}**{uncalled_note}{search_txt} found{who_txt}{when_txt}."
        if wants_breakdown_table and caller_breakdown:
            reply += f"\nHighest: **{caller_breakdown[0]['name']}** (**{caller_breakdown[0]['cnt']:,}** pending)."
        if fu_pending_cnt is not None and calls_today_cnt is not None:
            overdue_txt = f" ({fu_overdue_cnt} overdue)" if fu_overdue_cnt else ""
            reply += f"\nAlso **{fu_pending_cnt} pending follow-up callback(s)**{overdue_txt} and **{calls_today_cnt} calls completed today**."
    else:
        reply = (
            f"Found **{total:,} {lead_desc}**{search_txt}{who_txt}{when_txt} "
            f"({hot_cnt} Hot AI · {interested_cnt} Interested · {pending_cnt} Pending)."
            if total else f"No **{lead_desc}**{search_txt} matched{who_txt}{when_txt}."
        )
        if wants_breakdown_table and caller_breakdown:
            reply += f"\nHighest: **{caller_breakdown[0]['name']}** ({caller_breakdown[0]['cnt']:,} leads)."

    if total and parsed.get("export_excel"):
        reply += "\nYour **Leads Excel (.xlsx)** file is ready below."

    owner_slug = _slug_part(_user_display_name(emp_user)) if (emp_user and not unassigned) else ("unassigned" if unassigned else "all")
    filename = f"leads_{_slug_part(lead_desc)}_{owner_slug}_{timezone.localdate().isoformat()}.xlsx"
    downloads = []
    if total > 0 or parsed.get("export_excel"):
        downloads.append({
            "label": f"Download Leads Excel ({total:,} rows)",
            "filename": filename,
            "url": build_export_url(user, "leads", {**spec, "filename": filename}),
        })

    url_params: dict[str, Any] = {}
    if spec["lead_status_code"]:
        url_params["status"] = spec["lead_status_code"]
    if spec["temperature"]:
        url_params["temperature"] = spec["temperature"]
    if unassigned and is_management_user(user):
        url_params["owner"] = "unassigned"
    elif emp_user and is_management_user(user):
        url_params["owner"] = emp_user.pk
    if spec["start_date"]:
        url_params["start_date"] = spec["start_date"]
    if spec["end_date"]:
        url_params["end_date"] = spec["end_date"]
    if spec["search"]:
        url_params["q"] = spec["search"]

    leads_url = f"{reverse('web:leads')}?{urlencode(url_params)}" if url_params else reverse("web:leads")
    auto_nav = {"url": leads_url, "title": "Lead Directory"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None

    actions = [{
        "label": f"Open Pending Leads ({total:,})" if is_pending_focus else "Open Lead Directory",
        "url": leads_url,
    }]
    if is_pending_focus:
        fu_params: dict[str, Any] = {"status": "PENDING"}
        if emp_user and not unassigned and is_management_user(user):
            fu_params["caller"] = emp_user.pk
        actions.append({"label": f"Pending Follow-ups ({fu_pending_cnt or 0})", "url": f"{reverse('web:followups')}?{urlencode(fu_params)}"})
    if emp_user and not unassigned and can_view_employee(user, emp_user):
        actions.append({"label": f"{_user_display_name(emp_user)}'s Profile", "url": reverse("web:caller-detail", args=[emp_user.pk])})

    if is_pending_focus:
        summary_pills = [
            {"label": "Pending Leads", "value": f"{total:,}", "tone": "amber"},
            *(
                [{"label": "Total Assigned", "value": f"{owner_total_leads_cnt:,}", "tone": "violet"}]
                if owner_total_leads_cnt is not None
                else [{"label": "Unassigned", "value": f"{unassigned_in_qs:,}", "tone": "slate"}]
            ),
            {"label": "Pending Callbacks", "value": str(fu_pending_cnt or 0), "tone": "rose" if fu_overdue_cnt else "blue"},
            {"label": "Calls Today", "value": str(calls_today_cnt or 0), "tone": "mint"},
        ]
    else:
        summary_pills = [
            {"label": "Total Leads", "value": f"{total:,}", "tone": "violet"},
            {"label": "Hot AI", "value": str(hot_cnt), "tone": "rose"},
            {"label": "Interested", "value": str(interested_cnt), "tone": "mint"},
            {"label": "Pending", "value": str(pending_cnt), "tone": "amber"},
        ]

    suggestions = []
    if total > 0 and not parsed.get("export_excel"):
        suggestions.append({"label": "Download Leads Excel", "prompt": "Download excel"})
    if emp_user and not unassigned:
        ename = _user_display_name(emp_user)
        if is_pending_focus:
            suggestions.append({"label": f"{ename}'s Pending Follow-ups ({fu_pending_cnt or 0})", "prompt": f"Show pending followups for {ename}"})
            suggestions.append({"label": f"{ename}'s Calls Today ({calls_today_cnt or 0})", "prompt": f"Show calls today by {ename}"})
            suggestions.append({"label": f"{ename}'s Interested Leads", "prompt": f"Show interested leads of {ename}"})
        else:
            suggestions.append({"label": f"{ename}'s Pending Leads", "prompt": f"Show pending leads of {ename}"})
            suggestions.append({"label": f"{ename}'s Calls Today", "prompt": f"Show calls today by {ename}"})
    else:
        for cb in caller_breakdown[:2]:
            suggestions.append({
                "label": f"Only {cb['name']} ({cb['cnt']:,})",
                "prompt": f"Show {lead_desc} of {cb['name']}",
            })
        suggestions.extend([
            {"label": "Caller-wise Pending Breakdown", "prompt": "Who has most pending leads"},
            {"label": "Hot AI leads", "prompt": "Show hot AI leads"},
            {"label": "Unassigned leads", "prompt": "Show unassigned leads"},
        ])

    return {
        "reply": reply,
        "intent": "leads_search",
        "needs_clarification": False,
        "summary_pills": summary_pills,
        "table": {
            "caption": table_caption,
            "headers": table_headers,
            "rows": table_rows,
        } if table_rows else None,
        "items": [],
        "downloads": downloads,
        "actions": actions[:3],
        "auto_navigate": auto_nav,
        "suggestions": suggestions[:4],
        "pending_context": {"last_query": _serialize_last_query(parsed)},
        "ai_mode": ai_mode,
    }


def _handle_recordings_search(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    if not can_access_calling_workspace(user):
        return {
            "reply": "Call recordings are available for calling and management roles.",
            "intent": "recordings_search",
            "needs_clarification": False,
            "summary_pills": [],
            "table": None,
            "items": [],
            "downloads": [],
            "actions": [{"label": "My Workspace", "url": reverse("web:employee-home")}],
            "auto_navigate": None,
            "suggestions": get_starter_suggestions(user)[:4],
            "pending_context": {},
            "ai_mode": ai_mode,
        }

    emp_info = parsed["emp"]
    if emp_info["mode"] == "ambiguous":
        return _employee_ambiguity_response(parsed, ai_mode)
    if emp_info["mode"] == "unmatched":
        return _employee_unmatched_response(parsed, user, ai_mode)
    if emp_info["mode"] == "restricted_other":
        return _restricted_employee_response(user, emp_info["raw_mention"], ai_mode)

    emp_user = emp_info.get("user") if is_management_user(user) else user
    tl = parsed["text_lower"]
    ai_filter = ""
    if re.search(r"\bobjections?\b", tl):
        ai_filter = "objections"
    elif re.search(r"\bpositive\b", tl):
        ai_filter = "positive"
    elif re.search(r"\bnegative\b", tl):
        ai_filter = "negative"
    elif re.search(r"\bhesitant\b", tl):
        ai_filter = "hesitant"
    elif re.search(r"\b(ai|analyzed|transcribed|summary)\b", tl):
        ai_filter = "analyzed"

    spec = {
        "start_date": parsed["date"].get("start_date", ""),
        "end_date": parsed["date"].get("end_date", ""),
        "label": parsed["date"].get("label", ""),
        "employee_id": emp_user.pk if emp_user else None,
        "direction": parsed.get("direction", ""),
        "ai_filter": ai_filter,
        "search": parsed.get("phone", ""),
    }

    qs = _build_recordings_queryset(user, spec)
    total = qs.count()
    analyzed = qs.filter(transcript_status=CallRecording.TranscriptStatus.COMPLETED).count()
    inbound = qs.filter(call__direction=Call.Direction.INBOUND).count()
    outbound = qs.filter(call__direction=Call.Direction.OUTBOUND).count()

    preview = list(qs[:5])
    items = []
    for rec in preview:
        c = rec.call
        lead_name = c.lead.name if c.lead else (c.phone_number or "External Call")
        lead_url = reverse("web:lead-detail", args=[c.lead_id]) if c.lead_id else reverse("web:call-recordings")
        subtitle_bits = [
            _user_display_name(c.caller),
            c.get_direction_display(),
            rec.duration_display,
            timezone.localtime(c.started_at).strftime("%d %b, %I:%M %p"),
        ]
        if rec.ai_sentiment:
            subtitle_bits.append(f"AI: {rec.get_ai_sentiment_display()}")
        items.append({
            "title": lead_name,
            "subtitle": " · ".join(subtitle_bits),
            "meta": (rec.ai_summary[:140] + "…") if len(rec.ai_summary or "") > 140 else (rec.ai_summary or "Audio recording ready to play"),
            "badge": rec.get_transcript_status_display(),
            "badge_tone": "mint" if rec.transcript_status == CallRecording.TranscriptStatus.COMPLETED else "slate",
            "url": lead_url,
        })

    url_params: dict[str, Any] = {}
    if emp_user and is_management_user(user):
        url_params["caller"] = emp_user.pk
    if spec["direction"]:
        url_params["direction"] = spec["direction"]
    if spec["start_date"]:
        url_params["date_from"] = spec["start_date"]
    if spec["end_date"]:
        url_params["date_to"] = spec["end_date"]
    if ai_filter in ("analyzed", "objections", "positive"):
        url_params["ai_status"] = ai_filter

    rec_url = f"{reverse('web:call-recordings')}?{urlencode(url_params)}" if url_params else reverse("web:call-recordings")
    filename = f"call_recordings_{timezone.localdate().isoformat()}.xlsx"
    downloads = []
    if total > 0 or parsed.get("export_excel"):
        downloads.append({
            "label": f"Download Recordings Excel ({total} rows)",
            "filename": filename,
            "url": build_export_url(user, "recordings", {**spec, "filename": filename}),
        })

    who_txt = f" for **{_user_display_name(emp_user)}**" if emp_user else ""
    when_txt = f" ({parsed['date']['label']})" if parsed["date"].get("label") else ""
    reply = (
        f"Found **{total} call recording(s)**{who_txt}{when_txt} — "
        f"**{analyzed} AI-analyzed** ({outbound} Out · {inbound} In)."
        if total else f"No call recordings found{who_txt}{when_txt}."
    )

    auto_nav = {"url": rec_url, "title": "Call Recordings"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None
    return {
        "reply": reply,
        "intent": "recordings_search",
        "needs_clarification": False,
        "summary_pills": [
            {"label": "Recordings", "value": str(total), "tone": "violet"},
            {"label": "AI Analyzed", "value": str(analyzed), "tone": "mint"},
            {"label": "Out / In", "value": f"{outbound} / {inbound}", "tone": "blue"},
        ],
        "table": None,
        "items": items,
        "downloads": downloads,
        "actions": [{"label": "Open Recordings Vault", "url": rec_url}],
        "auto_navigate": auto_nav,
        "suggestions": [
            {"label": "Recordings with objections", "prompt": "Show recordings with objections"},
            {"label": "Incoming recordings today", "prompt": "Show incoming recordings today"},
            {"label": "Download Excel", "prompt": "Download excel"},
        ],
        "pending_context": {"last_query": _serialize_last_query(parsed)},
        "ai_mode": ai_mode,
    }


def _handle_attendance_report(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    emp_info = parsed["emp"]
    if emp_info["mode"] == "ambiguous":
        return _employee_ambiguity_response(parsed, ai_mode)
    if emp_info["mode"] == "unmatched":
        return _employee_unmatched_response(parsed, user, ai_mode)
    if emp_info["mode"] == "restricted_other":
        return _restricted_employee_response(user, emp_info["raw_mention"], ai_mode)

    tl = parsed["text_lower"]
    today = timezone.localdate()
    now = timezone.now()
    can_view_org = is_management_user(user) or getattr(user, "role", None) in FINANCE_ROLES
    emp_user = emp_info.get("user") if can_view_org else user
    emp_id = emp_user.pk if emp_user else None

    wants_payroll = bool(re.search(
        r"\b(payment|payroll|salary|payable|monthly|lop|3[\s-]*sheet)\b", tl
    )) or parsed["date"].get("preset") in ("this_month", "last_month", "named_month")

    if wants_payroll:
        month_key = parsed["date"].get("month_key") or f"{today.year:04d}-{today.month:02d}"
        m_start, m_end, m_key, m_label, _ = parse_month_bounds(month_key, today=today)
        report = build_payroll_attendance_report(
            user=user,
            start_date=m_start,
            end_date=m_end,
            employee_id=emp_id,
            now=now,
        )
        t = report.totals
        table_rows = []
        for r in report.rows[:6]:
            table_rows.append({
                "cells": [
                    {"text": r.employee_name, "url": r.history_url, "sub": r.role_display},
                    {"text": str(r.present_full_days)},
                    {"text": str(r.half_days)},
                    {"text": str(r.absent_days), "badge": "rose" if r.absent_days else "slate"},
                    {"text": f"{r.payable_days:.1f}", "badge": "mint"},
                    {"text": r.review_status, "badge": "amber" if r.needs_review else "mint"},
                ]
            })

        who_txt = f" for **{_user_display_name(emp_user)}**" if emp_user else f" across **{t['employees_count']} employee(s)**"
        reply = (
            f"**{m_label} Payment Attendance Report**{who_txt}: "
            f"**{t['total_payable_days']:.1f} total payable days**, "
            f"**{t['total_absent_days']} absent (LOP)**, **{t['total_missing_checkouts']} missing checkout**, "
            f"**{t['needs_review_count']} need review**."
        )
        if parsed.get("export_excel"):
            reply += "\nClick below to download the **3-Sheet Accountant Payment Attendance Excel (.xlsx)**."

        att_params = {"tab": "payroll", "month": m_key}
        if emp_id and can_view_org:
            att_params["employee"] = emp_id
        att_url = f"{reverse('web:attendance')}?{urlencode(att_params)}"
        filename = f"attendance_payroll_{m_key}.xlsx"
        auto_nav = {"url": att_url, "title": f"Payment Attendance ({m_label})"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None

        return {
            "reply": reply,
            "intent": "attendance_report",
            "needs_clarification": False,
            "summary_pills": [
                {"label": "Employees", "value": str(t["employees_count"]), "tone": "violet"},
                {"label": "Payable Days", "value": f"{t['total_payable_days']:.1f}", "tone": "mint"},
                {"label": "Absent / LOP", "value": str(t["total_absent_days"]), "tone": "rose"},
                {"label": "Needs Review", "value": str(t["needs_review_count"]), "tone": "amber"},
            ],
            "table": {
                "caption": f"Payment summary ({len(table_rows)} of {len(report.rows)} employees)",
                "headers": ["Employee", "Full", "Half", "Absent", "Payable", "Status"],
                "rows": table_rows,
            } if table_rows else None,
            "items": [],
            "downloads": [{
                "label": f"Download 3-Sheet Payment Excel ({m_label})",
                "filename": filename,
                "url": build_export_url(user, "attendance_payroll", {
                    "month_key": m_key,
                    "employee_id": emp_id,
                    "filename": filename,
                }),
            }],
            "actions": [{"label": "Open Attendance Payment View", "url": att_url}],
            "auto_navigate": auto_nav,
            "suggestions": [
                {"label": "Who is absent today?", "prompt": "Who is absent today?"},
                {"label": "Last month payment Excel", "prompt": "Last month payment attendance excel"},
                {"label": "Open Attendance Page", "prompt": "Open attendance"},
            ],
            "pending_context": {"last_query": _serialize_last_query(parsed)},
            "ai_mode": ai_mode,
        }

    # Daily / Date-Range Attendance Lookup
    sd, ed, label = _date_bounds_from_spec(parsed["date"], default_today=True)
    records = get_attendance_records(user=user, start_date=sd, end_date=ed, employee_id=emp_id, now=now)

    status_filter = ""
    if re.search(r"\babsent\b", tl):
        status_filter = "ABSENT"
    elif re.search(r"\b(on\s+leave|leave)\b", tl):
        status_filter = "LEAVE"
    elif re.search(r"\b(missing\s+checkout|missed\s+checkout)\b", tl):
        status_filter = "MISSING_CHECKOUT"
    elif re.search(r"\b(active\s+shift|on\s+shift|checked\s+in|working\s+now)\b", tl):
        status_filter = "ACTIVE_SHIFT"
    elif re.search(r"\b(present|full\s+shift)\b", tl):
        status_filter = "PRESENT_GROUP"
    elif re.search(r"\bshort\s+shift\b", tl):
        status_filter = "SHORT_SHIFT"

    present_codes = {"FULL_SHIFT", "ACTIVE_SHIFT", "SHORT_SHIFT", "MISSING_CHECKOUT"}
    present_cnt = sum(1 for r in records if r.status_code in present_codes)
    active_cnt = sum(1 for r in records if r.status_code == "ACTIVE_SHIFT")
    absent_cnt = sum(1 for r in records if r.status_code in ("ABSENT", "NOT_STARTED"))
    leave_cnt = sum(1 for r in records if r.status_code == "LEAVE")

    filtered_records = records
    if status_filter == "ABSENT":
        filtered_records = [r for r in records if r.status_code in ("ABSENT", "NOT_STARTED")]
    elif status_filter == "PRESENT_GROUP":
        filtered_records = [r for r in records if r.status_code in present_codes]
    elif status_filter:
        filtered_records = [r for r in records if r.status_code == status_filter]

    table_rows = []
    for r in filtered_records[:7]:
        tone = "mint" if r.status_code in ("FULL_SHIFT", "ACTIVE_SHIFT") else (
            "rose" if r.status_code in ("ABSENT", "MISSING_CHECKOUT") else (
                "blue" if r.status_code == "LEAVE" else "amber"
            )
        )
        table_rows.append({
            "cells": [
                {"text": r.employee_name, "url": reverse("web:employee-attendance-history", args=[r.employee_id]), "sub": r.date_formatted},
                {"text": r.status_label, "badge": tone},
                {"text": r.first_start_formatted},
                {"text": r.final_end_formatted},
                {"text": f"{r.net_work_hours:.1f}h"},
            ]
        })

    if status_filter == "ABSENT":
        reply = f"**{len(filtered_records)} employee(s)** are absent / not started for **{label}** (out of {len(records)} total)."
    elif status_filter == "LEAVE":
        reply = f"**{len(filtered_records)} employee(s)** are on approved leave for **{label}**."
    elif status_filter == "ACTIVE_SHIFT":
        reply = f"**{len(filtered_records)} employee(s)** are currently on an active shift for **{label}**."
    elif status_filter == "PRESENT_GROUP":
        reply = f"**{len(filtered_records)} employee(s)** are present / worked for **{label}** ({active_cnt} currently active)."
    else:
        reply = (
            f"Attendance for **{label}**: **{present_cnt} present/worked** ({active_cnt} active shift), "
            f"**{absent_cnt} absent/not started**, **{leave_cnt} on leave**."
        )

    att_url = f"{reverse('web:attendance')}?{urlencode({'tab': 'daily', 'start_date': sd.isoformat(), 'end_date': ed.isoformat()})}"
    daily_fname = f"attendance_daily_{sd.isoformat()}.xlsx"
    month_key = f"{sd.year:04d}-{sd.month:02d}"
    downloads = [
        {
            "label": f"Download Daily Attendance Excel ({len(filtered_records)} rows)",
            "filename": daily_fname,
            "url": build_export_url(user, "attendance_daily", {
                "start_date": sd.isoformat(),
                "end_date": ed.isoformat(),
                "employee_id": emp_id,
                "status_filter": status_filter,
                "filename": daily_fname,
            }),
        },
        {
            "label": f"3-Sheet Payment Excel ({sd.strftime('%b %Y')})",
            "filename": f"attendance_payroll_{month_key}.xlsx",
            "url": build_export_url(user, "attendance_payroll", {
                "month_key": month_key,
                "employee_id": emp_id,
                "filename": f"attendance_payroll_{month_key}.xlsx",
            }),
        },
    ]

    auto_nav = {"url": att_url, "title": "Daily Attendance"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None
    return {
        "reply": reply,
        "intent": "attendance_report",
        "needs_clarification": False,
        "summary_pills": [
            {"label": "Present / Worked", "value": str(present_cnt), "tone": "mint"},
            {"label": "Active Shift", "value": str(active_cnt), "tone": "blue"},
            {"label": "Absent / Off", "value": str(absent_cnt), "tone": "rose"},
            {"label": "On Leave", "value": str(leave_cnt), "tone": "violet"},
        ],
        "table": {
            "caption": f"Showing {len(table_rows)} of {len(filtered_records)} records",
            "headers": ["Employee", "Status", "Start", "End", "Net Hrs"],
            "rows": table_rows,
        } if table_rows else None,
        "items": [],
        "downloads": downloads,
        "actions": [{"label": "Open Attendance Page", "url": att_url}],
        "auto_navigate": auto_nav,
        "suggestions": [
            {"label": "Monthly payment attendance Excel", "prompt": "Monthly payment attendance excel report"},
            {"label": "Who is on leave today?", "prompt": "Who is on leave today?"},
            {"label": "Who is online on PC?", "prompt": "Who is online on PC today?"},
        ],
        "pending_context": {"last_query": _serialize_last_query(parsed)},
        "ai_mode": ai_mode,
    }


def _handle_employee_lookup(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    emp_info = parsed["emp"]
    if emp_info["mode"] == "ambiguous":
        return _employee_ambiguity_response(parsed, ai_mode)
    if emp_info["mode"] == "unmatched":
        return _employee_unmatched_response(parsed, user, ai_mode)
    if emp_info["mode"] == "restricted_other":
        return _restricted_employee_response(user, emp_info["raw_mention"], ai_mode)

    target: User = emp_info.get("user") or user
    if not can_view_employee(user, target) and not is_management_user(user):
        return _restricted_employee_response(user, _user_display_name(target), ai_mode)

    from apps.activity.models import DesktopDailySummary, DesktopDevice, EmployeeOfficeAssignment

    today = timezone.localdate()
    now = timezone.now()
    tz = timezone.get_current_timezone()
    today_start = timezone.make_aware(datetime.combine(today, time.min), tz)

    att_recs = get_attendance_records(user=user, start_date=today, end_date=today, employee_id=target.pk, now=now)
    today_att = att_recs[0] if att_recs else None

    call_stats = Call.objects.filter(caller=target, started_at__gte=today_start).aggregate(
        total=Count("id"),
        outbound=Count("id", filter=Q(direction=Call.Direction.OUTBOUND)),
        inbound=Count("id", filter=Q(direction=Call.Direction.INBOUND)),
        interested=Count("id", filter=Q(outcome=Call.Outcome.INTERESTED)),
        talk_sec=Sum("duration_seconds"),
        recordings=Count("id", filter=Q(recording__isnull=False)),
    )
    lead_stats = Lead.objects.filter(assigned_caller=target).aggregate(
        total=Count("id"),
        pending=Count("id", filter=Q(status=Lead.Status.PENDING)),
        hot=Count("id", filter=Q(ai_temperature=Lead.Temperature.HOT) | Q(ai_score__gte=80)),
    )
    pc_today = DesktopDailySummary.objects.filter(user=target, date=today).first()
    pc_online = DesktopDevice.objects.filter(
        user=target, is_active=True, is_revoked=False, last_seen_at__gte=now - timedelta(minutes=5)
    ).exists()
    oa = EmployeeOfficeAssignment.objects.filter(user=target, is_active=True).select_related("office").order_by("-is_primary").first()
    branch_name = oa.office.name if oa else "No branch assigned"

    name = _user_display_name(target)
    att_label = today_att.status_label if today_att else "Not Started"
    pc_str = format_seconds_to_hms(pc_today.total_active_seconds) if pc_today else "0h 0m"

    profile_url = reverse("web:caller-detail", args=[target.pk])
    att_hist_url = reverse("web:employee-attendance-history", args=[target.pk])
    calls_url = f"{reverse('web:calls')}?caller={target.pk}&start_date={today.isoformat()}&end_date={today.isoformat()}"

    reply = (
        f"**{name}** ({target.get_role_display()} · {branch_name})\n"
        f"• **Today's Attendance:** {att_label} ({today_att.first_start_formatted if today_att else '-'} · {today_att.net_work_hours if today_att else 0:.1f}h net)\n"
        f"• **Today's Calls:** {call_stats['total'] or 0} total ({call_stats['outbound'] or 0} Out · {call_stats['inbound'] or 0} In · {call_stats['interested'] or 0} Interested · {call_stats['recordings'] or 0} Rec)\n"
        f"• **Leads Queue:** {lead_stats['total'] or 0} assigned ({lead_stats['pending'] or 0} Pending · {lead_stats['hot'] or 0} Hot AI)\n"
        f"• **Desktop PC:** {'Online now' if pc_online else 'Offline'} ({pc_str} active today)"
    )

    actions = [
        {"label": f"Open {name}'s Profile", "url": profile_url},
        {"label": "Attendance History", "url": att_hist_url},
    ]
    if can_access_calling_workspace(user):
        pending_leads_url = f"{reverse('web:leads')}?status=PENDING&owner={target.pk}"
        actions.append({"label": f"Pending Leads ({lead_stats['pending'] or 0})", "url": pending_leads_url})
        actions.append({"label": "Today's Calls", "url": calls_url})

    downloads = []
    if can_access_calling_workspace(user):
        fname = f"calls_{_slug_part(name)}_{today.isoformat()}.xlsx"
        downloads.append({
            "label": f"{name}'s Calls Today (Excel)",
            "filename": fname,
            "url": build_export_url(user, "calls", {
                "start_date": today.isoformat(),
                "end_date": today.isoformat(),
                "employee_id": target.pk,
                "filename": fname,
            }),
        })

    auto_nav = {"url": profile_url, "title": f"{name}'s Profile"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None

    return {
        "reply": reply,
        "intent": "employee_lookup",
        "needs_clarification": False,
        "summary_pills": [
            {"label": "Attendance", "value": att_label, "tone": "mint" if today_att and today_att.status_code in ("FULL_SHIFT", "ACTIVE_SHIFT") else "amber"},
            {"label": "Calls Today", "value": str(call_stats["total"] or 0), "tone": "blue"},
            {"label": "Interested", "value": str(call_stats["interested"] or 0), "tone": "mint"},
            {"label": "PC Active", "value": pc_str, "tone": "violet"},
        ],
        "table": None,
        "items": [],
        "downloads": downloads,
        "actions": actions,
        "auto_navigate": auto_nav,
        "suggestions": [
            {"label": f"{name}'s pending leads ({lead_stats['pending'] or 0})", "prompt": f"Total pending leads of {name}"},
            {"label": f"{name}'s interested calls Excel", "prompt": f"Excel of interested calls today by {name}"},
            {"label": f"{name}'s recordings", "prompt": f"Show call recordings by {name}"},
            {"label": f"{name}'s monthly attendance", "prompt": f"Monthly payment attendance for {name}"},
        ],
        "pending_context": {"last_query": _serialize_last_query(parsed)},
        "ai_mode": ai_mode,
    }


def _handle_performance_summary(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    if not is_management_user(user):
        parsed["emp"] = {"mode": "self", "user": user, "candidates": [user], "raw_mention": "self"}
        return _handle_employee_lookup(parsed, user, ai_mode)

    from .performance_views import _caller_rows

    today = timezone.localdate()
    sd, ed, label = _date_bounds_from_spec(parsed["date"], default_today=False)
    if not sd or not ed:
        sd = today - timedelta(days=6)
        ed = today
        label = "Last 7 days"

    rows, _ = _caller_rows(sd, ed)
    total_calls = sum(r["calls"] for r in rows)
    total_interested = sum(r["interested"] for r in rows)
    total_conversions = sum(r["conversions"] for r in rows)

    table_rows = []
    for r in rows[:6]:
        c = r["caller"]
        table_rows.append({
            "cells": [
                {"text": f"#{r['rank']} {_user_display_name(c)}", "url": reverse("web:caller-detail", args=[c.pk])},
                {"text": str(r["calls"])},
                {"text": str(r["interested"]), "badge": "mint"},
                {"text": str(r["conversions"]), "badge": "blue"},
                {"text": str(r["total_points"]), "badge": "violet"},
            ]
        })

    top_txt = f"Top performer: **{_user_display_name(rows[0]['caller'])}** ({rows[0]['total_points']} pts, {rows[0]['calls']} calls)." if rows else "No caller activity found."
    reply = f"**Performance Leaderboard ({label})** — {len(rows)} callers, **{total_calls} calls**, **{total_interested} interested**, **{total_conversions} admissions**.\n{top_txt}"

    perf_url = f"{reverse('web:performance')}?{urlencode({'start_date': sd.isoformat(), 'end_date': ed.isoformat()})}"
    fname = f"performance_{sd.isoformat()}_to_{ed.isoformat()}.xlsx"
    auto_nav = {"url": perf_url, "title": "Performance Leaderboard"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None

    return {
        "reply": reply,
        "intent": "performance_summary",
        "needs_clarification": False,
        "summary_pills": [
            {"label": "Callers", "value": str(len(rows)), "tone": "violet"},
            {"label": "Calls", "value": str(total_calls), "tone": "blue"},
            {"label": "Interested", "value": str(total_interested), "tone": "mint"},
            {"label": "Admissions", "value": str(total_conversions), "tone": "amber"},
        ],
        "table": {
            "caption": f"Top {len(table_rows)} performers ({label})",
            "headers": ["Caller", "Calls", "Interested", "Admissions", "Points"],
            "rows": table_rows,
        } if table_rows else None,
        "items": [],
        "downloads": [{
            "label": f"Download Performance Excel ({len(rows)} rows)",
            "filename": fname,
            "url": build_export_url(user, "performance", {
                "start_date": sd.isoformat(),
                "end_date": ed.isoformat(),
                "filename": fname,
            }),
        }],
        "actions": [{"label": "Open Performance Page", "url": perf_url}],
        "auto_navigate": auto_nav,
        "suggestions": [
            {"label": "Today's performance", "prompt": "Performance today"},
            {"label": "This month performance Excel", "prompt": "Performance this month excel"},
            {"label": "Interested calls today Excel", "prompt": "Excel of interested leads calls today"},
        ],
        "pending_context": {"last_query": _serialize_last_query(parsed)},
        "ai_mode": ai_mode,
    }


def _handle_followups_report(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    if not can_access_calling_workspace(user):
        return {
            "reply": "Follow-ups are available for calling and management roles.",
            "intent": "followups_report",
            "needs_clarification": False,
            "summary_pills": [],
            "table": None,
            "items": [],
            "downloads": [],
            "actions": [{"label": "My Workspace", "url": reverse("web:employee-home")}],
            "auto_navigate": None,
            "suggestions": get_starter_suggestions(user)[:4],
            "pending_context": {},
            "ai_mode": ai_mode,
        }

    emp_info = parsed["emp"]
    if emp_info["mode"] == "ambiguous":
        return _employee_ambiguity_response(parsed, ai_mode)
    if emp_info["mode"] == "unmatched":
        return _employee_unmatched_response(parsed, user, ai_mode)
    if emp_info["mode"] == "restricted_other":
        return _restricted_employee_response(user, emp_info["raw_mention"], ai_mode)

    emp_user = emp_info.get("user") if is_management_user(user) else user
    tl = parsed["text_lower"]
    mode = "overdue" if re.search(r"\b(overdue|missed|late|past\s+due)\b", tl) else (
        "completed" if re.search(r"\bcompleted\b", tl) else "pending"
    )
    spec = {
        "mode": mode,
        "start_date": parsed["date"].get("start_date", ""),
        "end_date": parsed["date"].get("end_date", ""),
        "employee_id": emp_user.pk if emp_user else None,
    }
    qs = _build_followups_queryset(user, spec)
    total = qs.count()
    now = timezone.now()
    today = timezone.localdate()
    base_vis = visible_followups(user)
    if emp_user and is_management_user(user):
        base_vis = base_vis.filter(caller=emp_user)
    overdue_cnt = base_vis.filter(status=FollowUp.Status.PENDING, scheduled_at__lt=now).count()
    due_today_cnt = base_vis.filter(status=FollowUp.Status.PENDING, scheduled_at__date=today).count()

    table_rows = []
    for fu in qs[:6]:
        lead_name = fu.lead.name if fu.lead else (fu.phone_number or "External")
        lead_url = reverse("web:lead-detail", args=[fu.lead_id]) if fu.lead_id else ""
        is_od = fu.status == FollowUp.Status.PENDING and fu.scheduled_at < now
        table_rows.append({
            "cells": [
                {"text": lead_name, "url": lead_url, "sub": fu.lead.phone if fu.lead else fu.phone_number},
                {"text": _user_display_name(fu.caller)},
                {"text": timezone.localtime(fu.scheduled_at).strftime("%d %b, %I:%M %p")},
                {"text": "Overdue" if is_od else fu.get_status_display(), "badge": "rose" if is_od else "amber"},
            ]
        })

    url_params: dict[str, Any] = {"status": "overdue" if mode == "overdue" else ("COMPLETED" if mode == "completed" else "PENDING")}
    if emp_user and is_management_user(user):
        url_params["caller"] = emp_user.pk
    if spec["start_date"]:
        url_params["date_from"] = spec["start_date"]
    if spec["end_date"]:
        url_params["date_to"] = spec["end_date"]
    fu_url = f"{reverse('web:followups')}?{urlencode(url_params)}"
    fname = f"followups_{mode}_{today.isoformat()}.xlsx"

    who_txt = f" for **{_user_display_name(emp_user)}**" if emp_user else ""
    reply = f"Found **{total} {mode} follow-up(s)**{who_txt} ({overdue_cnt} overdue · {due_today_cnt} due today)."

    auto_nav = {"url": fu_url, "title": "Follow-ups"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None
    return {
        "reply": reply,
        "intent": "followups_report",
        "needs_clarification": False,
        "summary_pills": [
            {"label": f"{mode.title()}", "value": str(total), "tone": "rose" if mode == "overdue" else "violet"},
            {"label": "Overdue", "value": str(overdue_cnt), "tone": "rose"},
            {"label": "Due Today", "value": str(due_today_cnt), "tone": "amber"},
        ],
        "table": {
            "caption": f"Showing {len(table_rows)} of {total} follow-ups",
            "headers": ["Lead", "Caller", "Scheduled", "Status"],
            "rows": table_rows,
        } if table_rows else None,
        "items": [],
        "downloads": [{
            "label": f"Download Follow-ups Excel ({total} rows)",
            "filename": fname,
            "url": build_export_url(user, "followups", {**spec, "filename": fname}),
        }] if (total > 0 or parsed.get("export_excel")) else [],
        "actions": [{"label": "Open Follow-ups Page", "url": fu_url}],
        "auto_navigate": auto_nav,
        "suggestions": [
            {"label": "Overdue follow-ups Excel", "prompt": "Excel of overdue follow-ups"},
            {"label": "Follow-ups due today", "prompt": "Follow-ups today"},
        ],
        "pending_context": {"last_query": _serialize_last_query(parsed)},
        "ai_mode": ai_mode,
    }


def _handle_admissions_report(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    if not can_access_calling_workspace(user):
        return {
            "reply": "Admissions data is available for calling and management roles.",
            "intent": "admissions_report",
            "needs_clarification": False,
            "summary_pills": [],
            "table": None,
            "items": [],
            "downloads": [],
            "actions": [{"label": "My Workspace", "url": reverse("web:employee-home")}],
            "auto_navigate": None,
            "suggestions": get_starter_suggestions(user)[:4],
            "pending_context": {},
            "ai_mode": ai_mode,
        }

    emp_info = parsed["emp"]
    if emp_info["mode"] == "ambiguous":
        return _employee_ambiguity_response(parsed, ai_mode)
    if emp_info["mode"] == "unmatched":
        return _employee_unmatched_response(parsed, user, ai_mode)
    if emp_info["mode"] == "restricted_other":
        return _restricted_employee_response(user, emp_info["raw_mention"], ai_mode)

    emp_user = emp_info.get("user") if is_management_user(user) else user
    spec = {
        "start_date": parsed["date"].get("start_date", ""),
        "end_date": parsed["date"].get("end_date", ""),
        "label": parsed["date"].get("label", ""),
        "employee_id": emp_user.pk if emp_user else None,
    }
    qs = _build_admissions_queryset(user, spec)
    total = qs.count()
    fees_total = qs.aggregate(s=Sum("fees"))["s"] or 0

    table_rows = []
    for adm in qs[:6]:
        lead_url = reverse("web:lead-detail", args=[adm.lead_id]) if adm.lead_id else ""
        table_rows.append({
            "cells": [
                {"text": adm.student_name, "url": lead_url, "sub": adm.student_phone},
                {"text": adm.course or "-"},
                {"text": adm.college or "-"},
                {"text": _user_display_name(adm.caller)},
                {"text": adm.admission_date.strftime("%d %b %Y")},
            ]
        })

    url_params: dict[str, Any] = {}
    if emp_user and is_management_user(user):
        url_params["caller"] = emp_user.pk
    if spec["start_date"]:
        url_params["start_date"] = spec["start_date"]
    if spec["end_date"]:
        url_params["end_date"] = spec["end_date"]
    adm_url = f"{reverse('web:admissions')}?{urlencode(url_params)}" if url_params else reverse("web:admissions")
    fname = f"admissions_{timezone.localdate().isoformat()}.xlsx"

    when_txt = f" ({parsed['date']['label']})" if parsed["date"].get("label") else ""
    who_txt = f" by **{_user_display_name(emp_user)}**" if emp_user else ""
    reply = f"Found **{total} admission(s)**{who_txt}{when_txt} with gross fees **₹{fees_total:,.0f}**."

    auto_nav = {"url": adm_url, "title": "Admissions"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None
    return {
        "reply": reply,
        "intent": "admissions_report",
        "needs_clarification": False,
        "summary_pills": [
            {"label": "Admissions", "value": str(total), "tone": "mint"},
            {"label": "Fees Value", "value": f"₹{fees_total:,.0f}", "tone": "violet"},
        ],
        "table": {
            "caption": f"Showing {len(table_rows)} of {total} admissions",
            "headers": ["Student", "Course", "College", "Caller", "Date"],
            "rows": table_rows,
        } if table_rows else None,
        "items": [],
        "downloads": [{
            "label": f"Download Admissions Excel ({total} rows)",
            "filename": fname,
            "url": build_export_url(user, "admissions", {**spec, "filename": fname}),
        }] if (total > 0 or parsed.get("export_excel")) else [],
        "actions": [{"label": "Open Admissions Page", "url": adm_url}],
        "auto_navigate": auto_nav,
        "suggestions": [
            {"label": "Admissions this month (Excel)", "prompt": "Excel of admissions this month"},
            {"label": "Interested calls today", "prompt": "Interested leads calls today"},
        ],
        "pending_context": {"last_query": _serialize_last_query(parsed)},
        "ai_mode": ai_mode,
    }


def _handle_pc_tracking(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    from apps.activity.models import DesktopDailySummary, DesktopDevice

    emp_info = parsed["emp"]
    if emp_info["mode"] == "ambiguous":
        return _employee_ambiguity_response(parsed, ai_mode)
    if emp_info["mode"] == "unmatched":
        return _employee_unmatched_response(parsed, user, ai_mode)
    if emp_info["mode"] == "restricted_other":
        return _restricted_employee_response(user, emp_info["raw_mention"], ai_mode)

    today = timezone.localdate()
    now = timezone.now()
    sd, ed, label = _date_bounds_from_spec(parsed["date"], default_today=True)
    emp_user = emp_info.get("user") if is_management_user(user) else user

    online_qs = DesktopDevice.objects.filter(
        is_active=True, is_revoked=False, last_seen_at__gte=now - timedelta(minutes=5)
    ).select_related("user")
    summary_qs = DesktopDailySummary.objects.filter(date__gte=sd, date__lte=ed).select_related("user")

    if not is_management_user(user):
        online_qs = online_qs.filter(user=user)
        summary_qs = summary_qs.filter(user=user)
    elif emp_user:
        online_qs = online_qs.filter(user=emp_user)
        summary_qs = summary_qs.filter(user=emp_user)

    online_user_ids = set(online_qs.values_list("user_id", flat=True))
    per_emp = (
        summary_qs.values("user_id", "user__first_name", "user__last_name", "user__username")
        .annotate(active_sec=Sum("total_active_seconds"), idle_sec=Sum("total_idle_seconds"))
        .order_by("-active_sec")
    )
    rows_list = list(per_emp)
    total_active_sec = sum(r["active_sec"] or 0 for r in rows_list)

    table_rows = []
    for r in rows_list[:6]:
        ename = (f"{r['user__first_name'] or ''} {r['user__last_name'] or ''}").strip() or r["user__username"]
        is_on = r["user_id"] in online_user_ids
        table_rows.append({
            "cells": [
                {"text": ename, "url": reverse("web:pc-tracking-employee-detail", args=[r["user_id"]])},
                {"text": "Online" if is_on else "Offline", "badge": "mint" if is_on else "slate"},
                {"text": format_seconds_to_hms(r["active_sec"])},
                {"text": format_seconds_to_hms(r["idle_sec"])},
            ]
        })

    pc_url = reverse("web:pc-tracking-dashboard")
    fname = f"pc_tracking_{sd.isoformat()}.xlsx"
    reply = (
        f"**PC Work Tracking ({label})**: **{len(online_user_ids)} employee(s)** online right now, "
        f"**{len(rows_list)}** tracked with **{format_seconds_to_hms(total_active_sec)}** total active workstation time."
    )

    auto_nav = {"url": pc_url, "title": "PC Work Tracking"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None
    return {
        "reply": reply,
        "intent": "pc_tracking",
        "needs_clarification": False,
        "summary_pills": [
            {"label": "Online Now", "value": str(len(online_user_ids)), "tone": "mint"},
            {"label": "Tracked Staff", "value": str(len(rows_list)), "tone": "blue"},
            {"label": "Active Time", "value": format_seconds_to_hms(total_active_sec), "tone": "violet"},
        ],
        "table": {
            "caption": f"Top {len(table_rows)} workstation summaries ({label})",
            "headers": ["Employee", "Live", "Active Time", "Idle Time"],
            "rows": table_rows,
        } if table_rows else None,
        "items": [],
        "downloads": [{
            "label": f"Download PC Tracking Excel ({len(rows_list)} rows)",
            "filename": fname,
            "url": build_export_url(user, "pc_tracking", {
                "start_date": sd.isoformat(),
                "end_date": ed.isoformat(),
                "employee_id": emp_user.pk if emp_user else None,
                "filename": fname,
            }),
        }] if (rows_list or parsed.get("export_excel")) else [],
        "actions": [{"label": "Open PC Tracking Dashboard", "url": pc_url}],
        "auto_navigate": auto_nav,
        "suggestions": [
            {"label": "PC tracking yesterday", "prompt": "PC tracking yesterday"},
            {"label": "Attendance today", "prompt": "Who is present today?"},
        ],
        "pending_context": {"last_query": _serialize_last_query(parsed)},
        "ai_mode": ai_mode,
    }


def _handle_work_reports(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    emp_info = parsed["emp"]
    if emp_info["mode"] == "ambiguous":
        return _employee_ambiguity_response(parsed, ai_mode)
    if emp_info["mode"] == "unmatched":
        return _employee_unmatched_response(parsed, user, ai_mode)
    if emp_info["mode"] == "restricted_other":
        return _restricted_employee_response(user, emp_info["raw_mention"], ai_mode)

    sd, ed, label = _date_bounds_from_spec(parsed["date"], default_today=True)
    emp_user = emp_info.get("user") if is_management_user(user) else user

    qs = WorkReport.objects.select_related("employee").filter(date__gte=sd, date__lte=ed)
    if not is_management_user(user):
        qs = qs.filter(employee=user)
    elif emp_user:
        qs = qs.filter(employee=emp_user)
    qs = qs.order_by("-date", "-updated_at")
    total = qs.count()

    missing_names = []
    if is_management_user(user) and not emp_user and sd == ed:
        submitted_ids = set(qs.values_list("employee_id", flat=True))
        active_staff = User.objects.filter(is_active=True).exclude(role__in=ADMIN_ROLES).order_by("first_name", "username")
        missing_names = [_user_display_name(u) for u in active_staff if u.pk not in submitted_ids]

    table_rows = []
    for wr in qs[:6]:
        table_rows.append({
            "cells": [
                {"text": _user_display_name(wr.employee), "url": reverse("web:report-edit", args=[wr.pk])},
                {"text": wr.date.strftime("%d %b %Y")},
                {"text": (wr.notes[:70] + "…") if len(wr.notes or "") > 70 else (wr.notes or "Submitted")},
            ]
        })

    rep_url = f"{reverse('web:reports')}?{urlencode({'start_date': sd.isoformat(), 'end_date': ed.isoformat()})}"
    fname = f"work_reports_{sd.isoformat()}.xlsx"
    reply = f"**Work Reports ({label})**: **{total} submitted**."
    if missing_names:
        sample = ", ".join(missing_names[:5])
        extra = f" (+{len(missing_names) - 5} more)" if len(missing_names) > 5 else ""
        reply += f"\nPending submission ({len(missing_names)}): {sample}{extra}."

    auto_nav = {"url": rep_url, "title": "Work Reports"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None
    return {
        "reply": reply,
        "intent": "work_reports",
        "needs_clarification": False,
        "summary_pills": [
            {"label": "Submitted", "value": str(total), "tone": "mint"},
            *([{"label": "Not Submitted", "value": str(len(missing_names)), "tone": "amber"}] if is_management_user(user) and not emp_user and sd == ed else []),
        ],
        "table": {
            "caption": f"Showing {len(table_rows)} of {total} work reports",
            "headers": ["Employee", "Date", "Notes"],
            "rows": table_rows,
        } if table_rows else None,
        "items": [],
        "downloads": [{
            "label": f"Download Work Reports Excel ({total} rows)",
            "filename": fname,
            "url": build_export_url(user, "work_reports", {
                "start_date": sd.isoformat(),
                "end_date": ed.isoformat(),
                "employee_id": emp_user.pk if emp_user else None,
                "filename": fname,
            }),
        }] if (total > 0 or parsed.get("export_excel")) else [],
        "actions": [{"label": "Open Work Reports", "url": rep_url}],
        "auto_navigate": auto_nav,
        "suggestions": [
            {"label": "Work reports yesterday", "prompt": "Work reports yesterday"},
            {"label": "Download Excel", "prompt": "Download excel"},
        ],
        "pending_context": {"last_query": _serialize_last_query(parsed)},
        "ai_mode": ai_mode,
    }


def _handle_projects_report(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    emp_info = parsed["emp"]
    if emp_info["mode"] == "ambiguous":
        return _employee_ambiguity_response(parsed, ai_mode)
    if emp_info["mode"] == "unmatched":
        return _employee_unmatched_response(parsed, user, ai_mode)
    if emp_info["mode"] == "restricted_other":
        return _restricted_employee_response(user, emp_info["raw_mention"], ai_mode)

    emp_user = emp_info.get("user") if is_management_user(user) else user
    today = timezone.localdate()
    qs = Project.objects.select_related("employee")
    if not is_management_user(user):
        qs = qs.filter(employee=user)
    elif emp_user:
        qs = qs.filter(employee=emp_user)

    tl = parsed["text_lower"]
    if re.search(r"\boverdue\b", tl):
        qs = qs.filter(due_date__lt=today).exclude(status__in=[Project.Status.COMPLETED, Project.Status.CANCELLED])
    elif re.search(r"\bpending\s+review\b", tl):
        qs = qs.filter(status=Project.Status.PENDING_REVIEW)
    elif re.search(r"\bcompleted\b", tl):
        qs = qs.filter(status=Project.Status.COMPLETED)
    else:
        qs = qs.exclude(status=Project.Status.CANCELLED)

    qs = qs.order_by("due_date", "-updated_at")
    total = qs.count()
    overdue_cnt = qs.filter(due_date__lt=today).exclude(status=Project.Status.COMPLETED).count()
    review_cnt = qs.filter(status=Project.Status.PENDING_REVIEW).count()

    table_rows = []
    for p in qs[:6]:
        table_rows.append({
            "cells": [
                {"text": p.title, "url": reverse("web:project-detail", args=[p.pk])},
                {"text": _user_display_name(p.employee)},
                {"text": p.get_status_display(), "badge": "mint" if p.status == Project.Status.COMPLETED else ("amber" if p.status == Project.Status.PENDING_REVIEW else "blue")},
                {"text": p.due_date.strftime("%d %b") if p.due_date else "-"},
            ]
        })

    proj_url = reverse("web:projects")
    fname = f"projects_{today.isoformat()}.xlsx"
    reply = f"Found **{total} project(s)** ({overdue_cnt} overdue · {review_cnt} pending review)."
    auto_nav = {"url": proj_url, "title": "Projects"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None

    return {
        "reply": reply,
        "intent": "projects_report",
        "needs_clarification": False,
        "summary_pills": [
            {"label": "Projects", "value": str(total), "tone": "violet"},
            {"label": "Overdue", "value": str(overdue_cnt), "tone": "rose"},
            {"label": "Pending Review", "value": str(review_cnt), "tone": "amber"},
        ],
        "table": {
            "caption": f"Showing {len(table_rows)} of {total} projects",
            "headers": ["Project", "Owner", "Status", "Due"],
            "rows": table_rows,
        } if table_rows else None,
        "items": [],
        "downloads": [{
            "label": f"Download Projects Excel ({total} rows)",
            "filename": fname,
            "url": build_export_url(user, "projects", {
                "employee_id": emp_user.pk if emp_user else None,
                "filename": fname,
            }),
        }] if (total > 0 or parsed.get("export_excel")) else [],
        "actions": [{"label": "Open Projects", "url": proj_url}],
        "auto_navigate": auto_nav,
        "suggestions": [
            {"label": "Overdue projects", "prompt": "Show overdue projects"},
            {"label": "Projects pending review", "prompt": "Projects pending review"},
        ],
        "pending_context": {"last_query": _serialize_last_query(parsed)},
        "ai_mode": ai_mode,
    }


def _handle_finance_summary(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    if getattr(user, "role", None) not in FINANCE_ROLES:
        return {
            "reply": "Finance overview, revenue, and expense figures are restricted to **Super Admin**, **Admin**, and **Accountant** roles.",
            "intent": "finance_summary",
            "needs_clarification": False,
            "summary_pills": [{"label": "Access", "value": "Finance Roles Only", "tone": "rose"}],
            "table": None,
            "items": [],
            "downloads": [],
            "actions": [{"label": "My Salary Records", "url": reverse("web:payroll")}],
            "auto_navigate": None,
            "suggestions": get_starter_suggestions(user)[:4],
            "pending_context": {},
            "ai_mode": ai_mode,
        }

    today = timezone.localdate()
    sd, ed, label = _date_bounds_from_spec(parsed["date"], default_today=False)
    if not sd or not ed:
        sd = today.replace(day=1)
        ed = today
        label = sd.strftime("%B %Y")

    receipts = Payment.objects.filter(date__gte=sd, date__lte=ed).aggregate(s=Sum("amount"))["s"] or 0
    expenses = Expense.objects.filter(voided=False, date__gte=sd, date__lte=ed).aggregate(s=Sum("amount"))["s"] or 0
    salaries = Payroll.objects.filter(payment_date__gte=sd, payment_date__lte=ed).aggregate(s=Sum("amount"))["s"] or 0
    open_queries = PayrollQuery.objects.filter(resolved_at__isnull=True).count()
    net = receipts - expenses - salaries

    fin_url = reverse("web:finance-overview")
    reply = (
        f"**Finance Summary ({label})**\n"
        f"• **Receipts:** ₹{receipts:,.2f}\n"
        f"• **Expenses:** ₹{expenses:,.2f}\n"
        f"• **Salaries Paid:** ₹{salaries:,.2f}\n"
        f"• **Net Cashflow:** ₹{net:,.2f} · **{open_queries} open payroll queries**"
    )
    auto_nav = {"url": fin_url, "title": "Finance Overview"} if parsed.get("wants_navigate") and not parsed.get("export_excel") else None

    return {
        "reply": reply,
        "intent": "finance_summary",
        "needs_clarification": False,
        "summary_pills": [
            {"label": "Receipts", "value": f"₹{receipts:,.0f}", "tone": "mint"},
            {"label": "Expenses", "value": f"₹{expenses:,.0f}", "tone": "rose"},
            {"label": "Salaries", "value": f"₹{salaries:,.0f}", "tone": "amber"},
            {"label": "Open Queries", "value": str(open_queries), "tone": "violet"},
        ],
        "table": None,
        "items": [],
        "downloads": [],
        "actions": [
            {"label": "Finance Overview", "url": fin_url},
            {"label": "Invoices & Revenue", "url": reverse("web:invoices")},
            {"label": "Expenses", "url": reverse("web:expenses")},
            {"label": "Salary Records", "url": reverse("web:payroll")},
        ],
        "auto_navigate": auto_nav,
        "suggestions": [
            {"label": "Monthly payment attendance Excel", "prompt": "Monthly payment attendance excel report"},
            {"label": "Finance last month", "prompt": "Finance summary last month"},
        ],
        "pending_context": {"last_query": _serialize_last_query(parsed)},
        "ai_mode": ai_mode,
    }


def _handle_navigate(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    page_def = parsed.get("page_match")
    if not page_def:
        return _handle_global_search(parsed, user, ai_mode)

    if not page_def["perm"](user):
        return {
            "reply": f"**{page_def['title']}** is not enabled for your account role ({user.get_role_display()}).",
            "intent": "navigate",
            "needs_clarification": False,
            "summary_pills": [],
            "table": None,
            "items": [],
            "downloads": [],
            "actions": [{"label": "Go to Overview", "url": reverse("web:dashboard") if can_access_calling_workspace(user) else reverse("web:employee-home")}],
            "auto_navigate": None,
            "suggestions": get_starter_suggestions(user)[:4],
            "pending_context": {},
            "ai_mode": ai_mode,
        }

    # Apply helpful pre-filters if navigating to calls / leads / recordings / attendance
    params: dict[str, Any] = {}
    emp_user = parsed["emp"].get("user") if is_management_user(user) else None
    key = page_def["key"]
    if key == "calls":
        if parsed.get("outcome_code"):
            params["outcome"] = parsed["outcome_code"]
        if parsed.get("direction"):
            params["direction"] = parsed["direction"]
        if parsed["date"].get("start_date"):
            params["start_date"] = parsed["date"]["start_date"]
        if parsed["date"].get("end_date"):
            params["end_date"] = parsed["date"]["end_date"]
        if emp_user:
            params["caller"] = emp_user.pk
    elif key == "leads":
        if parsed.get("lead_status_code"):
            params["status"] = parsed["lead_status_code"]
        if parsed.get("temperature"):
            params["temperature"] = parsed["temperature"]
        if emp_user:
            params["owner"] = emp_user.pk
    elif key == "recordings":
        if parsed.get("direction"):
            params["direction"] = parsed["direction"]
        if parsed["date"].get("start_date"):
            params["date_from"] = parsed["date"]["start_date"]
        if parsed["date"].get("end_date"):
            params["date_to"] = parsed["date"]["end_date"]
        if emp_user:
            params["caller"] = emp_user.pk
    elif key == "attendance":
        if re.search(r"\b(payment|payroll|salary|monthly)\b", parsed["text_lower"]):
            params["tab"] = "payroll"
            params["month"] = parsed["date"].get("month_key") or timezone.localdate().strftime("%Y-%m")

    target_url = _page_url(page_def, params)
    auto_nav = {"url": target_url, "title": page_def["title"]} if parsed.get("wants_navigate") else None
    reply = (
        f"Opening **{page_def['title']}** — {page_def['desc']}"
        if auto_nav else f"Suggested CRM page: **{page_def['title']}** — {page_def['desc']}"
    )
    return {
        "reply": reply,
        "intent": "navigate",
        "needs_clarification": False,
        "summary_pills": [],
        "table": None,
        "items": [{
            "title": page_def["title"],
            "subtitle": page_def["desc"],
            "meta": target_url,
            "badge": "CRM Page",
            "badge_tone": "violet",
            "url": target_url,
        }],
        "downloads": [],
        "actions": [{"label": f"Open {page_def['title']}", "url": target_url}],
        "auto_navigate": auto_nav,
        "suggestions": get_starter_suggestions(user)[:4],
        "pending_context": {},
        "ai_mode": ai_mode,
    }


def _handle_global_search(parsed: dict[str, Any], user: User, ai_mode: str) -> dict[str, Any]:
    raw_q = parsed.get("phone") or _extract_free_search_terms(parsed["text_norm"]) or parsed["text_norm"].strip()
    items = []
    actions = []

    # 1. Search Leads
    if can_access_calling_workspace(user) and raw_q:
        lead_hits = list(_build_leads_queryset(user, {"search": raw_q})[:4])
        for l in lead_hits:
            items.append({
                "title": l.name,
                "subtitle": f"{l.phone} · {l.get_status_display()} · Assigned: {_user_display_name(l.assigned_caller)}",
                "meta": f"AI Score {int(l.ai_score or 0)} ({l.get_ai_temperature_display()})" + (f" · {l.preferred_course_label}" if l.preferred_course_label else ""),
                "badge": "Lead",
                "badge_tone": "mint",
                "url": reverse("web:lead-detail", args=[l.pk]),
            })
        if lead_hits:
            actions.append({"label": "Search in Lead Directory", "url": f"{reverse('web:leads')}?{urlencode({'q': raw_q})}"})

    # 2. Search Employees (management only)
    if is_management_user(user) and raw_q:
        emp_hits = list(
            User.objects.filter(is_active=True)
            .filter(
                Q(first_name__icontains=raw_q)
                | Q(last_name__icontains=raw_q)
                | Q(username__icontains=raw_q)
                | Q(email__icontains=raw_q)
            )
            .order_by("first_name", "username")[:3]
        )
        for emp in emp_hits:
            items.append({
                "title": _user_display_name(emp),
                "subtitle": f"{emp.get_role_display()} · @{emp.username}",
                "meta": emp.email or "Employee profile",
                "badge": "Employee",
                "badge_tone": "blue",
                "url": reverse("web:caller-detail", args=[emp.pk]),
            })

    # 3. Search Authorized CRM Pages
    tl = raw_q.lower()
    for page_def in CRM_PAGES:
        if not page_def["perm"](user):
            continue
        haystack = f"{page_def['title']} {page_def['desc']} {' '.join(page_def['keywords'])}".lower()
        if any(tok in haystack for tok in tl.split() if len(tok) >= 3):
            items.append({
                "title": page_def["title"],
                "subtitle": page_def["desc"],
                "meta": _page_url(page_def),
                "badge": "CRM Page",
                "badge_tone": "violet",
                "url": _page_url(page_def),
            })
            if len(items) >= 7:
                break

    if items:
        reply = f"Here are the best matches across Vaani CRM for **\"{raw_q}\"** ({len(items)} result(s)):"
    else:
        reply = (
            f"I didn't find an exact CRM match for **\"{raw_q}\"**. "
            "Try asking for an Excel report, searching by lead phone/name, checking today's attendance, or opening a page."
        )

    return {
        "reply": reply,
        "intent": "global_search",
        "needs_clarification": False,
        "summary_pills": [],
        "table": None,
        "items": items[:7],
        "downloads": [],
        "actions": actions,
        "auto_navigate": None,
        "suggestions": get_starter_suggestions(user)[:5],
        "pending_context": {},
        "ai_mode": ai_mode,
    }


# ---------------------------------------------------------------------------
# Main Public Entrypoints
# ---------------------------------------------------------------------------

def handle_assistant_query(
    user: User,
    message: str,
    context: dict[str, Any] | None = None,
    current_path: str = "",
) -> dict[str, Any]:
    """Processes a text or voice-transcribed user command and returns a structured JSON response."""
    text_norm = _normalize_query(message)
    if not text_norm:
        return _handle_help(user, "smart_nlu")

    today = timezone.localdate()

    # Check pending clarification / short follow-up first
    parsed = _apply_pending_or_followup(text_norm, user, today, context)
    ai_mode = "smart_nlu"
    if parsed is None:
        llm_hint, ai_mode = _try_llm_parse(text_norm, today)
        parsed = _classify_intent(text_norm, user, today, llm_hint=llm_hint, current_path=current_path)

        # Carry over previous employee context on natural follow-up / correction phrasing
        # e.g. after "total pending calls of Putul Mondal", user says "what about followups?" or "their calls today" or "show recordings instead"
        last_query = context.get("last_query") if isinstance(context, dict) else None
        if (
            isinstance(last_query, dict)
            and last_query.get("employee_id")
            and parsed.get("emp", {}).get("mode") == "none"
            and is_management_user(user)
            and re.search(r"\b(instead|their|his|her|same|what\s+about|how\s+about|and\s+(?:their|his|her|followups?|calls?|recordings?|attendance|leads?))\b", parsed.get("text_lower", ""))
        ):
            prev_emp = User.objects.filter(pk=last_query["employee_id"], is_active=True).first()
            if prev_emp:
                parsed["emp"] = {
                    "mode": "matched",
                    "user": prev_emp,
                    "candidates": [prev_emp],
                    "raw_mention": _user_display_name(prev_emp),
                }

    intent = parsed.get("intent", "global_search")
    dispatch = {
        "help": lambda: _handle_help(user, ai_mode),
        "clarify_report": lambda: _handle_clarify_report(parsed, user, ai_mode),
        "calls_report": lambda: _handle_calls_report(parsed, user, ai_mode),
        "leads_search": lambda: _handle_leads_search(parsed, user, ai_mode),
        "recordings_search": lambda: _handle_recordings_search(parsed, user, ai_mode),
        "attendance_report": lambda: _handle_attendance_report(parsed, user, ai_mode),
        "employee_lookup": lambda: _handle_employee_lookup(parsed, user, ai_mode),
        "performance_summary": lambda: _handle_performance_summary(parsed, user, ai_mode),
        "followups_report": lambda: _handle_followups_report(parsed, user, ai_mode),
        "admissions_report": lambda: _handle_admissions_report(parsed, user, ai_mode),
        "pc_tracking": lambda: _handle_pc_tracking(parsed, user, ai_mode),
        "work_reports": lambda: _handle_work_reports(parsed, user, ai_mode),
        "projects_report": lambda: _handle_projects_report(parsed, user, ai_mode),
        "finance_summary": lambda: _handle_finance_summary(parsed, user, ai_mode),
        "navigate": lambda: _handle_navigate(parsed, user, ai_mode),
        "global_search": lambda: _handle_global_search(parsed, user, ai_mode),
    }
    handler = dispatch.get(intent, dispatch["global_search"])
    return handler()


def build_assistant_export_response(user: User, token: str) -> HttpResponse:
    """Validates a signed export token, re-checks live RBAC, and returns a styled .xlsx HttpResponse."""
    payload = verify_export_token(user, token)
    kind = payload.get("kind", "")
    params = payload.get("params") or {}
    filename = params.get("filename") or f"vaani_{kind or 'report'}.xlsx"

    if kind == "calls":
        if not can_access_calling_workspace(user):
            raise PermissionDenied("Not authorized to export calls.")
        qs = _build_calls_queryset(user, params)
        return export_calls_excel(qs, filename=filename)

    if kind == "leads":
        if not can_access_calling_workspace(user):
            raise PermissionDenied("Not authorized to export leads.")
        qs = _build_leads_queryset(user, params)
        return export_leads_excel(qs, filename=filename)

    if kind == "attendance_payroll":
        today = timezone.localdate()
        m_start, m_end, m_key, _, _ = parse_month_bounds(params.get("month_key"), today=today)
        can_org = is_management_user(user) or getattr(user, "role", None) in FINANCE_ROLES
        emp_id = params.get("employee_id") if can_org else user.pk
        report = build_payroll_attendance_report(
            user=user, start_date=m_start, end_date=m_end, employee_id=emp_id, now=timezone.now()
        )
        return export_payroll_attendance_excel(report, filename=filename)

    if kind == "attendance_daily":
        sd, ed, _ = _date_bounds_from_spec(params, default_today=True)
        can_org = is_management_user(user) or getattr(user, "role", None) in FINANCE_ROLES
        emp_id = params.get("employee_id") if can_org else user.pk
        records = get_attendance_records(user=user, start_date=sd, end_date=ed, employee_id=emp_id, now=timezone.now())
        sf = params.get("status_filter") or ""
        if sf == "ABSENT":
            records = [r for r in records if r.status_code in ("ABSENT", "NOT_STARTED")]
        elif sf == "PRESENT_GROUP":
            records = [r for r in records if r.status_code in ("FULL_SHIFT", "ACTIVE_SHIFT", "SHORT_SHIFT", "MISSING_CHECKOUT")]
        elif sf:
            records = [r for r in records if r.status_code == sf]
        return export_attendance_excel(records, filename=filename)

    if kind == "recordings":
        if not can_access_calling_workspace(user):
            raise PermissionDenied("Not authorized to export recordings.")
        qs = _build_recordings_queryset(user, params)
        headers = [
            "Call ID", "Started At", "Direction", "Caller", "Lead Name", "Phone",
            "Outcome", "Duration", "AI Status", "Sentiment", "AI Summary", "Next Action",
        ]
        rows = []
        for rec in qs.iterator(chunk_size=500):
            c = rec.call
            rows.append([
                c.pk,
                export_format_dt(c.started_at),
                c.get_direction_display(),
                _user_display_name(c.caller),
                c.lead.name if c.lead else "External Call",
                c.lead.phone if c.lead else c.phone_number,
                c.get_outcome_display() or "No outcome",
                rec.duration_display,
                rec.get_transcript_status_display(),
                rec.get_ai_sentiment_display() if rec.ai_sentiment else "-",
                rec.ai_summary or "",
                rec.ai_next_action or "",
            ])
        return export_assistant_table_excel(
            title="VAANI CRM — CALL RECORDINGS & AI INSIGHTS",
            subtitle=f"Exported by {_user_display_name(user)}",
            headers=headers,
            rows=rows,
            filename=filename,
            sheet_name="Recordings",
        )

    if kind == "followups":
        if not can_access_calling_workspace(user):
            raise PermissionDenied("Not authorized to export follow-ups.")
        qs = _build_followups_queryset(user, params)
        headers = ["ID", "Lead Name", "Phone", "Caller", "Scheduled At", "Status", "Notes"]
        rows = [
            [
                fu.pk,
                fu.lead.name if fu.lead else "External",
                fu.lead.phone if fu.lead else fu.phone_number,
                _user_display_name(fu.caller),
                export_format_dt(fu.scheduled_at),
                fu.get_status_display(),
                fu.notes or "",
            ]
            for fu in qs.iterator(chunk_size=500)
        ]
        return export_assistant_table_excel(
            title="VAANI CRM — FOLLOW-UPS REPORT",
            subtitle=f"Filter: {(params.get('mode') or 'pending').title()}  |  Exported by {_user_display_name(user)}",
            headers=headers,
            rows=rows,
            filename=filename,
            sheet_name="Follow-ups",
        )

    if kind == "admissions":
        if not can_access_calling_workspace(user):
            raise PermissionDenied("Not authorized to export admissions.")
        qs = _build_admissions_queryset(user, params)
        headers = ["ID", "Student Name", "Phone", "Type", "Course", "College", "Country", "Caller", "Admission Date", "Fees", "Notes"]
        rows = [
            [
                adm.pk,
                adm.student_name,
                adm.student_phone,
                adm.get_candidate_type_display(),
                adm.course or "",
                adm.college or "",
                adm.country or "",
                _user_display_name(adm.caller),
                adm.admission_date.strftime("%Y-%m-%d"),
                float(adm.fees) if adm.fees is not None else 0,
                adm.notes or "",
            ]
            for adm in qs.iterator(chunk_size=500)
        ]
        return export_assistant_table_excel(
            title="VAANI CRM — ADMISSIONS REPORT",
            subtitle=f"Exported by {_user_display_name(user)}",
            headers=headers,
            rows=rows,
            filename=filename,
            sheet_name="Admissions",
        )

    if kind == "performance":
        if not is_management_user(user):
            raise PermissionDenied("Management role required to export team performance.")
        from .performance_views import _caller_rows

        sd, ed, label = _date_bounds_from_spec(params, default_today=True)
        rows_data, _ = _caller_rows(sd, ed)
        headers = [
            "Rank", "Caller", "Username", "Calls", "Connected", "Talk Time",
            "Interested", "Admissions", "Hot Leads", "Pending Leads", "Total Points",
        ]
        rows = [
            [
                r["rank"],
                _user_display_name(r["caller"]),
                r["caller"].username,
                r["calls"],
                r.get("connected_calls", 0),
                export_format_duration(r.get("talk_seconds", 0)),
                r["interested"],
                r["conversions"],
                r.get("hot_leads", 0),
                r.get("left_to_call", 0),
                r["total_points"],
            ]
            for r in rows_data
        ]
        return export_assistant_table_excel(
            title=f"VAANI CRM — CALLER PERFORMANCE ({label.upper()})",
            subtitle=f"Period: {sd.isoformat()} to {ed.isoformat()}  |  Exported by {_user_display_name(user)}",
            headers=headers,
            rows=rows,
            filename=filename,
            sheet_name="Performance",
        )

    if kind == "pc_tracking":
        from apps.activity.models import DesktopDailySummary

        sd, ed, label = _date_bounds_from_spec(params, default_today=True)
        qs = DesktopDailySummary.objects.filter(date__gte=sd, date__lte=ed).select_related("user")
        if not is_management_user(user):
            qs = qs.filter(user=user)
        elif params.get("employee_id"):
            qs = qs.filter(user_id=int(params["employee_id"]))
        headers = ["Employee", "Username", "Date", "Active Time", "Idle Time", "Active Hours"]
        rows = [
            [
                _user_display_name(s.user),
                s.user.username,
                s.date.strftime("%Y-%m-%d"),
                format_seconds_to_hms(s.total_active_seconds),
                format_seconds_to_hms(s.total_idle_seconds),
                round((s.total_active_seconds or 0) / 3600.0, 2),
            ]
            for s in qs.order_by("-date", "user__first_name").iterator(chunk_size=500)
        ]
        return export_assistant_table_excel(
            title=f"VAANI CRM — PC WORK TRACKING ({label.upper()})",
            subtitle=f"Exported by {_user_display_name(user)}",
            headers=headers,
            rows=rows,
            filename=filename,
            sheet_name="PC Tracking",
        )

    if kind == "work_reports":
        sd, ed, label = _date_bounds_from_spec(params, default_today=True)
        qs = WorkReport.objects.select_related("employee").filter(date__gte=sd, date__lte=ed)
        if not is_management_user(user):
            qs = qs.filter(employee=user)
        elif params.get("employee_id"):
            qs = qs.filter(employee_id=int(params["employee_id"]))
        headers = ["Employee", "Username", "Date", "Work Links", "Notes"]
        rows = [
            [
                _user_display_name(wr.employee),
                wr.employee.username,
                wr.date.strftime("%Y-%m-%d"),
                ", ".join(wr.all_work_links),
                wr.notes or "",
            ]
            for wr in qs.order_by("-date", "employee__first_name").iterator(chunk_size=500)
        ]
        return export_assistant_table_excel(
            title=f"VAANI CRM — WORK REPORTS ({label.upper()})",
            subtitle=f"Exported by {_user_display_name(user)}",
            headers=headers,
            rows=rows,
            filename=filename,
            sheet_name="Work Reports",
        )

    if kind == "projects":
        qs = Project.objects.select_related("employee")
        if not is_management_user(user):
            qs = qs.filter(employee=user)
        elif params.get("employee_id"):
            qs = qs.filter(employee_id=int(params["employee_id"]))
        headers = ["ID", "Project Title", "Employee", "Priority", "Status", "Due Date"]
        rows = [
            [
                p.pk,
                p.title,
                _user_display_name(p.employee),
                p.get_priority_display(),
                p.get_status_display(),
                p.due_date.strftime("%Y-%m-%d") if p.due_date else "",
            ]
            for p in qs.order_by("due_date", "-updated_at").iterator(chunk_size=500)
        ]
        return export_assistant_table_excel(
            title="VAANI CRM — PROJECTS REPORT",
            subtitle=f"Exported by {_user_display_name(user)}",
            headers=headers,
            rows=rows,
            filename=filename,
            sheet_name="Projects",
        )

    raise PermissionDenied("Unknown export report type.")
