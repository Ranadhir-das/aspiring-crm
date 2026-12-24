"""Mobile API endpoints for browsing and downloading Institute Fee Structures.

Flow: Country -> Institute -> Course -> JPEG/Image or PDF fee structure document.
All endpoints require authenticated verified mobile sessions (`Token` header).
"""
import os

from django.db.models import Prefetch, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.api.authentication import VerifiedSessionAuthentication
from apps.web.attachment_utils import sanitize_filename
from apps.web.models import FeeCountry, FeeInstitute, FeeStructure


def _serialize_fee_item(fee: FeeStructure) -> dict:
    return {
        'id': fee.pk,
        'institute_id': fee.institute_id,
        'institute_name': fee.institute.name,
        'institute_city': fee.institute.city or '',
        'country_id': fee.institute.country_id,
        'country_name': fee.institute.country.name,
        'course_name': fee.course_name,
        'academic_year': fee.academic_year or '',
        'title': fee.title or '',
        'notes': fee.notes or '',
        'original_filename': fee.original_filename,
        'mime_type': fee.mime_type,
        'file_type': fee.file_type,
        'file_size': fee.file_size,
        'file_endpoint': f'/mobile/fee-structures/{fee.pk}/file/',
        'updated_at': fee.updated_at.isoformat() if fee.updated_at else None,
    }


class MobileFeeStructureCatalogView(APIView):
    """Returns the hierarchical Country -> Institute -> Course fee structure catalog.

    GET /api/v1/mobile/fee-structures/
    Optional query params:
      - country_id: filter to one country
      - institute_id: filter to one institute
      - course: case-insensitive course filter
      - q: search across country, institute, city, course, title, notes
    """
    authentication_classes = [VerifiedSessionAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        country_id = (request.query_params.get('country_id') or '').strip()
        institute_id = (request.query_params.get('institute_id') or '').strip()
        course_q = (request.query_params.get('course') or '').strip()
        search_q = (request.query_params.get('q') or '').strip()

        fee_qs = (
            FeeStructure.objects.filter(
                is_active=True,
                institute__is_active=True,
                institute__country__is_active=True,
            )
            .select_related('institute', 'institute__country')
            .order_by('course_name', '-updated_at')
        )
        if country_id.isdigit():
            fee_qs = fee_qs.filter(institute__country_id=int(country_id))
        if institute_id.isdigit():
            fee_qs = fee_qs.filter(institute_id=int(institute_id))
        if course_q:
            fee_qs = fee_qs.filter(course_name__iexact=course_q)
        if search_q:
            fee_qs = fee_qs.filter(
                Q(course_name__icontains=search_q)
                | Q(title__icontains=search_q)
                | Q(notes__icontains=search_q)
                | Q(academic_year__icontains=search_q)
                | Q(institute__name__icontains=search_q)
                | Q(institute__city__icontains=search_q)
                | Q(institute__country__name__icontains=search_q)
            )

        # Build clean nested tree (only active countries & institutes that have fee sheets,
        # or all active ones matching explicit filters)
        fees_list = list(fee_qs)

        countries_map = {}
        institutes_map = {}

        for fee in fees_list:
            c = fee.institute.country
            inst = fee.institute

            if c.pk not in countries_map:
                countries_map[c.pk] = {
                    'id': c.pk,
                    'name': c.name,
                    'code': c.code or '',
                    'sort_order': c.sort_order,
                    'institutes': [],
                    'institute_count': 0,
                    'fee_count': 0,
                }

            if inst.pk not in institutes_map:
                inst_dict = {
                    'id': inst.pk,
                    'country_id': c.pk,
                    'name': inst.name,
                    'city': inst.city or '',
                    'courses': [],
                    'fee_count': 0,
                }
                institutes_map[inst.pk] = inst_dict
                countries_map[c.pk]['institutes'].append(inst_dict)
                countries_map[c.pk]['institute_count'] += 1

            inst_entry = institutes_map[inst.pk]
            inst_entry['courses'].append(_serialize_fee_item(fee))
            inst_entry['fee_count'] += 1
            countries_map[c.pk]['fee_count'] += 1

        countries_out = sorted(
            countries_map.values(),
            key=lambda item: (item['sort_order'], item['name'].lower()),
        )
        for c_entry in countries_out:
            c_entry['institutes'].sort(key=lambda inst: inst['name'].lower())

        return Response({
            'countries': countries_out,
            'total_countries': len(countries_out),
            'total_institutes': len(institutes_map),
            'total_fee_structures': len(fees_list),
        })


class MobileFeeStructureFileView(APIView):
    """Authenticated binary download / inline preview of a FeeStructure JPEG or PDF.

    GET /api/v1/mobile/fee-structures/<pk>/file/
    """
    authentication_classes = [VerifiedSessionAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        fee_obj = get_object_or_404(
            FeeStructure.objects.select_related('institute', 'institute__country'),
            pk=pk,
            is_active=True,
            institute__is_active=True,
            institute__country__is_active=True,
        )
        if not fee_obj.file or not os.path.exists(fee_obj.file.path):
            raise Http404('Fee structure file not found.')

        try:
            handle = open(fee_obj.file.path, 'rb')
        except OSError:
            raise Http404('Fee structure file is not accessible.')

        response = FileResponse(handle, content_type=fee_obj.mime_type or 'application/octet-stream')
        safe_dl_name = sanitize_filename(fee_obj.original_filename or f'fee-{fee_obj.pk}')
        response['Content-Disposition'] = f'inline; filename="{safe_dl_name}"'
        response['X-Content-Type-Options'] = 'nosniff'
        response['Cache-Control'] = 'private, no-store'
        return response
