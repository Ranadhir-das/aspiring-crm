import csv
import io
import logging
from decimal import Decimal, InvalidOperation

logger = logging.getLogger(__name__)

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook

from .models import Lead, LeadAssignmentHistory, LeadImportBatch
from .utils import normalize_phone


REQUIRED_COLUMNS = {
    "phone",
}


OPTIONAL_COLUMNS = {
    "name",
    "email",
    "location",
    "college",
    "neet_status",
    "pcb_percentage",
    "preferred_intake",
    "source",
    "campaign",
    "notes",
}


def normalize_column_name(column):
    """
    Convert Excel/CSV column names into a consistent format.
    """

    if column is None:
        return ""

    key = str(column).strip().lower().replace(" ", "_").replace("-", "_").strip(".:")
    alias_map = {
        "mobile": "phone",
        "mobile_number": "phone",
        "mobile_no": "phone",
        "phone_number": "phone",
        "phone_no": "phone",
        "contact": "phone",
        "contact_no": "phone",
        "contact_number": "phone",
        "telephone": "phone",
        "telephone_no": "phone",
        "telephone_number": "phone",
        "tel": "phone",
        "tel_no": "phone",
        "tel_number": "phone",
        "landline": "phone",
        "landline_no": "phone",
        "landline_number": "phone",
        "whatsapp": "phone",
        "whatsapp_no": "phone",
        "whatsapp_number": "phone",
        "full_name": "name",
        "student_name": "name",
        "candidate_name": "name",
        "lead_name": "name",
        "company": "name",
        "company_name": "name",
        "business_name": "name",
        "organization": "name",
        "organisation": "name",
        "client_name": "name",
        "agency": "name",
        "agency_name": "name",
    }
    return alias_map.get(key, key)


def read_csv_file(file):
    """
    Read a CSV file and return rows as dictionaries.
    """

    content = file.read()

    if isinstance(content, bytes):
        try:
            content = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            content = content.decode("latin-1")

    reader = csv.DictReader(io.StringIO(content))

    headers = [
        normalize_column_name(header)
        for header in reader.fieldnames or []
    ]

    rows = []

    for row in reader:
        normalized_row = {}

        for key, value in row.items():
            if key is None:
                continue
            normalized_key = normalize_column_name(key)
            if not normalized_key:
                continue

            val_str = value.strip() if isinstance(value, str) else ("" if value is None else str(value).strip())
            # Do not overwrite an already-populated aliased field (e.g. Phone) with a blank secondary column (e.g. Landline)
            if normalized_key in normalized_row and normalized_row[normalized_key] and not val_str:
                continue
            normalized_row[normalized_key] = val_str

        # Skip completely empty lines (e.g. trailing blank CSV rows)
        if not any(v for v in normalized_row.values()):
            continue

        rows.append(normalized_row)

    return headers, rows


def read_xlsx_file(file):
    """
    Read an XLSX file and return rows as dictionaries.
    """

    workbook = load_workbook(
        filename=file,
        read_only=True,
        data_only=True,
    )
    try:
        worksheet = workbook.active

        rows_data = list(
            worksheet.iter_rows(values_only=True)
        )
    finally:
        workbook.close()

    if not rows_data:
        return [], []

    headers = [
        normalize_column_name(header)
        for header in rows_data[0]
    ]

    rows = []

    for row in rows_data[1:]:
        normalized_row = {}

        for index, value in enumerate(row):
            if index >= len(headers):
                continue

            header = headers[index]

            if header:
                if isinstance(value, float) and value.is_integer():
                    val_str = str(int(value))
                elif value is not None:
                    val_str = str(value).strip()
                else:
                    val_str = ""
                if header in normalized_row and normalized_row[header] and not val_str:
                    continue
                normalized_row[header] = val_str

        if not any(v for v in normalized_row.values()):
            continue

        rows.append(normalized_row)

    return headers, rows


def read_import_file(file):
    """
    Read CSV or XLSX file based on its extension.
    """

    filename = getattr(file, "name", "").lower()

    if filename.endswith(".csv"):
        return read_csv_file(file)

    if filename.endswith(".xlsx"):
        return read_xlsx_file(file)

    raise ValueError(
        "Unsupported file format. Please upload a CSV or XLSX file."
    )


def validate_columns(headers):
    """
    Validate required and unknown columns.
    """

    header_set = set(headers)

    missing_columns = REQUIRED_COLUMNS - header_set

    unknown_columns = (
        header_set
        - REQUIRED_COLUMNS
        - OPTIONAL_COLUMNS
    )

    return {
        "valid": not missing_columns,
        "missing_columns": sorted(missing_columns),
        "unknown_columns": sorted(unknown_columns),
    }


def validate_row(row, row_number):
    """
    Validate one imported lead row.
    Supports Indian mobile, Indian landline, Indian toll-free, and Bangladesh mobile numbers.
    """

    errors = []
    warnings = []

    name = str(row.get("name", "")).strip() if row.get("name") is not None else ""
    phone = str(row.get("phone", "")).strip() if row.get("phone") is not None else ""

    # Name is optional, blank lead names are permitted.

    if not phone:
        errors.append("Phone is required.")

    normalized_phone = ""
    phone_type = ""
    if phone:
        from .phone_normalization import classify_phone_type, normalize_phone_number
        norm, reason = normalize_phone_number(phone)
        if norm is not None:
            normalized_phone = norm
            phone_type = classify_phone_type(norm)
        else:
            errors.append(f"Phone number is invalid: {reason}")

    email = str(row.get("email", "")).strip()

    if email and "@" not in email:
        warnings.append(
            "Email format may be invalid."
        )

    # Validate PCB percentage if supplied.
    pcb_percentage = row.get("pcb_percentage")

    if pcb_percentage not in (None, ""):
        try:
            percentage = Decimal(
                str(pcb_percentage).strip()
            )

            if percentage < 0 or percentage > 100:
                errors.append(
                    "PCB percentage must be between 0 and 100."
                )

        except (InvalidOperation, ValueError):
            errors.append(
                "PCB percentage must be a valid number."
            )

    return {
        "row_number": row_number,
        "errors": errors,
        "warnings": warnings,
        "normalized_phone": normalized_phone,
        "phone_type": phone_type,
    }


def get_existing_phone_map(candidate_phones=None, organization=None):
    """
    Load existing lead phone numbers scoped to the active organization.
    When `candidate_phones` is supplied, uses an indexed `phone_identity__in` query
    instead of scanning the entire Lead table.

    Returns:
        dict[str, Lead]
    """
    from apps.calls.phone import phone_identity as _compute_phone_identity
    from apps.tenants.context import get_current_organization

    org = organization or get_current_organization()
    qs = Lead.objects.filter(organization=org) if org is not None else Lead.objects.all()

    if candidate_phones is not None:
        identities = {_compute_phone_identity(p) for p in candidate_phones if p}
        identities.discard("")
        if not identities:
            return {}
        qs = qs.filter(phone_identity__in=identities)

    phone_map = {}

    for lead in (
        qs.select_related("assigned_caller")
        .only(
            "id",
            "name",
            "phone",
            "phone_identity",
            "status",
            "assigned_caller__id",
            "assigned_caller__username",
            "assigned_caller__first_name",
            "assigned_caller__last_name",
        )
        .iterator()
    ):
        if not lead.phone:
            continue

        raw_phone = str(lead.phone).strip()
        phone_map[raw_phone] = lead
        digits = normalize_phone(raw_phone)
        if digits:
            phone_map[digits] = lead
        if lead.phone_identity:
            phone_map.setdefault(lead.phone_identity, lead)

        from .phone_normalization import get_phone_lookup_variants
        for v in get_phone_lookup_variants(raw_phone):
            phone_map.setdefault(v, lead)
            v_digits = normalize_phone(v)
            if v_digits:
                phone_map.setdefault(v_digits, lead)

    return phone_map


VALID_DUPLICATE_POLICIES = (
    "import_all",
    "confirm_assign_duplicate",
    "assign_new_only",
    "reject",
)


def normalize_duplicate_policy(policy):
    """Normalize a duplicate resolution policy token.

    Supported values:
      - 'import_all' (default for programmatic calls when unspecified)
      - 'confirm_assign_duplicate' (explicit user confirmation to import & assign duplicates + new leads)
      - 'assign_new_only' (import & assign only new/unique leads; skip all duplicate phone numbers)
      - 'reject' (cancel/reject the import batch when duplicates are present)
    """
    if not policy:
        return None
    val = str(policy).strip().lower()
    alias_map = {
        "all": "import_all",
        "import_all": "import_all",
        "confirm": "confirm_assign_duplicate",
        "confirm_duplicate": "confirm_assign_duplicate",
        "confirm_assign_duplicate": "confirm_assign_duplicate",
        "assign_duplicate": "confirm_assign_duplicate",
        "new_only": "assign_new_only",
        "assign_new": "assign_new_only",
        "assign_new_only": "assign_new_only",
        "skip_duplicates": "assign_new_only",
        "reject": "reject",
        "cancel": "reject",
        "reject_batch": "reject",
    }
    return alias_map.get(val)


def check_duplicate_from_map(phone, phone_map):
    """
    Check for a duplicate using an in-memory phone map.
    Matches exact normalized phone as well as standard Indian (91, 0) and Bangladesh (880, 88, 0) prefixes.
    """

    if not phone:
        return None

    str_phone = str(phone).strip()
    if str_phone in phone_map:
        return phone_map[str_phone]

    from .phone_normalization import get_phone_lookup_variants
    variants = get_phone_lookup_variants(str_phone)
    for v in variants:
        if v in phone_map:
            return phone_map[v]
        v_digits = normalize_phone(v)
        if v_digits and v_digits in phone_map:
            return phone_map[v_digits]

    normalized = normalize_phone(phone)

    if not normalized:
        return None

    if normalized in phone_map:
        return phone_map[normalized]

    # Indian mobile & landline formats (10 digits national, 11 digits with 0, 12 digits with 91)
    from .phone_normalization import (
        _is_bangladesh_mobile_10,
        _is_indian_landline_10,
        _is_indian_landline_10_with_cc,
    )
    if len(normalized) == 10 and (normalized[0] in "6789" or _is_indian_landline_10(normalized)):
        match = (
            phone_map.get(f"91{normalized}")
            or phone_map.get(f"+91{normalized}")
            or phone_map.get(f"0{normalized}")
        )
        if match:
            return match
    elif len(normalized) == 12 and normalized.startswith("91") and (
        normalized[2] in "6789" or _is_indian_landline_10_with_cc(normalized[2:])
    ):
        nat10 = normalized[2:]
        match = phone_map.get(nat10) or phone_map.get(f"0{nat10}") or phone_map.get(f"+91{nat10}")
        if match:
            return match
    elif len(normalized) == 11 and normalized.startswith("0") and (
        normalized[1] in "6789" or _is_indian_landline_10(normalized[1:])
    ):
        nat10 = normalized[1:]
        match = phone_map.get(nat10) or phone_map.get(f"91{nat10}") or phone_map.get(f"+91{nat10}")
        if match:
            return match

    # Bangladesh formats (13, 12, 11, or 10 digits starting with BD mobile prefixes)
    if len(normalized) == 13 and normalized.startswith("8801"):
        national_11 = normalized[2:]  # 01XXXXXXXXX
        national_10 = normalized[3:]  # 1XXXXXXXXX
        code_88_12 = f"88{national_10}"
        return (
            phone_map.get(national_11)
            or phone_map.get(national_10)
            or phone_map.get(code_88_12)
        )
    elif len(normalized) == 12 and normalized.startswith("881"):
        national_10 = normalized[2:]  # 1XXXXXXXXX
        full_13 = f"880{national_10}"
        national_11 = f"0{national_10}"
        return (
            phone_map.get(full_13)
            or phone_map.get(national_11)
            or phone_map.get(national_10)
        )
    elif len(normalized) == 11 and normalized.startswith("0") and _is_bangladesh_mobile_10(normalized[1:]):
        national_10 = normalized[1:]  # 1XXXXXXXXX
        full_13 = f"88{normalized}"
        code_88_12 = f"88{national_10}"
        return (
            phone_map.get(full_13)
            or phone_map.get(national_10)
            or phone_map.get(code_88_12)
        )
    elif len(normalized) == 10 and _is_bangladesh_mobile_10(normalized):
        full_13 = f"880{normalized}"
        national_11 = f"0{normalized}"
        code_88_12 = f"88{normalized}"
        return (
            phone_map.get(full_13)
            or phone_map.get(national_11)
            or phone_map.get(code_88_12)
        )

    return None


def prepare_pcb_percentage(value):
    """
    Convert PCB percentage into a Decimal or None.

    Validation is performed separately by validate_row().
    """

    if value in (None, ""):
        return None

    return Decimal(str(value).strip())


def preview_import(file):
    """
    Read and validate an import file without creating leads.
    """

    headers, rows = read_import_file(file)

    column_result = validate_columns(headers)

    if not column_result["valid"]:
        return {
            "success": False,
            "columns": column_result,
            "total_rows": len(rows),
            "rows": [],
        }

    preview_rows = []

    valid_count = 0
    landline_count = 0
    warning_count = 0
    duplicate_count = 0
    error_count = 0

    # Load existing database phones only once.
    existing_phone_map = get_existing_phone_map()

    # Track duplicate phones inside the uploaded file itself.
    seen_phones = set()

    for index, row in enumerate(rows, start=2):

        validation = validate_row(row, index)

        duplicate = None

        if not validation["errors"]:

            normalized_phone = validation["normalized_phone"]

            # Check duplicates already stored in database.
            duplicate = check_duplicate_from_map(
                normalized_phone,
                existing_phone_map,
            )

            # Check duplicates within the same uploaded file.
            if (
                not duplicate
                and normalized_phone in seen_phones
            ):
                validation["warnings"].append(
                    "Duplicate phone number in uploaded file."
                )

                duplicate = True

            if normalized_phone:
                seen_phones.add(normalized_phone)
                from .phone_normalization import get_phone_lookup_variants
                for v in get_phone_lookup_variants(normalized_phone):
                    seen_phones.add(v)
                    v_digits = normalize_phone(v)
                    if v_digits:
                        seen_phones.add(v_digits)
                    existing_phone_map[v] = True
                    if v_digits:
                        existing_phone_map[v_digits] = True

        if duplicate:
            duplicate_count += 1

            if isinstance(duplicate, Lead):
                caller_disp = (
                    (duplicate.assigned_caller.get_full_name() or duplicate.assigned_caller.username)
                    if getattr(duplicate, "assigned_caller", None)
                    else "Unassigned"
                )
                validation["warnings"].append(
                    f"Duplicate lead already exists: "
                    f"{duplicate.name or 'Unnamed'} ({duplicate.phone}) · Caller: {caller_disp}"
                )

        if validation["errors"]:
            error_count += 1
        else:
            valid_count += 1
            if validation.get("phone_type") == "indian_landline":
                landline_count += 1

        if validation["warnings"]:
            warning_count += 1

        dup_info = None
        if duplicate:
            if isinstance(duplicate, Lead):
                caller_disp = (
                    (duplicate.assigned_caller.get_full_name() or duplicate.assigned_caller.username)
                    if getattr(duplicate, "assigned_caller", None)
                    else "Unassigned"
                )
                dup_info = {
                    "type": "crm",
                    "reason": "Already exists in CRM",
                    "existing_lead_id": duplicate.id,
                    "existing_name": duplicate.name or "Unnamed Lead",
                    "existing_phone": duplicate.phone,
                    "existing_status": duplicate.get_status_display() if hasattr(duplicate, "get_status_display") else duplicate.status,
                    "existing_caller": caller_disp,
                }
            else:
                dup_info = {
                    "type": "file",
                    "reason": "Duplicate phone number in uploaded file",
                    "existing_lead_id": None,
                    "existing_name": row.get("name") or "Earlier row in file",
                    "existing_phone": validation["normalized_phone"] or row.get("phone", ""),
                    "existing_status": "In-Batch",
                    "existing_caller": "Current Upload",
                }

        preview_rows.append({
            "row_number": index,
            "data": row,
            "errors": validation["errors"],
            "warnings": validation["warnings"],
            "duplicate": bool(duplicate),
            "duplicate_info": dup_info,
            "normalized_phone": validation["normalized_phone"],
            "phone_type": validation.get("phone_type", ""),
        })

    new_unique_count = max(0, valid_count - duplicate_count)
    duplicate_rows = [r for r in preview_rows if r.get("duplicate")]

    return {
        "success": True,
        "columns": column_result,
        "total_rows": len(rows),
        "valid_count": valid_count,
        "landline_count": landline_count,
        "new_unique_count": new_unique_count,
        "warning_count": warning_count,
        "duplicate_count": duplicate_count,
        "duplicate_rows": duplicate_rows,
        "error_count": error_count,
        "rows": preview_rows,
    }


def commit_import(
    file,
    imported_by,
    assigned_caller=None,
    *,
    preferred_course=None,
    preferred_course_custom="",
    duplicate_policy=None,
):
    """
    Import valid leads into the database from a CSV or XLSX file.

    Supports duplicate_policy:
      - None / 'import_all' / 'confirm_assign_duplicate': import both new & duplicate leads.
      - 'assign_new_only': skip duplicate rows (both CRM duplicates and in-file duplicates)
        and import/assign only unique new leads.
      - 'reject': cancel import and create 0 leads.

    Returns a summary of the import.
    """

    from .courses import validate_course
    preferred_course, preferred_course_custom = validate_course(
        preferred_course, preferred_course_custom, required=False)

    policy = normalize_duplicate_policy(duplicate_policy) or "import_all"
    if policy == "reject":
        return {
            "success": False,
            "rejected": True,
            "duplicate_policy": "reject",
            "batch_id": None,
            "filename": getattr(file, "name", "leads.csv"),
            "total_rows": 0,
            "created_count": 0,
            "duplicate_count": 0,
            "skipped_duplicate_count": 0,
            "warning_count": 0,
            "skipped_count": 0,
        }

    headers, rows = read_import_file(file)

    column_result = validate_columns(headers)

    if not column_result["valid"]:
        raise ValueError(
            f"Missing required columns: "
            f"{', '.join(column_result['missing_columns'])}"
        )

    created_ids = []
    created_count = 0
    duplicate_count = 0
    skipped_duplicate_count = 0
    warning_count = 0
    skipped_count = 0

    with transaction.atomic():

        # Load existing database phones only once.
        existing_phone_map = get_existing_phone_map()

        # Track phones from the current upload.
        seen_phones = set()
        staged_lead_models = []

        for index, row in enumerate(rows, start=2):

            validation = validate_row(row, index)

            if validation["errors"]:
                skipped_count += 1
                continue

            if validation["warnings"]:
                warning_count += 1

            normalized_phone = validation["normalized_phone"]

            # Check existing database leads or duplicate within the uploaded file.
            duplicate = check_duplicate_from_map(
                normalized_phone,
                existing_phone_map,
            )
            is_dup = bool(duplicate or (normalized_phone and normalized_phone in seen_phones))

            if is_dup:
                duplicate_count += 1

            if normalized_phone:
                seen_phones.add(normalized_phone)
                from .phone_normalization import get_phone_lookup_variants
                for v in get_phone_lookup_variants(normalized_phone):
                    seen_phones.add(v)
                    v_digits = normalize_phone(v)
                    if v_digits:
                        seen_phones.add(v_digits)
                    existing_phone_map[v] = True
                    if v_digits:
                        existing_phone_map[v_digits] = True

            if is_dup and policy == "assign_new_only":
                skipped_duplicate_count += 1
                continue

            pcb_percentage = prepare_pcb_percentage(
                row.get("pcb_percentage")
            )

            staged_lead_models.append({
                "row": row,
                "normalized_phone": normalized_phone,
                "pcb_percentage": pcb_percentage,
            })

        if assigned_caller:
            User = get_user_model()
            from apps.accounts.capabilities import is_caller_capable
            if not isinstance(assigned_caller, User) or not is_caller_capable(assigned_caller):
                raise ValueError("Selected user is not an active caller.")

        if not staged_lead_models and policy == "assign_new_only":
            return {
                "success": True,
                "no_new_leads": True,
                "duplicate_policy": policy,
                "batch_id": None,
                "filename": getattr(file, "name", "leads.csv"),
                "total_rows": len(rows),
                "created_count": 0,
                "duplicate_count": duplicate_count,
                "skipped_duplicate_count": skipped_duplicate_count,
                "warning_count": warning_count,
                "skipped_count": skipped_count,
            }

        if not staged_lead_models and skipped_count > 0:
            return {
                "success": False,
                "no_valid_leads": True,
                "duplicate_policy": policy,
                "batch_id": None,
                "filename": getattr(file, "name", "leads.csv"),
                "total_rows": len(rows),
                "created_count": 0,
                "duplicate_count": duplicate_count,
                "skipped_duplicate_count": skipped_duplicate_count,
                "warning_count": warning_count,
                "skipped_count": skipped_count,
            }

        batch = LeadImportBatch.objects.create(
            filename=file.name,
            imported_by=imported_by,
            total_rows=len(rows),
        )

        for item in staged_lead_models:
            row = item["row"]
            raw_phone = str(row.get("phone", "")).strip() if row.get("phone") is not None else ""
            canonical_phone = item.get("normalized_phone") or raw_phone
            lead = Lead(
                import_batch=batch,
                preferred_course=preferred_course,
                preferred_course_custom=preferred_course_custom,
                name=str(row.get("name", "")).strip() if row.get("name") is not None else "",
                phone=canonical_phone,
                email=str(row.get("email", "")).strip() if row.get("email") is not None else "",
                location=str(row.get("location", "")).strip() if row.get("location") is not None else "",
                college=str(row.get("college", "")).strip() if row.get("college") is not None else "",
                neet_status=str(row.get("neet_status", "")).strip() if row.get("neet_status") is not None else "",
                pcb_percentage=item["pcb_percentage"],
                preferred_intake=str(row.get("preferred_intake", "")).strip() if row.get("preferred_intake") is not None else "",
                source=str(row.get("source", "")).strip() if row.get("source") is not None else "",
                campaign=str(row.get("campaign", "")).strip() if row.get("campaign") is not None else "",
                notes=str(row.get("notes", "")).strip() if row.get("notes") is not None else "",
            )
            lead._changed_by = imported_by
            lead.save()

            created_ids.append(lead.pk)
            created_count += 1

        if assigned_caller and created_ids:
            bulk_assign_leads(created_ids, assigned_caller, imported_by,
                              reason=f'Assigned during import {batch.pk}',
                              notify=True)

        batch.created_count = created_count
        batch.duplicate_count = duplicate_count
        batch.warning_count = warning_count

        batch.save(
            update_fields=[
                "created_count",
                "duplicate_count",
                "warning_count",
            ]
        )

    return {
        "success": True,
        "duplicate_policy": policy,
        "batch_id": batch.id,
        "filename": file.name,
        "total_rows": len(rows),
        "created_count": created_count,
        "duplicate_count": duplicate_count,
        "skipped_duplicate_count": skipped_duplicate_count,
        "warning_count": warning_count,
        "skipped_count": skipped_count,
    }


def bulk_assign_leads(
    lead_ids,
    new_caller,
    assigned_by,
    reassign=False,
    reason="",
    notify=True,
):
    """
    Assign multiple leads to a caller.

    If reassign=False:
        Already assigned leads are skipped.

    If reassign=True:
        Already assigned leads are reassigned.

    Returns a summary of the operation.
    """

    User = get_user_model()
    from apps.accounts.capabilities import is_caller_capable
    if not isinstance(new_caller, User) or not is_caller_capable(new_caller):
        raise ValueError(
            "Selected user is not a caller."
        )

    if not lead_ids:
        raise ValueError(
            "No leads were selected."
        )

    assigned_count = 0
    skipped_count = 0
    reassigned_count = 0
    assigned_leads = []
    reassigned_from_callers = set()

    with transaction.atomic():

        leads = (
            Lead.objects
            .select_for_update()
            .filter(id__in=lead_ids)
        )

        from .apostille_leads import is_apostille_caller
        if leads.filter(service_type__code='APOSTILLE').exists() and not is_apostille_caller(new_caller):
            raise ValueError('Select an active Apostille caller.')

        for lead in leads:

            previous_caller = lead.assigned_caller

            # Already assigned and reassignment is disabled.
            if previous_caller and not reassign:
                skipped_count += 1
                continue

            # Already assigned to the same caller.
            if previous_caller == new_caller:
                skipped_count += 1
                continue

            lead.assigned_caller = new_caller
            lead.assigned_at = timezone.now()

            lead.save(
                update_fields=[
                    "assigned_caller",
                    "assigned_at",
                    "updated_at",
                ]
            )

            LeadAssignmentHistory.objects.create(
                lead=lead,
                previous_caller=previous_caller,
                new_caller=new_caller,
                assigned_by=assigned_by,
                reason=reason,
            )

            if previous_caller:
                reassigned_count += 1
                reassigned_from_callers.add(previous_caller)
            else:
                assigned_count += 1

            assigned_leads.append(lead)

        if notify and assigned_leads:
            assigned_lead_ids = [l.pk for l in assigned_leads]
            caller_pk = new_caller.pk
            print(f"[Push Assignment] on_commit registered for caller_id={caller_pk} count={len(assigned_lead_ids)}")
            logger.info("[Push Assignment] on_commit registered for caller_id=%s count=%s", caller_pk, len(assigned_lead_ids))

            def _on_commit_notify():
                print(f"[Push Assignment] on_commit executing for caller_id={caller_pk}")
                logger.info("[Push Assignment] on_commit executing for caller_id=%s", caller_pk)
                try:
                    from apps.accounts.push_notifications import notify_caller_about_assigned_leads
                    notify_caller_about_assigned_leads(caller_pk, assigned_lead_ids)
                except Exception as exc:
                    print(f"[Push Assignment] unexpected exception: {exc}")
                    logger.exception("[Push Assignment] unexpected exception: %s", exc)

            transaction.on_commit(_on_commit_notify)

        from .workload import evaluate_caller_workload
        if assigned_leads:
            evaluate_caller_workload(new_caller)
        for prev_c in reassigned_from_callers:
            evaluate_caller_workload(prev_c)

    return {
        "success": True,
        "total_selected": len(lead_ids),
        "assigned_count": assigned_count,
        "reassigned_count": reassigned_count,
        "skipped_count": skipped_count,
    }


def generate_paste_batch_name(preferred_course, preferred_course_custom=""):
    from .courses import course_label
    import zoneinfo
    kolkata_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
    now = timezone.now().astimezone(kolkata_tz)
    label = course_label(preferred_course, preferred_course_custom) or "General"
    base_name = f"{label} - {now.strftime('%Y-%m-%d %H:%M:%S')}"
    batch_name = base_name
    counter = 1
    while LeadImportBatch.objects.filter(filename=batch_name).exists():
        batch_name = f"{base_name} ({counter})"
        counter += 1
    return batch_name


def preview_paste_import(pasted_text):
    """
    Analyze pasted multiline phone numbers for duplicates and invalid lines
    WITHOUT writing any leads or batches to the database.
    """
    from .phone_normalization import parse_pasted_phone_numbers, get_phone_lookup_variants

    parsed = parse_pasted_phone_numbers(pasted_text)
    valid_numbers = parsed["valid_numbers"]
    invalid_entries = parsed["invalid_entries"]
    submitted_count = parsed["total_submitted"]

    existing_phone_map = get_existing_phone_map()
    seen_in_paste = set()
    new_numbers = []
    duplicate_entries = []

    for index, phone in enumerate(valid_numbers, start=1):
        is_dup = False
        if phone in seen_in_paste:
            is_dup = True
            duplicate_entries.append({
                "row_number": index,
                "phone": phone,
                "type": "paste",
                "reason": "Duplicate within pasted list",
                "existing_lead_id": None,
                "existing_name": "Earlier line in pasted list",
                "existing_status": "In-Batch",
                "existing_caller": "Current Paste",
            })
        else:
            existing_lead = check_duplicate_from_map(phone, existing_phone_map)
            if existing_lead:
                is_dup = True
                if isinstance(existing_lead, Lead):
                    caller_disp = (
                        (existing_lead.assigned_caller.get_full_name() or existing_lead.assigned_caller.username)
                        if getattr(existing_lead, "assigned_caller", None)
                        else "Unassigned"
                    )
                    duplicate_entries.append({
                        "row_number": index,
                        "phone": phone,
                        "type": "crm",
                        "reason": "Already exists in CRM",
                        "existing_lead_id": existing_lead.id,
                        "existing_name": existing_lead.name or "Unnamed Lead",
                        "existing_status": existing_lead.get_status_display() if hasattr(existing_lead, "get_status_display") else existing_lead.status,
                        "existing_caller": caller_disp,
                    })
                else:
                    duplicate_entries.append({
                        "row_number": index,
                        "phone": phone,
                        "type": "paste",
                        "reason": "Duplicate within pasted list",
                        "existing_lead_id": None,
                        "existing_name": "Earlier line in pasted list",
                        "existing_status": "In-Batch",
                        "existing_caller": "Current Paste",
                    })

        if not is_dup:
            new_numbers.append(phone)

        seen_in_paste.add(phone)
        existing_phone_map[phone] = True
        for v in get_phone_lookup_variants(phone):
            existing_phone_map[v] = True
            v_digits = normalize_phone(v)
            if v_digits:
                existing_phone_map[v_digits] = True

    return {
        "success": len(valid_numbers) > 0,
        "submitted_count": submitted_count,
        "valid_count": len(valid_numbers),
        "new_unique_count": len(new_numbers),
        "duplicate_count": len(duplicate_entries),
        "skipped_count": len(invalid_entries),
        "duplicate_entries": duplicate_entries,
        "invalid_entries": invalid_entries,
        "valid_numbers": valid_numbers,
        "new_numbers": new_numbers,
    }


def commit_paste_import(
    pasted_text,
    imported_by,
    assigned_caller=None,
    *,
    preferred_course=None,
    preferred_course_custom="",
    idempotency_key=None,
    batch_name=None,
    duplicate_policy=None,
):
    """
    Import leads from multiline pasted phone numbers.

    Supports duplicate_policy:
      - None / 'import_all' / 'confirm_assign_duplicate': import both new & duplicate numbers.
      - 'assign_new_only': skip duplicate phone numbers (both CRM duplicates and in-paste duplicates)
        and import/assign only unique new phone numbers.
      - 'reject': cancel import and create 0 leads.
    """
    from django.core.cache import cache
    from .courses import course_label, validate_course
    from .phone_normalization import parse_pasted_phone_numbers

    import hashlib
    user_id = getattr(imported_by, 'pk', None) or 'anon'
    policy = normalize_duplicate_policy(duplicate_policy) or "import_all"
    cache_key = f"paste_import:idempotency:{user_id}:{idempotency_key}" if idempotency_key else None
    payload_hash = None
    custom_batch_name = str(batch_name).strip() if batch_name is not None else ""

    if idempotency_key:
        caller_id = getattr(assigned_caller, 'pk', '') if assigned_caller else ''
        payload_signature = f"{str(pasted_text).strip()}|{preferred_course}|{preferred_course_custom}|{caller_id}|{custom_batch_name}|{policy}"
        payload_hash = hashlib.sha256(payload_signature.encode('utf-8')).hexdigest()

        cached_entry = cache.get(cache_key)
        if cached_entry is not None:
            if isinstance(cached_entry, dict) and 'payload_hash' in cached_entry:
                if cached_entry['payload_hash'] != payload_hash:
                    raise ValueError("Idempotency key reused with different request payload.")
                logger.info("Idempotency hit for user=%s key=%s", user_id, idempotency_key)
                return cached_entry['result']
            logger.info("Idempotency hit for user=%s key=%s", user_id, idempotency_key)
            return cached_entry

    User = get_user_model()
    if assigned_caller:
        from apps.accounts.capabilities import is_caller_capable
        if not isinstance(assigned_caller, User) or not is_caller_capable(assigned_caller):
            raise ValueError("Selected user is not an active caller.")

    preferred_course, preferred_course_custom = validate_course(
        preferred_course, preferred_course_custom, required=True
    )
    label = course_label(preferred_course, preferred_course_custom)

    if policy == "reject":
        parsed = parse_pasted_phone_numbers(pasted_text)
        return {
            "success": False,
            "rejected": True,
            "duplicate_policy": "reject",
            "batch_id": None,
            "batch_name": None,
            "course_label": label,
            "submitted_count": parsed["total_submitted"],
            "created_count": 0,
            "duplicate_count": 0,
            "skipped_duplicate_count": 0,
            "skipped_count": len(parsed["invalid_entries"]),
            "invalid_entries": parsed["invalid_entries"],
            "duplicate_entries": [],
            "created_ids": [],
        }

    parsed = parse_pasted_phone_numbers(pasted_text)
    valid_numbers = parsed["valid_numbers"]
    invalid_entries = parsed["invalid_entries"]
    submitted_count = parsed["total_submitted"]

    if not valid_numbers:
        return {
            "success": False,
            "duplicate_policy": policy,
            "batch_id": None,
            "batch_name": None,
            "course_label": label,
            "submitted_count": submitted_count,
            "created_count": 0,
            "duplicate_count": 0,
            "skipped_duplicate_count": 0,
            "skipped_count": len(invalid_entries),
            "invalid_entries": invalid_entries,
            "duplicate_entries": [],
            "created_ids": [],
        }

    existing_phone_map = get_existing_phone_map()
    seen_in_paste = set()
    leads_to_create = []
    duplicate_entries = []
    skipped_duplicate_count = 0

    for phone in valid_numbers:
        is_dup = False
        if phone in seen_in_paste:
            is_dup = True
            duplicate_entries.append({
                "phone": phone,
                "reason": "Duplicate within pasted list",
                "existing_name": "Earlier line in pasted list",
                "existing_caller": "Current Paste",
                "existing_status": "In-Batch",
            })
        else:
            existing_lead = check_duplicate_from_map(phone, existing_phone_map)
            if existing_lead:
                is_dup = True
                if isinstance(existing_lead, Lead):
                    caller_disp = (
                        (existing_lead.assigned_caller.get_full_name() or existing_lead.assigned_caller.username)
                        if getattr(existing_lead, "assigned_caller", None)
                        else "Unassigned"
                    )
                    duplicate_entries.append({
                        "phone": phone,
                        "reason": "Already exists in CRM",
                        "existing_lead_id": existing_lead.id,
                        "existing_name": existing_lead.name or "Unnamed Lead",
                        "existing_caller": caller_disp,
                        "existing_status": existing_lead.get_status_display() if hasattr(existing_lead, "get_status_display") else existing_lead.status,
                    })
                else:
                    duplicate_entries.append({
                        "phone": phone,
                        "reason": "Duplicate within pasted list",
                        "existing_name": "Earlier line in pasted list",
                        "existing_caller": "Current Paste",
                        "existing_status": "In-Batch",
                    })

        seen_in_paste.add(phone)
        existing_phone_map[phone] = True
        from .phone_normalization import get_phone_lookup_variants
        for v in get_phone_lookup_variants(phone):
            existing_phone_map[v] = True
            v_digits = normalize_phone(v)
            if v_digits:
                existing_phone_map[v_digits] = True

        if is_dup and policy == "assign_new_only":
            skipped_duplicate_count += 1
            continue

        leads_to_create.append(phone)

    if not leads_to_create:
        result = {
            "success": True,
            "no_new_leads": policy == "assign_new_only",
            "duplicate_policy": policy,
            "batch_id": None,
            "batch_name": None,
            "course_label": label,
            "submitted_count": submitted_count,
            "created_count": 0,
            "duplicate_count": len(duplicate_entries),
            "skipped_duplicate_count": skipped_duplicate_count,
            "skipped_count": len(invalid_entries),
            "duplicate_entries": duplicate_entries,
            "invalid_entries": invalid_entries,
            "created_ids": [],
        }
        if idempotency_key and cache_key:
            cache.set(cache_key, {'payload_hash': payload_hash, 'result': result}, timeout=86400)
        return result

    if custom_batch_name:
        final_batch_name = custom_batch_name
    else:
        final_batch_name = generate_paste_batch_name(preferred_course, preferred_course_custom)

    with transaction.atomic():
        batch = LeadImportBatch.objects.create(
            filename=final_batch_name,
            imported_by=imported_by,
            total_rows=len(leads_to_create),
            created_count=0,
            duplicate_count=0 if policy == "assign_new_only" else len(duplicate_entries),
            warning_count=len(invalid_entries),
        )
        created_ids = []
        for phone in leads_to_create:
            lead = Lead(
                import_batch=batch,
                preferred_course=preferred_course,
                preferred_course_custom=preferred_course_custom,
                name="",
                phone=phone,
                status=Lead.Status.PENDING,
            )
            lead._changed_by = imported_by
            lead.save()
            created_ids.append(lead.pk)

        if assigned_caller and created_ids:
            bulk_assign_leads(
                created_ids,
                assigned_caller,
                imported_by,
                reason=f"Assigned during paste import {batch.pk}",
                notify=True,
            )

        batch.created_count = len(created_ids)
        batch.save(update_fields=["created_count"])

    result = {
        "success": True,
        "duplicate_policy": policy,
        "batch_id": batch.id,
        "batch_name": batch.filename,
        "course_label": label,
        "submitted_count": submitted_count,
        "created_count": len(created_ids),
        "duplicate_count": len(duplicate_entries),
        "skipped_duplicate_count": skipped_duplicate_count,
        "skipped_count": len(invalid_entries),
        "duplicate_entries": duplicate_entries,
        "invalid_entries": invalid_entries,
        "created_ids": created_ids,
    }
    if idempotency_key and cache_key:
        cache.set(cache_key, {'payload_hash': payload_hash, 'result': result}, timeout=86400)
    return result
