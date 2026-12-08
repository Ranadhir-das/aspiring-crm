from django.conf import settings
from django.utils import timezone
from django.views.decorators.http import require_GET
from apps.accounts.models import User
from .views import page
from .workforce_views import roles, ADMINS


@roles(ADMINS)
@require_GET
def employee_locations(request):
    enabled_count = User.objects.filter(is_active=True, location_tracking_enabled=True).count()
    total_active = User.objects.filter(is_active=True).count()
    response = page(
        request,
        'employee_locations',
        'employee-locations',
        today=timezone.localdate(),
        role_choices=User.Role.choices,
        tracking_enabled_count=enabled_count,
        total_active_employees=total_active,
        map_config={
            'tiles': settings.EMPLOYEE_LOCATION_TILE_URL,
            'attribution': settings.EMPLOYEE_LOCATION_TILE_ATTRIBUTION,
            'timezone': settings.TIME_ZONE,
        },
    )
    response['Cache-Control'] = 'private, no-store'
    # Django's default same-origin policy omits the cross-origin Referer required
    # by OSM. Send only our origin; never expose employee IDs or history queries.
    response['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    return response
