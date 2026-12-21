from datetime import datetime
import json
from pathlib import Path
from urllib.parse import urlparse

from django.conf import settings
from django.http import FileResponse, Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime


def _safe_is_file(path) -> bool:
    if not path:
        return False
    try:
        return Path(path).is_file()
    except OSError:
        return False


def _safe_stat(path):
    if not path:
        return None
    try:
        return Path(path).stat()
    except OSError:
        return None


def _read_json_metadata(meta_path):
    if not _safe_is_file(meta_path):
        return {}
    try:
        data = json.loads(Path(meta_path).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _normalize_download_url(raw_url, fallback):
    """Convert absolute vaaniapp.co.in URLs to clean relative paths while keeping external URLs intact."""
    if not raw_url:
        return fallback
    parsed = urlparse(str(raw_url).strip())
    if parsed.scheme in ('http', 'https') and parsed.netloc in ('vaaniapp.co.in', 'www.vaaniapp.co.in'):
        return parsed.path or fallback
    return str(raw_url).strip() or fallback


def _parse_release_datetime(raw_iso, file_path):
    stat = _safe_stat(file_path) if _safe_is_file(file_path) else None
    if stat is not None:
        return timezone.make_aware(datetime.fromtimestamp(stat.st_mtime))
    if raw_iso:
        dt = parse_datetime(str(raw_iso))
        if dt is not None:
            if timezone.is_naive(dt):
                return timezone.make_aware(dt)
            return dt
    return None


def _apk_info():
    """Best-effort file stats and release metadata for the latest Vaani Android Caller APK."""
    path = Path(getattr(settings, 'CALLER_APK_PATH', ''))
    meta_path = getattr(settings, 'CALLER_APK_METADATA_PATH', None)
    metadata = _read_json_metadata(meta_path)

    file_exists = _safe_is_file(path)
    raw_url = metadata.get('download_url') or metadata.get('apkUrl')
    meta_size = metadata.get('size') or metadata.get('file_size')
    release_notes = metadata.get('release_notes') or metadata.get('releaseNotes') or []
    if not isinstance(release_notes, list):
        release_notes = [str(release_notes)] if release_notes else []

    stat = _safe_stat(path) if file_exists else None
    size_bytes = stat.st_size if stat is not None else (int(meta_size) if meta_size else None)
    available = file_exists or bool(raw_url)
    version = metadata.get('version') or metadata.get('latest_version') or None
    version_code = metadata.get('version_code') or metadata.get('versionCode') or None

    if raw_url:
        download_url = _normalize_download_url(raw_url, '/app/download/vaani-caller.apk')
        stable_download_url = '/app/download/vaani-caller.apk'
    else:
        download_url = '/app/download/apk/'
        stable_download_url = '/app/download/apk/'

    file_name = Path(urlparse(download_url).path).name or 'vaani-caller.apk'
    if file_name in ('', 'apk', 'download'):
        file_name = f'vaani-caller-{version}.apk' if version else 'vaani-caller.apk'

    if not available:
        return {
            'available': False,
            'version': version,
            'version_code': version_code,
            'size_bytes': None,
            'size_bytes_display': None,
            'size_mb': None,
            'built_at': None,
            'file_name': file_name,
            'download_url': download_url,
            'stable_download_url': stable_download_url,
            'sha256': metadata.get('sha256'),
            'release_notes': release_notes,
            'min_os': 'Android 8.0+',
        }

    return {
        'available': True,
        'version': version,
        'version_code': version_code,
        'size_bytes': size_bytes,
        'size_bytes_display': f'{size_bytes:,}' if size_bytes else None,
        'size_mb': round(size_bytes / (1024 * 1024), 1) if size_bytes else None,
        'built_at': _parse_release_datetime(metadata.get('released_at'), path if file_exists else None),
        'file_name': file_name,
        'download_url': download_url,
        'stable_download_url': stable_download_url,
        'sha256': metadata.get('sha256'),
        'release_notes': release_notes,
        'min_os': 'Android 8.0+',
    }


def _desktop_tracker_info():
    """Best-effort stats and release metadata for the Windows Desktop Tracker installer."""
    path = getattr(settings, 'DESKTOP_TRACKER_INSTALLER_PATH', None)
    meta_path = getattr(settings, 'DESKTOP_TRACKER_METADATA_PATH', None)
    metadata = _read_json_metadata(meta_path)

    file_exists = _safe_is_file(path)
    raw_url = metadata.get('download_url') or metadata.get('stable_download_url')
    stable_url = metadata.get('stable_download_url') or '/app/download/VaaniTrackerSetup.exe'
    meta_size = metadata.get('size') or metadata.get('file_size')
    release_notes = metadata.get('release_notes') or []
    if not isinstance(release_notes, list):
        release_notes = [str(release_notes)] if release_notes else []

    stat = _safe_stat(path) if file_exists else None
    size_bytes = stat.st_size if stat is not None else (int(meta_size) if meta_size else None)
    available = file_exists or bool(raw_url)
    version = metadata.get('version') or ('1.3.1' if file_exists else None)

    download_url = _normalize_download_url(raw_url, stable_url)
    stable_download_url = _normalize_download_url(stable_url, '/app/download/VaaniTrackerSetup.exe')
    file_name = metadata.get('file_name') or Path(urlparse(download_url).path).name or 'VaaniTrackerSetup.exe'

    if not available:
        return {
            'available': False,
            'version': version,
            'size_bytes': None,
            'size_bytes_display': None,
            'size_mb': None,
            'built_at': None,
            'file_name': file_name,
            'download_url': download_url,
            'stable_download_url': stable_download_url,
            'sha256': metadata.get('sha256'),
            'release_notes': release_notes,
            'min_os': metadata.get('min_os') or 'Windows 10 / 11 (64-bit)',
        }

    return {
        'available': True,
        'version': version or '1.3.1',
        'size_bytes': size_bytes,
        'size_bytes_display': f'{size_bytes:,}' if size_bytes else None,
        'size_mb': round(size_bytes / (1024 * 1024), 1) if size_bytes else None,
        'built_at': _parse_release_datetime(metadata.get('released_at'), path if file_exists else None),
        'file_name': file_name,
        'download_url': download_url,
        'stable_download_url': stable_download_url,
        'sha256': metadata.get('sha256'),
        'release_notes': release_notes,
        'min_os': metadata.get('min_os') or 'Windows 10 / 11 (64-bit)',
    }


def app_intro(request):
    """Legacy entry point redirecting cleanly to the unified /app/ hub."""
    return redirect('web:app-intro', permanent=True)


def download_hub_redirect(request):
    """
    Consolidate the legacy /app/download/ index page onto the unified /app/#download-hub
    so visitors and search engines always land on one canonical Download Center.
    """
    platform = (request.GET.get('platform') or '').strip().lower()
    target = reverse('web:app-intro')
    if platform in ('mobile', 'android', 'phone'):
        target = f'{target}?platform=mobile#download-hub'
    elif platform in ('desktop', 'windows', 'pc'):
        target = f'{target}?platform=desktop#download-hub'
    else:
        target = f'{target}#download-hub'
    return redirect(target, permanent=True)


def download_app(request):
    """Direct APK binary streaming fallback (used in local dev or /app/download/apk/)."""
    path = Path(settings.CALLER_APK_PATH)
    if not _safe_is_file(path):
        raise Http404('The app build is not available yet. Check back soon.')
    response = FileResponse(open(path, 'rb'), content_type='application/vnd.android.package-archive')
    response['Content-Disposition'] = 'attachment; filename="vaani-caller.apk"'
    return response
