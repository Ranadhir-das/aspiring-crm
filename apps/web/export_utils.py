import csv
import io
from datetime import datetime
from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter


def sanitize_cell(value):
    """Protects against spreadsheet formula injection (CSV/Excel) from user-controlled strings.
    If a string starts with formula trigger characters (=, +, -, @, \t, \r), prepends a single quote.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        if not value:
            return ""
        if value[0] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + value
        stripped = value.lstrip()
        if stripped and stripped[0] in ("=", "+", "-", "@"):
            return "'" + value
        return value
    return value


def format_dt(dt):
    if not dt:
        return ""
    try:
        local = timezone.localtime(dt)
        return local.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(dt)


def format_duration(seconds):
    sec = max(0, int(seconds or 0))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class StreamingBuffer:
    def write(self, value):
        return value


# -----------------------------------------------------------------------------
# Lead Directory Export Definitions
# -----------------------------------------------------------------------------

LEAD_EXPORT_COLUMNS = [
    ("Lead ID", "id"),
    ("Name", "name"),
    ("Phone", "phone"),
    ("Email", "email"),
    ("Status", "status"),
    ("AI Score (0-100)", "ai_score"),
    ("Lead Temperature", "ai_temperature"),
    ("Assigned Caller", "assigned_caller"),
    ("Caller Username", "caller_username"),
    ("Import Batch", "batch"),
    ("Source", "source"),
    ("Service", "service"),
    ("Preferred Course", "preferred_course"),
    ("Location", "location"),
    ("College", "college"),
    ("NEET Status", "neet_status"),
    ("PCB %", "pcb_percentage"),
    ("Preferred Intake", "preferred_intake"),
    ("Created At", "created_at"),
    ("Updated At", "updated_at"),
    ("Notes", "notes"),
]


def lead_to_row(lead):
    caller_name = ""
    caller_user = ""
    if lead.assigned_caller:
        caller_name = lead.assigned_caller.get_full_name() or lead.assigned_caller.username
        caller_user = lead.assigned_caller.username

    batch_display = "Manual / Unbatched"
    if lead.import_batch:
        batch_display = f"{lead.import_batch.filename} (#{lead.import_batch.pk})"

    service_name = ""
    if lead.service_type:
        service_name = lead.service_type.name
    elif lead.service:
        service_name = lead.service

    return [
        lead.pk,
        sanitize_cell(lead.name),
        sanitize_cell(lead.phone),
        sanitize_cell(lead.email),
        sanitize_cell(lead.get_status_display() or lead.status),
        int(getattr(lead, "ai_score", 0) or 0),
        sanitize_cell(lead.get_ai_temperature_display() if hasattr(lead, "get_ai_temperature_display") else getattr(lead, "ai_temperature", "")),
        sanitize_cell(caller_name or "Unassigned"),
        sanitize_cell(caller_user),
        sanitize_cell(batch_display),
        sanitize_cell(lead.source),
        sanitize_cell(service_name),
        sanitize_cell(lead.preferred_course_label),
        sanitize_cell(lead.location),
        sanitize_cell(lead.college),
        sanitize_cell(lead.neet_status),
        lead.pcb_percentage if lead.pcb_percentage is not None else "",
        sanitize_cell(lead.preferred_intake),
        format_dt(lead.created_at),
        format_dt(lead.updated_at),
        sanitize_cell(lead.notes),
    ]


def export_leads_csv(queryset):
    """Streams filtered leads as a CSV file with formula-injection protection and UTF-8 BOM."""
    timestamp = timezone.localtime().strftime("%Y%m%d_%H%M%S")
    filename = f"lead_directory_{timestamp}.csv"

    def row_generator():
        yield "\ufeff"  # UTF-8 BOM for Microsoft Excel compatibility
        buffer = io.StringIO()
        writer = csv.writer(buffer)

        # Header
        writer.writerow([col[0] for col in LEAD_EXPORT_COLUMNS])
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)

        # Optimized iteration
        leads_qs = queryset.select_related("assigned_caller", "import_batch", "service_type")
        for lead in leads_qs.iterator(chunk_size=1000):
            writer.writerow(lead_to_row(lead))
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate(0)

    response = StreamingHttpResponse(row_generator(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def export_leads_excel(queryset, filename=None):
    """Exports filtered leads as an Excel (.xlsx) file using openpyxl."""
    if not filename:
        timestamp = timezone.localtime().strftime("%Y%m%d_%H%M%S")
        filename = f"lead_directory_{timestamp}.xlsx"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Leads"
    ws.views.sheetView[0].showGridLines = True

    # Styling
    header_font = Font(name="Segoe UI", size=11, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    regular_font = Font(name="Segoe UI", size=10)
    thin_border = Border(
        left=Side(style="thin", color="E2E8F0"),
        right=Side(style="thin", color="E2E8F0"),
        top=Side(style="thin", color="E2E8F0"),
        bottom=Side(style="thin", color="E2E8F0"),
    )

    # Write headers
    headers = [col[0] for col in LEAD_EXPORT_COLUMNS]
    ws.append(headers)
    for col_num in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_num)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=False)
        cell.border = thin_border
    ws.row_dimensions[1].height = 26

    # Write data
    leads_qs = queryset.select_related("assigned_caller", "import_batch", "service_type")
    row_idx = 2
    for lead in leads_qs.iterator(chunk_size=1000):
        row_data = lead_to_row(lead)
        ws.append(row_data)
        ws.row_dimensions[row_idx].height = 20
        for col_num in range(1, len(row_data) + 1):
            cell = ws.cell(row=row_idx, column=col_num)
            cell.font = regular_font
            cell.border = thin_border
            # Align IDs and numeric fields right, others left
            if col_num in (1, 6, 17):
                cell.alignment = Alignment(horizontal="right", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")
        row_idx += 1

    # Auto-fit column widths
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val_str = str(cell.value or "")
            if len(val_str) > max_len:
                max_len = len(val_str)
        ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 45)

    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)

    response = HttpResponse(
        bio.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


# -----------------------------------------------------------------------------
# Call Activity Export Definitions
# -----------------------------------------------------------------------------

CALL_EXPORT_COLUMNS = [
    ("Call ID", "id"),
    ("Direction", "direction"),
    ("Started At", "started_at"),
    ("Ended At", "ended_at"),
    ("Duration (sec)", "duration_seconds"),
    ("Duration (mm:ss)", "duration_formatted"),
    ("Caller Name", "caller_name"),
    ("Caller Username", "caller_username"),
    ("Lead Name", "lead_name"),
    ("Lead Phone", "lead_phone"),
    ("Dialed Phone", "phone_number"),
    ("Outcome", "outcome"),
    ("Selected Course", "selected_course"),
    ("Expected Admission Year", "expected_admission_year"),
    ("Has Recording", "has_recording"),
    ("Has Follow-up", "has_followup"),
    ("Follow-up Scheduled At", "followup_scheduled_at"),
    ("Follow-up Status", "followup_status"),
    ("Lead Batch", "lead_batch"),
    ("Lead Source", "lead_source"),
    ("Notes", "notes"),
]


def call_to_row(call):
    caller_name = ""
    caller_user = ""
    if call.caller:
        caller_name = call.caller.get_full_name() or call.caller.username
        caller_user = call.caller.username

    lead_name = ""
    lead_phone = ""
    lead_batch = ""
    lead_source = ""
    if call.lead:
        lead_name = call.lead.name
        lead_phone = call.lead.phone
        lead_source = call.lead.source or ""
        if call.lead.import_batch:
            lead_batch = f"{call.lead.import_batch.filename} (#{call.lead.import_batch.pk})"
        else:
            lead_batch = "Manual / Unbatched"

    has_recording = "Yes" if hasattr(call, "recording") and call.recording else "No"

    has_followup = "No"
    followup_time = ""
    followup_status = ""
    if hasattr(call, "followup") and call.followup:
        has_followup = "Yes"
        followup_time = format_dt(call.followup.scheduled_at)
        followup_status = call.followup.get_status_display() or call.followup.status

    return [
        call.pk,
        sanitize_cell(call.get_direction_display() if hasattr(call, "get_direction_display") else getattr(call, "direction", "Outgoing")),
        format_dt(call.started_at),
        format_dt(call.ended_at),
        call.duration_seconds,
        format_duration(call.duration_seconds),
        sanitize_cell(caller_name),
        sanitize_cell(caller_user),
        sanitize_cell(lead_name or "External call"),
        sanitize_cell(lead_phone),
        sanitize_cell(call.phone_number),
        sanitize_cell(call.get_outcome_display() or call.outcome or "No outcome"),
        sanitize_cell(call.selected_course_label),
        call.expected_admission_year or "",
        has_recording,
        has_followup,
        followup_time,
        sanitize_cell(followup_status),
        sanitize_cell(lead_batch),
        sanitize_cell(lead_source),
        sanitize_cell(call.notes),
    ]


def export_calls_csv(queryset):
    """Streams filtered call activity as a CSV file with formula-injection protection and UTF-8 BOM."""
    timestamp = timezone.localtime().strftime("%Y%m%d_%H%M%S")
    filename = f"call_activity_{timestamp}.csv"

    def row_generator():
        yield "\ufeff"  # UTF-8 BOM
        buffer = io.StringIO()
        writer = csv.writer(buffer)

        writer.writerow([col[0] for col in CALL_EXPORT_COLUMNS])
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)

        calls_qs = queryset.select_related(
            "lead", "lead__import_batch", "caller", "recording", "followup"
        )
        for call in calls_qs.iterator(chunk_size=1000):
            writer.writerow(call_to_row(call))
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate(0)

    response = StreamingHttpResponse(row_generator(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def export_calls_excel(queryset, filename=None):
    """Exports filtered call activity as an Excel (.xlsx) file using openpyxl."""
    if not filename:
        timestamp = timezone.localtime().strftime("%Y%m%d_%H%M%S")
        filename = f"call_activity_{timestamp}.xlsx"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Call Activity"
    ws.views.sheetView[0].showGridLines = True

    header_font = Font(name="Segoe UI", size=11, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    regular_font = Font(name="Segoe UI", size=10)
    thin_border = Border(
        left=Side(style="thin", color="E2E8F0"),
        right=Side(style="thin", color="E2E8F0"),
        top=Side(style="thin", color="E2E8F0"),
        bottom=Side(style="thin", color="E2E8F0"),
    )

    headers = [col[0] for col in CALL_EXPORT_COLUMNS]
    ws.append(headers)
    for col_num in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_num)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=False)
        cell.border = thin_border
    ws.row_dimensions[1].height = 26

    calls_qs = queryset.select_related(
        "lead", "lead__import_batch", "caller", "recording", "followup"
    )
    row_idx = 2
    for call in calls_qs.iterator(chunk_size=1000):
        row_data = call_to_row(call)
        ws.append(row_data)
        ws.row_dimensions[row_idx].height = 20
        for col_num in range(1, len(row_data) + 1):
            cell = ws.cell(row=row_idx, column=col_num)
            cell.font = regular_font
            cell.border = thin_border
            if col_num in (1, 5, 14):
                cell.alignment = Alignment(horizontal="right", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")
        row_idx += 1

    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val_str = str(cell.value or "")
            if len(val_str) > max_len:
                max_len = len(val_str)
        ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 45)

    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)

    response = HttpResponse(
        bio.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response



# -----------------------------------------------------------------------------
# Attendance Report Export Definitions
# -----------------------------------------------------------------------------

ATTENDANCE_EXPORT_COLUMNS = [
    ("Employee ID", "employee_id"),
    ("Employee Name", "employee_name"),
    ("Username", "username"),
    ("Role / Department", "role"),
    ("Primary Branch", "branch"),
    ("Date", "date"),
    ("Shift Start", "shift_start"),
    ("Shift End", "shift_end"),
    ("Gross Duration", "gross_duration"),
    ("Break Duration", "break_duration"),
    ("Net Working Hours", "net_hours"),
    ("Required Hours", "required_hours"),
    ("Attendance Status", "status"),
    ("Exception / Correction", "exception"),
    ("Notes", "notes"),
    ("Attendance Source", "attendance_source"),
]


def attendance_record_to_row(rec):
    src_val = getattr(rec, "attendance_source_label", "—") or "—"
    pc_dev = getattr(rec, "pc_device_name", "") or ""
    if pc_dev and getattr(rec, "attendance_source", "") in {"PC", "BOTH"}:
        src_val = f"{src_val} ({pc_dev})"
    return [
        rec.employee_id,
        sanitize_cell(rec.employee_name),
        sanitize_cell(rec.username),
        sanitize_cell(rec.role_display),
        sanitize_cell(f"{rec.primary_branch_name} ({rec.primary_branch_code})"),
        rec.date.strftime("%Y-%m-%d"),
        rec.first_start_formatted,
        rec.final_end_formatted,
        rec.gross_formatted,
        rec.break_formatted,
        rec.net_work_hours,
        rec.required_work_hours,
        sanitize_cell(rec.status_label),
        sanitize_cell(rec.exception_status or "-"),
        sanitize_cell(rec.notes or "-"),
        sanitize_cell(src_val),
    ]


def export_attendance_csv(records, filename="attendance_report.csv"):
    """Exports attendance records to a downloadable CSV stream with UTF-8 BOM and formula sanitization."""
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output)

    headers = [col[0] for col in ATTENDANCE_EXPORT_COLUMNS]
    writer.writerow(headers)

    for rec in records:
        writer.writerow(attendance_record_to_row(rec))

    response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def _attendance_status_style(status_code: str) -> tuple[PatternFill | None, Font | None]:
    """Returns subtle (fill, font) styling for an attendance status code."""
    styles = {
        "FULL_SHIFT": ("DCFCE7", "166534"),
        "ACTIVE_SHIFT": ("CCFBF1", "115E59"),
        "ACTIVE": ("CCFBF1", "115E59"),
        "SHORT_SHIFT": ("FEF3C7", "92400E"),
        "MISSING_CHECKOUT": ("FEE2E2", "991B1B"),
        "ABSENT": ("FEE2E2", "B91C1C"),
        "LEAVE": ("DBEAFE", "1E40AF"),
        "ON_LEAVE": ("DBEAFE", "1E40AF"),
        "HOLIDAY": ("F3E8FF", "6B21A8"),
        "WEEK_OFF": ("F1F5F9", "475569"),
    }
    colors = styles.get((status_code or "").upper())
    if not colors:
        return None, None
    bg, fg = colors
    return (
        PatternFill(start_color=bg, end_color=bg, fill_type="solid"),
        Font(name="Segoe UI", size=10, bold=True, color=fg),
    )


def _populate_attendance_records_sheet(ws, records):
    """Populates a worksheet with the standard Attendance Records daily log."""
    ws.views.sheetView[0].showGridLines = True

    header_font = Font(name="Segoe UI", size=10, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="312E81", end_color="312E81", fill_type="solid")
    regular_font = Font(name="Segoe UI", size=10, color="1E293B")
    zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    summary_font = Font(name="Segoe UI", size=10, bold=True, color="1E293B")
    summary_fill = PatternFill(start_color="EEF2FF", end_color="EEF2FF", fill_type="solid")
    thin_border = Border(
        left=Side(style="thin", color="DCE1EC"),
        right=Side(style="thin", color="DCE1EC"),
        top=Side(style="thin", color="DCE1EC"),
        bottom=Side(style="thin", color="DCE1EC"),
    )

    headers = [col[0] for col in ATTENDANCE_EXPORT_COLUMNS]
    ws.append(headers)
    for col_num in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_num)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=False)
        cell.border = thin_border
    ws.row_dimensions[1].height = 28

    row_idx = 2
    total_net_hours = 0.0
    for rec in records:
        row_data = attendance_record_to_row(rec)
        ws.append(row_data)
        ws.row_dimensions[row_idx].height = 21
        total_net_hours += rec.net_work_hours
        is_zebra = (row_idx % 2 == 1)
        status_fill, status_font = _attendance_status_style(rec.status_code)
        for col_num in range(1, len(row_data) + 1):
            cell = ws.cell(row=row_idx, column=col_num)
            cell.font = regular_font
            cell.border = thin_border
            if is_zebra:
                cell.fill = zebra_fill
            if col_num in (1, 11, 12):
                cell.alignment = Alignment(horizontal="right", vertical="center")
                if col_num in (11, 12):
                    cell.number_format = "0.00"
            elif col_num in (6, 7, 8, 9, 10):
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_num == 13:
                cell.alignment = Alignment(horizontal="center", vertical="center")
                if status_fill:
                    cell.fill = status_fill
                if status_font:
                    cell.font = status_font
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")
        row_idx += 1

    # Add Summary Row at the bottom
    summary_row = [
        "Total",
        f"{len(records)} records",
        "",
        "",
        "",
        "",
        "",
        "",
        "",
        "Net Total:",
        round(total_net_hours, 2),
        "",
        "",
        "",
        "",
        "",
    ]
    ws.append(summary_row)
    ws.row_dimensions[row_idx].height = 24
    for col_num in range(1, len(summary_row) + 1):
        cell = ws.cell(row=row_idx, column=col_num)
        cell.font = summary_font
        cell.fill = summary_fill
        cell.border = thin_border
        if col_num in (1, 10, 11):
            cell.alignment = Alignment(horizontal="right", vertical="center")
        if col_num == 11:
            cell.number_format = "0.00"

    ws.freeze_panes = "A2"
    if len(records) > 0:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{row_idx - 1}"

    # Auto-adjust column widths
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val_str = str(cell.value or "")
            if len(val_str) > max_len:
                max_len = len(val_str)
        ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 40)

    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True


def export_attendance_excel(records, filename="attendance_report.xlsx"):
    """Exports attendance records to formatted Excel (.xlsx) file."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Attendance Records"
    _populate_attendance_records_sheet(ws, records)

    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)

    response = HttpResponse(
        bio.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


# -----------------------------------------------------------------------------
# Monthly Payroll & Payment Attendance Report Exports (CSV + 3-Sheet Excel)
# -----------------------------------------------------------------------------

PAYROLL_SUMMARY_HEADERS = [
    "Emp ID",
    "Employee Name",
    "Username",
    "Role / Designation",
    "Branch",
    "Month Days",
    "Evaluated Days",
    "Full Days",
    "Half Days (4h-<8h)",
    "Short (<4h)",
    "Paid Leaves",
    "Holidays",
    "Sundays / Off",
    "Absent (LOP)",
    "Missing Out",
    "Net Hours",
    "Payable Days",
    "Unpaid / LOP Days",
    "Review Status",
    "Payroll Status",
]


def _payroll_row_to_values(row) -> list:
    payroll_label = (
        f"Paid ({row.payroll_amount:.2f})"
        if row.payroll_id and row.payroll_amount is not None
        else row.payroll_status
    )
    return [
        row.employee_id,
        sanitize_cell(row.employee_name),
        sanitize_cell(row.username),
        sanitize_cell(row.designation),
        sanitize_cell(row.primary_branch_name),
        row.month_calendar_days,
        row.evaluated_days,
        row.present_full_days,
        row.half_days,
        row.short_under_half_days,
        row.approved_leaves,
        row.holidays,
        row.week_offs,
        row.absent_days,
        row.missing_checkout_days,
        row.total_net_hours,
        row.payable_days,
        row.unpaid_days,
        sanitize_cell(row.review_status),
        sanitize_cell(payroll_label),
    ]


def export_payroll_attendance_csv(report, filename=None):
    """Exports the per-employee Monthly Payroll Attendance Summary to UTF-8 BOM CSV."""
    if not filename:
        filename = f"attendance_payroll_{report.month_key}.csv"

    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output)
    writer.writerow(PAYROLL_SUMMARY_HEADERS + ["Review Note", "Attendance Source"])

    for row in report.rows:
        src_label = getattr(row, "primary_source_label", "—")
        src_summary = getattr(row, "source_summary_display", "—")
        src_cell = f"{src_label} ({src_summary})" if src_summary and src_summary != "—" else src_label
        writer.writerow(_payroll_row_to_values(row) + [sanitize_cell(row.review_note), sanitize_cell(src_cell)])

    response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


MATRIX_CODE_STYLES = {
    "P": ("DCFCE7", "166534"),   # Full Day - Green
    "*": ("CCFBF1", "115E59"),   # Active Today - Teal
    "H": ("FEF3C7", "92400E"),   # Half Day (4h-<8h) - Amber
    "S": ("FFEDD5", "9A3412"),   # Short (<4h) - Orange
    "M": ("FEE2E2", "B91C1C"),   # Missing Checkout - Red
    "L": ("DBEAFE", "1E40AF"),   # Approved Leave - Blue
    "HO": ("F3E8FF", "6B21A8"),  # Holiday - Purple
    "W": ("F1F5F9", "475569"),   # Weekly Off / Sunday - Slate
    "A": ("FECACA", "991B1B"),   # Absent - Deep Red
    "-": ("F8FAFC", "94A3B8"),   # Future / Pre-Join / Not Started - Muted
}


def export_payroll_attendance_excel(report, filename=None):
    """
    Exports an accountant-ready 3-sheet Excel (.xlsx) workbook for employee salary payment:
      Sheet 1 (Active): 'Payment Summary' — 1 row per employee with payable/unpaid days,
                        live Excel SUM totals, and optional Base Salary -> Est. Net Pay formula.
      Sheet 2:          'Monthly Matrix'  — Employee x Day (1..31) color-coded attendance calendar.
      Sheet 3:          'Attendance Records' — Complete day-by-day shift log for audit/disputes.
    """
    if not filename:
        filename = f"attendance_payroll_{report.month_key}.xlsx"

    wb = openpyxl.Workbook()

    # Common styles
    title_font = Font(name="Segoe UI", size=14, bold=True, color="FFFFFF")
    subtitle_font = Font(name="Segoe UI", size=9.5, italic=False, color="E0E7FF")
    title_fill = PatternFill(start_color="1E1B4B", end_color="1E1B4B", fill_type="solid")
    sub_fill = PatternFill(start_color="312E81", end_color="312E81", fill_type="solid")
    header_font = Font(name="Segoe UI", size=10, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="3730A3", end_color="3730A3", fill_type="solid")
    payable_header_fill = PatternFill(start_color="065F46", end_color="065F46", fill_type="solid")
    salary_header_fill = PatternFill(start_color="92400E", end_color="92400E", fill_type="solid")

    regular_font = Font(name="Segoe UI", size=10, color="1E293B")
    bold_font = Font(name="Segoe UI", size=10, bold=True, color="0F172A")
    zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    payable_fill = PatternFill(start_color="ECFDF5", end_color="ECFDF5", fill_type="solid")
    payable_font = Font(name="Segoe UI", size=10, bold=True, color="065F46")
    unpaid_alert_fill = PatternFill(start_color="FEF2F2", end_color="FEF2F2", fill_type="solid")
    unpaid_alert_font = Font(name="Segoe UI", size=10, bold=True, color="B91C1C")
    review_warn_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    review_warn_font = Font(name="Segoe UI", size=9.5, bold=True, color="92400E")
    review_ok_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    review_ok_font = Font(name="Segoe UI", size=9.5, bold=True, color="166534")
    salary_input_fill = PatternFill(start_color="FFFBEB", end_color="FFFBEB", fill_type="solid")
    est_pay_fill = PatternFill(start_color="F0FDF4", end_color="F0FDF4", fill_type="solid")
    total_fill = PatternFill(start_color="E0E7FF", end_color="E0E7FF", fill_type="solid")
    total_font = Font(name="Segoe UI", size=10, bold=True, color="1E1B4B")
    note_font = Font(name="Segoe UI", size=9, color="475569")

    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )
    total_border = Border(
        left=Side(style="thin", color="94A3B8"),
        right=Side(style="thin", color="94A3B8"),
        top=Side(style="medium", color="312E81"),
        bottom=Side(style="double", color="312E81"),
    )

    # =========================================================================
    # SHEET 1: Payment Summary
    # =========================================================================
    ws_sum = wb.active
    ws_sum.title = "Payment Summary"
    ws_sum.views.sheetView[0].showGridLines = True

    summary_headers = PAYROLL_SUMMARY_HEADERS + [
        "Base Salary (Enter)",
        "Est. Net Pay",
        "Attendance Source",
    ]
    total_cols = len(summary_headers)
    last_col_letter = get_column_letter(total_cols)

    # Title Banner (Rows 1-2)
    ws_sum.merge_cells(f"A1:{last_col_letter}1")
    ws_sum["A1"] = sanitize_cell(f"VAANI CRM — EMPLOYEE ATTENDANCE & PAYMENT REPORT ({report.period_label.upper()})")
    ws_sum["A1"].font = title_font
    ws_sum["A1"].fill = title_fill
    ws_sum["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws_sum.row_dimensions[1].height = 30

    generated_str = timezone.localtime().strftime("%d %b %Y, %I:%M %p")
    ws_sum.merge_cells(f"A2:{last_col_letter}2")
    ws_sum["A2"] = sanitize_cell(
        f"Period: {report.start_date.strftime('%d %b %Y')} to {report.end_date.strftime('%d %b %Y')}  |  "
        f"Employees: {report.totals['employees_count']}  |  Generated: {generated_str}  |  "
        f"Payable Rule: Full + Paid Leaves + Holidays + Sundays + Half Days (0.5x for 4h-<8h)"
    )
    ws_sum["A2"].font = subtitle_font
    ws_sum["A2"].fill = sub_fill
    ws_sum["A2"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws_sum.row_dimensions[2].height = 22
    ws_sum.row_dimensions[3].height = 8

    # Header Row (Row 4)
    header_row_idx = 4
    for c_idx, title in enumerate(summary_headers, start=1):
        cell = ws_sum.cell(row=header_row_idx, column=c_idx, value=title)
        cell.font = header_font
        if c_idx == 17:
            cell.fill = payable_header_fill
        elif c_idx in (21, 22):
            cell.fill = salary_header_fill
        else:
            cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = thin_border
    ws_sum.row_dimensions[header_row_idx].height = 32

    first_data_row = 5
    cur_row = first_data_row
    for row in report.rows:
        vals = _payroll_row_to_values(row)
        # Col 21 (U): Optional manual base salary input; Col 22 (V): Live pro-rated salary formula; Col 23 (W): Attendance Source
        est_formula = f'=IF(ISNUMBER(U{cur_row}),IF(F{cur_row}>0,ROUND(U{cur_row}*Q{cur_row}/F{cur_row},2),0),"")'
        src_label = getattr(row, "primary_source_label", "—")
        src_summary = getattr(row, "source_summary_display", "—")
        src_cell = f"{src_label} ({src_summary})" if src_summary and src_summary != "—" else src_label
        full_vals = vals + [None, est_formula, sanitize_cell(src_cell)]

        is_zebra = ((cur_row - first_data_row) % 2 == 1)
        ws_sum.row_dimensions[cur_row].height = 22
        for c_idx, val in enumerate(full_vals, start=1):
            cell = ws_sum.cell(row=cur_row, column=c_idx, value=val)
            cell.font = regular_font
            cell.border = thin_border
            if is_zebra:
                cell.fill = zebra_fill

            if c_idx == 1:
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif c_idx in (2, 3, 4, 5):
                cell.alignment = Alignment(horizontal="left", vertical="center")
                if c_idx == 2:
                    cell.font = bold_font
            elif c_idx in (6, 7, 8, 9, 10, 11, 12, 13, 14, 15):
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.number_format = "0"
                if c_idx in (14, 15) and isinstance(val, (int, float)) and val > 0:
                    cell.fill = unpaid_alert_fill
                    cell.font = unpaid_alert_font
            elif c_idx == 16:
                cell.alignment = Alignment(horizontal="right", vertical="center")
                cell.number_format = "0.00"
            elif c_idx == 17:
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.number_format = "0.0"
                cell.fill = payable_fill
                cell.font = payable_font
            elif c_idx == 18:
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.number_format = "0.0"
                if isinstance(val, (int, float)) and val > 0:
                    cell.fill = unpaid_alert_fill
                    cell.font = unpaid_alert_font
            elif c_idx == 19:
                cell.alignment = Alignment(horizontal="center", vertical="center")
                if row.needs_review:
                    cell.fill = review_warn_fill
                    cell.font = review_warn_font
                else:
                    cell.fill = review_ok_fill
                    cell.font = review_ok_font
            elif c_idx == 20:
                cell.alignment = Alignment(horizontal="center", vertical="center")
                if row.payroll_id:
                    cell.fill = review_ok_fill
                    cell.font = review_ok_font
            elif c_idx == 21:
                cell.alignment = Alignment(horizontal="right", vertical="center")
                cell.fill = salary_input_fill
                cell.number_format = "#,##0.00"
            elif c_idx == 22:
                cell.alignment = Alignment(horizontal="right", vertical="center")
                cell.fill = est_pay_fill
                cell.font = payable_font
                cell.number_format = "#,##0.00"
            elif c_idx == 23:
                cell.alignment = Alignment(horizontal="center", vertical="center")

        cur_row += 1

    last_data_row = cur_row - 1
    totals_row_idx = cur_row
    ws_sum.row_dimensions[totals_row_idx].height = 25

    for c_idx in range(1, total_cols + 1):
        cell = ws_sum.cell(row=totals_row_idx, column=c_idx)
        cell.fill = total_fill
        cell.font = total_font
        cell.border = total_border
        col_let = get_column_letter(c_idx)
        if c_idx == 1:
            cell.value = "TOTAL"
            cell.alignment = Alignment(horizontal="center", vertical="center")
        elif c_idx == 2:
            cell.value = f"{len(report.rows)} Employee{'s' if len(report.rows) != 1 else ''}"
            cell.alignment = Alignment(horizontal="left", vertical="center")
        elif c_idx in (7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 21, 22) and last_data_row >= first_data_row:
            cell.value = f"=SUM({col_let}{first_data_row}:{col_let}{last_data_row})"
            if c_idx in (16, 21, 22):
                cell.alignment = Alignment(horizontal="right", vertical="center")
                cell.number_format = "#,##0.00" if c_idx in (21, 22) else "0.00"
            elif c_idx in (17, 18):
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.number_format = "0.0"
            else:
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.number_format = "0"
        else:
            cell.value = ""

    # Compact Calculation Guide below totals
    guide_row = totals_row_idx + 2
    guide_lines = [
        "Payment Calculation Guide:",
        "• Payable Days = Full Days (1.0) + Paid Leaves (1.0) + Holidays (1.0) + Sundays/Weekly Offs (1.0) + Half Days 4h–<8h (0.5). Active shifts today count as 1.0.",
        "• Unpaid / LOP Days = Absent Days (1.0) + Short <4h (1.0) + Half-Day Deduction (0.5) + Unresolved Missing Checkouts (1.0 until fixed).",
        "• Tip: Type any employee's monthly gross salary in column U ('Base Salary (Enter)') and column V ('Est. Net Pay') will automatically calculate: Base Salary × Payable Days ÷ Month Days.",
    ]
    for idx_g, line in enumerate(guide_lines):
        ws_sum.merge_cells(f"A{guide_row + idx_g}:{last_col_letter}{guide_row + idx_g}")
        c = ws_sum.cell(row=guide_row + idx_g, column=1, value=line)
        c.font = bold_font if idx_g == 0 else note_font
        c.alignment = Alignment(horizontal="left", vertical="center")

    ws_sum.freeze_panes = "D5"
    if last_data_row >= first_data_row:
        ws_sum.auto_filter.ref = f"A{header_row_idx}:{last_col_letter}{last_data_row}"

    col_widths = {
        1: 9, 2: 24, 3: 16, 4: 20, 5: 18,
        6: 11, 7: 12, 8: 10, 9: 13, 10: 11,
        11: 11, 12: 10, 13: 12, 14: 12, 15: 12,
        16: 12, 17: 13, 18: 14, 19: 14, 20: 16,
        21: 17, 22: 16, 23: 24,
    }
    for c_idx, width in col_widths.items():
        ws_sum.column_dimensions[get_column_letter(c_idx)].width = width

    ws_sum.page_setup.orientation = ws_sum.ORIENTATION_LANDSCAPE
    ws_sum.page_setup.fitToWidth = 1
    ws_sum.page_setup.fitToHeight = 0
    ws_sum.sheet_properties.pageSetUpPr.fitToPage = True

    # =========================================================================
    # SHEET 2: Monthly Matrix (Employees x Days)
    # =========================================================================
    ws_mat = wb.create_sheet(title="Monthly Matrix")
    ws_mat.views.sheetView[0].showGridLines = True

    day_dates = report.dates
    mat_total_cols = 2 + len(day_dates) + 3  # Employee, Branch, Days..., Payable, Absent, Net Hrs
    mat_last_col = get_column_letter(mat_total_cols)

    ws_mat.merge_cells(f"A1:{mat_last_col}1")
    ws_mat["A1"] = sanitize_cell(f"MONTHLY ATTENDANCE CALENDAR MATRIX — {report.period_label.upper()}")
    ws_mat["A1"].font = title_font
    ws_mat["A1"].fill = title_fill
    ws_mat["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws_mat.row_dimensions[1].height = 28

    ws_mat.merge_cells(f"A2:{mat_last_col}2")
    ws_mat["A2"] = (
        "Legend:  P = Full Day (>=8h)  |  H = Half Day (4h-<8h, 0.5d)  |  S = Short (<4h)  |  "
        "L = Paid Leave  |  HO = Holiday  |  W = Sunday/Off  |  A = Absent  |  M = Missing Out  |  * = Active"
    )
    ws_mat["A2"].font = subtitle_font
    ws_mat["A2"].fill = sub_fill
    ws_mat["A2"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws_mat.row_dimensions[2].height = 21
    ws_mat.row_dimensions[3].height = 8

    # Matrix Header Row (Row 4)
    sunday_hdr_fill = PatternFill(start_color="475569", end_color="475569", fill_type="solid")
    ws_mat.row_dimensions[4].height = 30
    fixed_headers = [(1, "Employee Name"), (2, "Branch")]
    for c_idx, text in fixed_headers:
        c = ws_mat.cell(row=4, column=c_idx, value=text)
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = thin_border

    for offset, d in enumerate(day_dates):
        c_idx = 3 + offset
        day_lbl = f"{d.day:02d}\n{d.strftime('%a')[:2]}"
        c = ws_mat.cell(row=4, column=c_idx, value=day_lbl)
        c.font = Font(name="Segoe UI", size=8.5, bold=True, color="FFFFFF")
        c.fill = sunday_hdr_fill if d.weekday() == 6 else header_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = thin_border

    tail_start = 3 + len(day_dates)
    for idx_t, lbl in enumerate(["Payable", "Absent", "Net Hrs"]):
        c = ws_mat.cell(row=4, column=tail_start + idx_t, value=lbl)
        c.font = header_font
        c.fill = payable_header_fill if idx_t == 0 else header_fill
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = thin_border

    # Matrix Employee Rows
    mat_row = 5
    for row in report.rows:
        ws_mat.row_dimensions[mat_row].height = 21
        c_name = ws_mat.cell(row=mat_row, column=1, value=sanitize_cell(row.employee_name))
        c_name.font = bold_font
        c_name.alignment = Alignment(horizontal="left", vertical="center")
        c_name.border = thin_border

        c_br = ws_mat.cell(row=mat_row, column=2, value=sanitize_cell(row.primary_branch_name))
        c_br.font = regular_font
        c_br.alignment = Alignment(horizontal="left", vertical="center")
        c_br.border = thin_border

        for offset, d in enumerate(day_dates):
            c_idx = 3 + offset
            code = row.day_codes.get(d, "-")
            c = ws_mat.cell(row=mat_row, column=c_idx, value=code)
            bg_hex, fg_hex = MATRIX_CODE_STYLES.get(code, ("FFFFFF", "1E293B"))
            c.fill = PatternFill(start_color=bg_hex, end_color=bg_hex, fill_type="solid")
            c.font = Font(name="Segoe UI", size=9, bold=(code != "-"), color=fg_hex)
            c.alignment = Alignment(horizontal="center", vertical="center")
            c.border = thin_border

        c_pay = ws_mat.cell(row=mat_row, column=tail_start, value=row.payable_days)
        c_pay.font = payable_font
        c_pay.fill = payable_fill
        c_pay.alignment = Alignment(horizontal="center", vertical="center")
        c_pay.number_format = "0.0"
        c_pay.border = thin_border

        c_abs = ws_mat.cell(row=mat_row, column=tail_start + 1, value=row.absent_days)
        c_abs.font = unpaid_alert_font if row.absent_days > 0 else regular_font
        if row.absent_days > 0:
            c_abs.fill = unpaid_alert_fill
        c_abs.alignment = Alignment(horizontal="center", vertical="center")
        c_abs.number_format = "0"
        c_abs.border = thin_border

        c_hrs = ws_mat.cell(row=mat_row, column=tail_start + 2, value=row.total_net_hours)
        c_hrs.font = regular_font
        c_hrs.alignment = Alignment(horizontal="right", vertical="center")
        c_hrs.number_format = "0.00"
        c_hrs.border = thin_border

        mat_row += 1

    ws_mat.freeze_panes = "C5"
    ws_mat.column_dimensions["A"].width = 24
    ws_mat.column_dimensions["B"].width = 16
    for offset in range(len(day_dates)):
        ws_mat.column_dimensions[get_column_letter(3 + offset)].width = 5.2
    ws_mat.column_dimensions[get_column_letter(tail_start)].width = 10
    ws_mat.column_dimensions[get_column_letter(tail_start + 1)].width = 9
    ws_mat.column_dimensions[get_column_letter(tail_start + 2)].width = 10

    ws_mat.page_setup.orientation = ws_mat.ORIENTATION_LANDSCAPE
    ws_mat.page_setup.fitToWidth = 1
    ws_mat.page_setup.fitToHeight = 0
    ws_mat.sheet_properties.pageSetUpPr.fitToPage = True

    # =========================================================================
    # SHEET 3: Attendance Records (Daily Audit Trail)
    # =========================================================================
    ws_log = wb.create_sheet(title="Attendance Records")
    _populate_attendance_records_sheet(ws_log, report.daily_records)

    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)

    response = HttpResponse(
        bio.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def export_assistant_table_excel(
    title: str,
    subtitle: str,
    headers: list[str],
    rows: list[list],
    filename: str,
    sheet_name: str = "Report",
) -> HttpResponse:
    """Exports a formatted, formula-injection-safe Excel (.xlsx) report for Vaani AI Assistant."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = (sheet_name or "Report")[:31]
    ws.views.sheetView[0].showGridLines = True

    total_cols = max(1, len(headers))
    last_col_letter = get_column_letter(total_cols)

    title_font = Font(name="Segoe UI", size=13, bold=True, color="FFFFFF")
    subtitle_font = Font(name="Segoe UI", size=9.5, color="E0E7FF")
    title_fill = PatternFill(start_color="1E1B4B", end_color="1E1B4B", fill_type="solid")
    sub_fill = PatternFill(start_color="312E81", end_color="312E81", fill_type="solid")
    header_font = Font(name="Segoe UI", size=10, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="3730A3", end_color="3730A3", fill_type="solid")
    regular_font = Font(name="Segoe UI", size=10, color="1E293B")
    zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    thin_border = Border(
        left=Side(style="thin", color="DCE1EC"),
        right=Side(style="thin", color="DCE1EC"),
        top=Side(style="thin", color="DCE1EC"),
        bottom=Side(style="thin", color="DCE1EC"),
    )

    ws.merge_cells(f"A1:{last_col_letter}1")
    ws["A1"] = sanitize_cell(title)
    ws["A1"].font = title_font
    ws["A1"].fill = title_fill
    ws["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 28

    generated_str = timezone.localtime().strftime("%d %b %Y, %I:%M %p")
    ws.merge_cells(f"A2:{last_col_letter}2")
    ws["A2"] = sanitize_cell(f"{subtitle}  |  Generated: {generated_str}  |  Records: {len(rows)}")
    ws["A2"].font = subtitle_font
    ws["A2"].fill = sub_fill
    ws["A2"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[2].height = 21
    ws.row_dimensions[3].height = 7

    header_row = 4
    for col_idx, col_title in enumerate(headers, start=1):
        cell = ws.cell(row=header_row, column=col_idx, value=sanitize_cell(col_title))
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=False)
        cell.border = thin_border
    ws.row_dimensions[header_row].height = 25

    row_idx = header_row + 1
    for r_i, raw_row in enumerate(rows):
        sanitized = [sanitize_cell(v) if isinstance(v, str) else ("" if v is None else v) for v in raw_row]
        is_zebra = (r_i % 2 == 1)
        for col_idx, val in enumerate(sanitized, start=1):
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = regular_font
            cell.border = thin_border
            if is_zebra:
                cell.fill = zebra_fill
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                cell.alignment = Alignment(horizontal="right", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[row_idx].height = 20
        row_idx += 1

    ws.freeze_panes = f"A{header_row + 1}"
    if rows:
        ws.auto_filter.ref = f"A{header_row}:{last_col_letter}{row_idx - 1}"

    for col_idx in range(1, total_cols + 1):
        col_letter = get_column_letter(col_idx)
        max_len = len(str(headers[col_idx - 1])) if col_idx <= len(headers) else 10
        for r in range(header_row + 1, row_idx):
            val_str = str(ws.cell(row=r, column=col_idx).value or "")
            if len(val_str) > max_len:
                max_len = len(val_str)
        ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 46)

    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)

    safe_name = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in (filename or "vaani_report.xlsx"))
    if not safe_name.lower().endswith(".xlsx"):
        safe_name += ".xlsx"

    response = HttpResponse(
        bio.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{safe_name}"'
    return response
