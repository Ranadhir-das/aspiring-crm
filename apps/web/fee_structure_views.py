"""CRM web management and browsing views for Institute Fee Structures.

Flow: Country -> Institute -> Course -> JPEG/Image or PDF fee structure document.
- Admins / Super Admins / Managers can add/edit/delete countries, institutes, and fee sheets.
- Callers, Counselors, and authenticated staff can browse, filter, preview, and download fee sheets.
"""
import json
import logging
import os
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from .attachment_utils import sanitize_filename, validate_file_signature
from .models import AuditEvent, FeeCountry, FeeInstitute, FeeStructure
from .views import page, workspace

logger = logging.getLogger(__name__)

FEE_ADMIN_ROLES = {'SUPER_ADMIN', 'ADMIN', 'MANAGER'}
MAX_FEE_FILE_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB
ALLOWED_FEE_EXTENSIONS = {
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.png': 'image/png',
    '.webp': 'image/webp',
    '.pdf': 'application/pdf',
}

COMMON_FEE_COURSES = [
    'MBBS',
    'BDS',
    'B.Tech',
    'GNM Nursing',
    'B.Sc Nursing',
    'Pharmacy',
    'MBA',
    'MD / MS',
    'BBA',
    'Engineering',
]


def can_manage_fee_structures(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    return bool(getattr(user, 'is_superuser', False) or getattr(user, 'role', '') in FEE_ADMIN_ROLES)


def validate_fee_structure_file(uploaded_file, max_size: int = MAX_FEE_FILE_SIZE_BYTES):
    """Strictly validates that an uploaded fee sheet is a real JPEG/PNG/WebP image or PDF."""
    if not uploaded_file:
        raise ValidationError('Please upload a JPEG/image or PDF fee structure file.')

    original_name = getattr(uploaded_file, 'name', '') or 'fee-structure'
    clean_name = sanitize_filename(original_name)
    _, ext = os.path.splitext(clean_name.lower())

    if ext not in ALLOWED_FEE_EXTENSIONS:
        raise ValidationError(
            f'Unsupported file format "{ext or "unknown"}". Please upload a JPEG (.jpg/.jpeg), PNG, WebP, or PDF (.pdf) file.'
        )

    file_size = getattr(uploaded_file, 'size', 0) or 0
    if file_size <= 0:
        raise ValidationError('Uploaded file is empty.')
    if file_size > max_size:
        raise ValidationError(
            f'File size ({file_size / (1024 * 1024):.1f} MB) exceeds the {max_size // (1024 * 1024)} MB limit.'
        )

    pos = uploaded_file.tell() if hasattr(uploaded_file, 'tell') else 0
    header = uploaded_file.read(64)
    if hasattr(uploaded_file, 'seek'):
        uploaded_file.seek(pos)

    mime_type = validate_file_signature(header, ext)
    return clean_name, mime_type, file_size


def _safe_storage_filename(clean_name: str) -> str:
    stem, ext = os.path.splitext(clean_name)
    return f"{stem[:50]}{ext}"


def _redirect_with_filters(request):
    params = {}
    for key in ('country', 'institute', 'course', 'q'):
        val = (request.POST.get(f'filter_{key}') or request.GET.get(key) or '').strip()
        if val:
            params[key] = val
    url = reverse('web:fee-structures')
    if params:
        url = f'{url}?{urlencode(params)}'
    return redirect(url)


def _delete_file_safely(fee_obj: FeeStructure):
    if fee_obj.file:
        try:
            fee_obj.file.delete(save=False)
        except OSError:
            pass


@workspace(employee=True)
def fee_structures_page(request):
    can_manage = can_manage_fee_structures(request.user)

    selected_country_id = (request.GET.get('country') or '').strip()
    selected_institute_id = (request.GET.get('institute') or '').strip()
    selected_fee_id = (request.GET.get('fee') or '').strip()
    selected_course = (request.GET.get('course') or '').strip()
    search_q = (request.GET.get('q') or '').strip()
    view_mode = (request.GET.get('view') or '').strip().lower()

    countries = list(
        FeeCountry.objects.filter(is_active=True)
        .annotate(
            institute_count=Count('institutes', filter=Q(institutes__is_active=True), distinct=True),
            fee_count=Count(
                'institutes__fee_structures',
                filter=Q(institutes__is_active=True, institutes__fee_structures__is_active=True),
                distinct=True,
            ),
        )
        .order_by('sort_order', 'name')
    )

    all_institutes = list(
        FeeInstitute.objects.filter(is_active=True, country__is_active=True)
        .select_related('country')
        .annotate(
            fee_count=Count('fee_structures', filter=Q(fee_structures__is_active=True), distinct=True),
        )
        .order_by('country__sort_order', 'country__name', 'name')
    )

    all_active_fees = list(
        FeeStructure.objects.filter(
            is_active=True,
            institute__is_active=True,
            institute__country__is_active=True,
        )
        .select_related('institute', 'institute__country', 'uploaded_by')
        .order_by('institute__country__sort_order', 'institute__country__name', 'institute__name', 'course_name', '-updated_at')
    )

    # Group institutes by country and fees by institute in-memory (zero N+1 queries)
    inst_by_country_objs = {}
    for inst in all_institutes:
        inst_by_country_objs.setdefault(inst.country_id, []).append(inst)
        inst.course_items = []

    inst_lookup = {inst.id: inst for inst in all_institutes}
    for fee in all_active_fees:
        parent_inst = inst_lookup.get(fee.institute_id)
        if parent_inst is not None:
            parent_inst.course_items.append(fee)

    for c in countries:
        c_insts = inst_by_country_objs.get(c.id, [])
        c.preview_institutes = c_insts[:3]
        c.extra_institute_count = max(0, len(c_insts) - 3)

    # Resolve selected objects cleanly
    selected_country = None
    if selected_country_id.isdigit():
        selected_country = next((c for c in countries if c.id == int(selected_country_id)), None)

    selected_institute = None
    if selected_institute_id.isdigit():
        selected_institute = inst_lookup.get(int(selected_institute_id))
        if selected_institute and not selected_country:
            selected_country = next((c for c in countries if c.id == selected_institute.country_id), None)
            selected_country_id = str(selected_institute.country_id)

    if selected_country:
        filtered_institutes = inst_by_country_objs.get(selected_country.id, [])
    else:
        filtered_institutes = all_institutes

    qs = (
        FeeStructure.objects.filter(
            is_active=True,
            institute__is_active=True,
            institute__country__is_active=True,
        )
        .select_related('institute', 'institute__country', 'uploaded_by')
        .order_by('institute__country__sort_order', 'institute__country__name', 'institute__name', 'course_name', '-updated_at')
    )

    total_fee_count = len(all_active_fees)
    total_pdf_count = sum(1 for f in all_active_fees if f.mime_type == 'application/pdf')
    total_image_count = total_fee_count - total_pdf_count

    if selected_country_id.isdigit():
        qs = qs.filter(institute__country_id=int(selected_country_id))
    if selected_institute_id.isdigit():
        qs = qs.filter(institute_id=int(selected_institute_id))

    available_courses = list(
        qs.values_list('course_name', flat=True).distinct().order_by('course_name')
    )

    if selected_course:
        qs = qs.filter(course_name__iexact=selected_course)
    if search_q:
        qs = qs.filter(
            Q(course_name__icontains=search_q)
            | Q(title__icontains=search_q)
            | Q(notes__icontains=search_q)
            | Q(academic_year__icontains=search_q)
            | Q(institute__name__icontains=search_q)
            | Q(institute__city__icontains=search_q)
            | Q(institute__country__name__icontains=search_q)
        )

    fee_items = list(qs)

    # Step 3 active fee sheet when browsing an institute
    institute_courses = selected_institute.course_items if selected_institute else []
    active_fee = None
    if institute_courses:
        if selected_fee_id.isdigit():
            active_fee = next((f for f in institute_courses if f.id == int(selected_fee_id)), None)
        if not active_fee and selected_course:
            active_fee = next((f for f in institute_courses if f.course_name.lower() == selected_course.lower()), None)
        if not active_fee:
            active_fee = institute_courses[0]

    # Determine simple display stage
    if search_q:
        browse_stage = 'search'
    elif view_mode == 'all' or (selected_course and not selected_institute):
        browse_stage = 'all'
    elif selected_institute:
        browse_stage = 'course'
    elif selected_country:
        browse_stage = 'institute'
    else:
        browse_stage = 'country'

    institutes_by_country = {}
    for inst in all_institutes:
        institutes_by_country.setdefault(str(inst.country_id), []).append({
            'id': inst.id,
            'name': inst.name,
            'city': inst.city,
        })

    return page(
        request,
        'fee_structures',
        'fee-structures',
        can_manage=can_manage,
        countries=countries,
        all_institutes=all_institutes,
        filtered_institutes=filtered_institutes,
        available_courses=available_courses,
        common_courses=COMMON_FEE_COURSES,
        fee_items=fee_items,
        selected_country=selected_country,
        selected_institute=selected_institute,
        institute_courses=institute_courses,
        active_fee=active_fee,
        browse_stage=browse_stage,
        view_mode=view_mode,
        selected_country_id=selected_country_id,
        selected_institute_id=selected_institute_id,
        selected_course=selected_course,
        search_q=search_q,
        total_countries=len(countries),
        total_institutes=len(all_institutes),
        total_fee_count=total_fee_count,
        total_pdf_count=total_pdf_count,
        total_image_count=total_image_count,
        institutes_by_country=institutes_by_country,
        institutes_by_country_json=json.dumps(institutes_by_country).replace('</', '<\\/'),
    )


@require_POST
@workspace(management=True)
@transaction.atomic
def fee_structure_upload(request):
    if not can_manage_fee_structures(request.user):
        raise PermissionDenied

    country_id = (request.POST.get('country_id') or '').strip()
    new_country_name = (request.POST.get('new_country_name') or '').strip()[:120]
    new_country_code = (request.POST.get('new_country_code') or '').strip().upper()[:12]

    institute_id = (request.POST.get('institute_id') or '').strip()
    new_institute_name = (request.POST.get('new_institute_name') or '').strip()[:200]
    new_institute_city = (request.POST.get('new_institute_city') or '').strip()[:120]

    course_preset = (request.POST.get('course_preset') or '').strip()
    custom_course = (request.POST.get('course_name') or '').strip()[:160]
    course_name = custom_course if (course_preset == '__CUSTOM__' or not course_preset) else course_preset[:160]

    academic_year = (request.POST.get('academic_year') or '').strip()[:40]
    title = (request.POST.get('title') or '').strip()[:200]
    notes = (request.POST.get('notes') or '').strip()[:2000]
    uploaded_file = request.FILES.get('fee_file')

    # 1. Resolve or create Country
    country = None
    if new_country_name:
        country = FeeCountry.objects.filter(name__iexact=new_country_name).first()
        if country:
            if not country.is_active:
                country.is_active = True
                country.save(update_fields=['is_active', 'updated_at'])
        else:
            country = FeeCountry.objects.create(
                name=new_country_name,
                code=new_country_code,
                created_by=request.user,
            )
    elif country_id.isdigit():
        country = FeeCountry.objects.filter(pk=int(country_id), is_active=True).first()

    if not country:
        messages.error(request, 'Please select a country or enter a new country name.')
        return _redirect_with_filters(request)

    # 2. Resolve or create Institute under Country
    institute = None
    if new_institute_name:
        institute = FeeInstitute.objects.filter(country=country, name__iexact=new_institute_name).first()
        if institute:
            updated = []
            if not institute.is_active:
                institute.is_active = True
                updated.append('is_active')
            if new_institute_city and not institute.city:
                institute.city = new_institute_city
                updated.append('city')
            if updated:
                institute.save(update_fields=updated + ['updated_at'])
        else:
            institute = FeeInstitute.objects.create(
                country=country,
                name=new_institute_name,
                city=new_institute_city,
                created_by=request.user,
            )
    elif institute_id.isdigit():
        institute = FeeInstitute.objects.filter(pk=int(institute_id), country=country, is_active=True).first()

    if not institute:
        messages.error(request, 'Please select an institute in the chosen country or enter a new institute name.')
        return _redirect_with_filters(request)

    if not course_name:
        messages.error(request, 'Please select or enter a course name (e.g. MBBS, BDS, MBA).')
        return _redirect_with_filters(request)

    # 3. Validate JPEG / Image or PDF file with magic bytes
    try:
        clean_name, mime_type, file_size = validate_fee_structure_file(uploaded_file)
    except ValidationError as exc:
        msg = exc.message if hasattr(exc, 'message') else ', '.join(exc.messages)
        messages.error(request, msg)
        return _redirect_with_filters(request)

    uploaded_file.name = _safe_storage_filename(clean_name)

    try:
        fee_obj = FeeStructure.objects.create(
            institute=institute,
            course_name=course_name,
            academic_year=academic_year,
            title=title,
            notes=notes,
            file=uploaded_file,
            original_filename=clean_name,
            mime_type=mime_type,
            file_size=file_size,
            uploaded_by=request.user,
        )
    except (OSError, PermissionError) as exc:
        logger.exception('Storage error saving fee structure file "%s": %s', clean_name, exc)
        messages.error(request, 'Could not store the fee structure file due to a server storage error.')
        return _redirect_with_filters(request)

    AuditEvent.objects.create(
        actor=request.user,
        category='FEE_STRUCTURE',
        description=(
            f'Uploaded fee structure #{fee_obj.pk} ({country.name} -> {institute.name} -> {course_name}) '
            f'[{clean_name}]'
        ),
    )
    messages.success(
        request,
        f'Fee structure uploaded for {institute.name} ({country.name}) — {course_name}.',
    )
    return redirect(f"{reverse('web:fee-structures')}?country={country.pk}&institute={institute.pk}")


@require_POST
@workspace(management=True)
@transaction.atomic
def fee_structure_edit(request, pk):
    if not can_manage_fee_structures(request.user):
        raise PermissionDenied

    fee_obj = get_object_or_404(
        FeeStructure.objects.select_related('institute', 'institute__country'),
        pk=pk,
    )
    course_name = (request.POST.get('course_name') or '').strip()[:160]
    academic_year = (request.POST.get('academic_year') or '').strip()[:40]
    title = (request.POST.get('title') or '').strip()[:200]
    notes = (request.POST.get('notes') or '').strip()[:2000]
    replacement_file = request.FILES.get('fee_file')

    if not course_name:
        messages.error(request, 'Course name is required.')
        return _redirect_with_filters(request)

    old_file_path = None
    if replacement_file:
        try:
            clean_name, mime_type, file_size = validate_fee_structure_file(replacement_file)
        except ValidationError as exc:
            msg = exc.message if hasattr(exc, 'message') else ', '.join(exc.messages)
            messages.error(request, msg)
            return _redirect_with_filters(request)
        if fee_obj.file:
            try:
                old_file_path = fee_obj.file.path
            except Exception:
                old_file_path = None
        replacement_file.name = _safe_storage_filename(clean_name)
        fee_obj.file = replacement_file
        fee_obj.original_filename = clean_name
        fee_obj.mime_type = mime_type
        fee_obj.file_size = file_size

    fee_obj.course_name = course_name
    fee_obj.academic_year = academic_year
    fee_obj.title = title
    fee_obj.notes = notes
    fee_obj.save()

    if old_file_path and fee_obj.file:
        try:
            if os.path.exists(old_file_path) and old_file_path != fee_obj.file.path:
                os.remove(old_file_path)
        except OSError:
            pass

    AuditEvent.objects.create(
        actor=request.user,
        category='FEE_STRUCTURE',
        description=f'Updated fee structure #{fee_obj.pk} ({fee_obj.institute.name} -> {course_name})',
    )
    messages.success(request, f'Updated fee structure for {fee_obj.institute.name} — {course_name}.')
    return _redirect_with_filters(request)


@require_POST
@workspace(management=True)
@transaction.atomic
def fee_structure_delete(request, pk):
    if not can_manage_fee_structures(request.user):
        raise PermissionDenied

    fee_obj = get_object_or_404(
        FeeStructure.objects.select_related('institute', 'institute__country'),
        pk=pk,
    )
    label = f'{fee_obj.institute.name} — {fee_obj.course_name}'
    _delete_file_safely(fee_obj)
    fee_obj.delete()

    AuditEvent.objects.create(
        actor=request.user,
        category='FEE_STRUCTURE',
        description=f'Deleted fee structure #{pk} ({label})',
    )
    messages.success(request, f'Removed fee structure: {label}.')
    return _redirect_with_filters(request)


@require_POST
@workspace(management=True)
@transaction.atomic
def fee_country_create(request):
    if not can_manage_fee_structures(request.user):
        raise PermissionDenied
    name = (request.POST.get('name') or '').strip()[:120]
    code = (request.POST.get('code') or '').strip().upper()[:12]
    if not name:
        messages.error(request, 'Country name is required.')
        return _redirect_with_filters(request)
    existing = FeeCountry.objects.filter(name__iexact=name).first()
    if existing:
        if not existing.is_active:
            existing.is_active = True
            existing.save(update_fields=['is_active', 'updated_at'])
            messages.success(request, f'Restored country "{existing.name}".')
        else:
            messages.info(request, f'Country "{existing.name}" already exists.')
        return _redirect_with_filters(request)

    country = FeeCountry.objects.create(name=name, code=code, created_by=request.user)
    AuditEvent.objects.create(actor=request.user, category='FEE_STRUCTURE', description=f'Added fee country "{country.name}"')
    messages.success(request, f'Country "{country.name}" added.')
    return _redirect_with_filters(request)


@require_POST
@workspace(management=True)
@transaction.atomic
def fee_country_delete(request, pk):
    if not can_manage_fee_structures(request.user):
        raise PermissionDenied
    country = get_object_or_404(FeeCountry, pk=pk)
    name = country.name
    for fee in FeeStructure.objects.filter(institute__country=country):
        _delete_file_safely(fee)
    country.delete()
    AuditEvent.objects.create(actor=request.user, category='FEE_STRUCTURE', description=f'Deleted fee country "{name}"')
    messages.success(request, f'Deleted country "{name}" and its linked fee structures.')
    return redirect('web:fee-structures')


@require_POST
@workspace(management=True)
@transaction.atomic
def fee_institute_create(request):
    if not can_manage_fee_structures(request.user):
        raise PermissionDenied
    country_id = (request.POST.get('country_id') or '').strip()
    name = (request.POST.get('name') or '').strip()[:200]
    city = (request.POST.get('city') or '').strip()[:120]
    if not country_id.isdigit() or not name:
        messages.error(request, 'Please choose a country and enter an institute name.')
        return _redirect_with_filters(request)
    country = get_object_or_404(FeeCountry, pk=int(country_id), is_active=True)
    existing = FeeInstitute.objects.filter(country=country, name__iexact=name).first()
    if existing:
        if not existing.is_active:
            existing.is_active = True
            existing.save(update_fields=['is_active', 'updated_at'])
            messages.success(request, f'Restored institute "{existing.name}" in {country.name}.')
        else:
            messages.info(request, f'Institute "{existing.name}" already exists in {country.name}.')
        return _redirect_with_filters(request)

    inst = FeeInstitute.objects.create(country=country, name=name, city=city, created_by=request.user)
    AuditEvent.objects.create(
        actor=request.user,
        category='FEE_STRUCTURE',
        description=f'Added institute "{inst.name}" under {country.name}',
    )
    messages.success(request, f'Institute "{inst.name}" added under {country.name}.')
    return redirect(f"{reverse('web:fee-structures')}?country={country.pk}")


@require_POST
@workspace(management=True)
@transaction.atomic
def fee_institute_delete(request, pk):
    if not can_manage_fee_structures(request.user):
        raise PermissionDenied
    inst = get_object_or_404(FeeInstitute.objects.select_related('country'), pk=pk)
    label = f'{inst.name} ({inst.country.name})'
    country_pk = inst.country_id
    for fee in inst.fee_structures.all():
        _delete_file_safely(fee)
    inst.delete()
    AuditEvent.objects.create(actor=request.user, category='FEE_STRUCTURE', description=f'Deleted institute "{label}"')
    messages.success(request, f'Deleted institute "{label}" and its fee sheets.')
    return redirect(f"{reverse('web:fee-structures')}?country={country_pk}")


@workspace(employee=True)
def fee_structure_file(request, pk):
    """Secure authenticated streaming of a FeeStructure JPEG/Image or PDF for CRM web."""
    fee_obj = get_object_or_404(
        FeeStructure.objects.select_related('institute', 'institute__country'),
        pk=pk,
        is_active=True,
    )
    if not fee_obj.file or not os.path.exists(fee_obj.file.path):
        raise Http404('Fee structure file not found.')

    try:
        handle = open(fee_obj.file.path, 'rb')
    except OSError:
        raise Http404('Fee structure file is not accessible.')

    response = FileResponse(handle, content_type=fee_obj.mime_type or 'application/octet-stream')
    disposition = 'attachment' if request.GET.get('download') == '1' else 'inline'
    safe_dl_name = sanitize_filename(fee_obj.original_filename or f'fee-{fee_obj.pk}')
    response['Content-Disposition'] = f'{disposition}; filename="{safe_dl_name}"'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, max-age=300'
    return response
