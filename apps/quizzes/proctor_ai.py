"""Server-side OpenCV AI proctor verification & integrity score computation.

Uses opencv-python-headless (already installed on production VPS) so AI
proctoring works reliably at zero cloud API cost, with optional Gemini Vision
enrichment if GEMINI_API_KEY is configured later.
"""
from __future__ import annotations

import base64
import logging
import threading
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

_HAAR_LOCK = threading.Lock()
_CACHED_HAAR_CASCADE = None


def _get_cached_haar_cascade(cv2):
    global _CACHED_HAAR_CASCADE
    if _CACHED_HAAR_CASCADE is None:
        with _HAAR_LOCK:
            if _CACHED_HAAR_CASCADE is None:
                cascade_path = getattr(getattr(cv2, 'data', None), 'haarcascades', '') + 'haarcascade_frontalface_default.xml'
                _CACHED_HAAR_CASCADE = cv2.CascadeClassifier(cascade_path)
    return _CACHED_HAAR_CASCADE

MAX_SNAPSHOT_BYTES = 450 * 1024  # 450 KB cap per compressed snapshot

PENALTY_BY_EVENT = {
    'MULTIPLE_FACES': 25,
    'APP_SWITCH': 20,
    'CAMERA_COVERED': 20,
    'CAMERA_DENIED': 25,
    'NO_FACE': 12,
    'LOOKING_AWAY': 10,
}

WARNING_EVENT_TYPES = {
    'NO_FACE',
    'MULTIPLE_FACES',
    'LOOKING_AWAY',
    'CAMERA_COVERED',
    'APP_SWITCH',
    'CAMERA_DENIED',
}

CRITICAL_EVENT_TYPES = {
    'MULTIPLE_FACES',
    'APP_SWITCH',
    'CAMERA_COVERED',
    'CAMERA_DENIED',
}


def decode_snapshot_base64(raw_b64: Optional[str]) -> Tuple[Optional[bytes], str]:
    """Safely decodes an optional base64 JPEG/PNG snapshot (strips data URI prefix)."""
    if not raw_b64 or not isinstance(raw_b64, str):
        return None, 'image/jpeg'
    text = raw_b64.strip()
    mime = 'image/jpeg'
    if text.startswith('data:'):
        try:
            header, text = text.split(',', 1)
            if ';' in header:
                mime = header[5:].split(';', 1)[0] or 'image/jpeg'
        except ValueError:
            return None, 'image/jpeg'
    try:
        blob = base64.b64decode(text, validate=False)
    except Exception:
        return None, mime
    if not blob:
        return None, mime
    if len(blob) > MAX_SNAPSHOT_BYTES:
        blob = _recompress_snapshot(blob)
    return blob, mime


def _recompress_snapshot(blob: bytes) -> bytes:
    """Shrinks oversized snapshots to <= 480px JPEG so DB & network stay fast."""
    try:
        import io
        from PIL import Image

        with Image.open(io.BytesIO(blob)) as img:
            img = img.convert('RGB')
            img.thumbnail((480, 480))
            buf = io.BytesIO()
            img.save(buf, format='JPEG', quality=72, optimize=True)
            return buf.getvalue()
    except Exception:
        return blob[:MAX_SNAPSHOT_BYTES]


def analyze_snapshot_server(snapshot_bytes: Optional[bytes]) -> Dict[str, Any]:
    """Runs fast server-side OpenCV face detection + darkness/obstruction check.

    Returns dict with:
      - server_face_count: int (-1 if no snapshot or analyzer unavailable)
      - brightness: float (0..255)
      - contrast: float (std dev)
      - likely_obstructed: bool
      - analyzer: 'opencv_haar' | 'unavailable'
    """
    if not snapshot_bytes:
        return {
            'server_face_count': -1,
            'brightness': None,
            'contrast': None,
            'likely_obstructed': False,
            'analyzer': 'none',
        }
    try:
        import cv2
        import numpy as np

        arr = np.frombuffer(snapshot_bytes, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None or frame.size == 0:
            return {
                'server_face_count': -1,
                'brightness': None,
                'contrast': None,
                'likely_obstructed': False,
                'analyzer': 'decode_failed',
            }

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        brightness = round(float(np.mean(gray)), 1)
        contrast = round(float(np.std(gray)), 1)
        likely_obstructed = bool(brightness < 18.0 or contrast < 9.0)

        face_count = -1
        cascade = _get_cached_haar_cascade(cv2)
        if cascade is not None and not cascade.empty():
            h, w = gray.shape[:2]
            if w > 480:
                scale = 480.0 / float(w)
                small = cv2.resize(gray, (480, max(1, int(h * scale))))
            else:
                small = gray
            eq = cv2.equalizeHist(small)
            faces = cascade.detectMultiScale(
                eq,
                scaleFactor=1.12,
                minNeighbors=4,
                minSize=(36, 36),
            )
            face_count = int(len(faces))

        return {
            'server_face_count': face_count,
            'brightness': brightness,
            'contrast': contrast,
            'likely_obstructed': likely_obstructed,
            'analyzer': 'opencv_haar',
        }
    except Exception as exc:
        logger.debug('OpenCV snapshot analysis skipped: %s', exc)
        return {
            'server_face_count': -1,
            'brightness': None,
            'contrast': None,
            'likely_obstructed': False,
            'analyzer': 'unavailable',
        }


def severity_for_event(event_type: str) -> str:
    et = (event_type or '').upper()
    if et in CRITICAL_EVENT_TYPES:
        return 'CRITICAL'
    if et in WARNING_EVENT_TYPES:
        return 'WARNING'
    if et == 'FACE_MOVEMENT':
        return 'WARNING'
    return 'INFO'


def recompute_attempt_proctor_metrics(attempt) -> Dict[str, Any]:
    """Recomputes warning_count, integrity_score (0..100), proctor_status & summary
    from persisted QuizProctorEvent rows."""
    from .models import QuizAttempt

    if not attempt.proctoring_enabled:
        attempt.warning_count = 0
        attempt.integrity_score = 100
        attempt.proctor_status = QuizAttempt.ProctorStatus.NOT_REQUIRED
        attempt.proctor_summary = {}
        attempt.save(update_fields=['warning_count', 'integrity_score', 'proctor_status', 'proctor_summary', 'updated_at'])
        return {'warning_count': 0, 'integrity_score': 100, 'proctor_status': attempt.proctor_status, 'summary': {}}

    events = list(attempt.proctor_events.values('event_type', 'severity', 'face_count_server'))
    counts: Dict[str, int] = {}
    warning_count = 0
    critical_count = 0
    movement_penalty = 0
    penalty = 0

    for ev in events:
        etype = ev['event_type']
        counts[etype] = counts.get(etype, 0) + 1
        if etype in WARNING_EVENT_TYPES:
            warning_count += 1
            penalty += PENALTY_BY_EVENT.get(etype, 10)
        elif etype == 'FACE_MOVEMENT':
            # Gentle capped score deduction for frequent face movement (never auto-submits)
            movement_penalty = min(15, movement_penalty + 2)
        if etype in CRITICAL_EVENT_TYPES:
            critical_count += 1

    integrity = max(0, min(100, 100 - penalty - movement_penalty))
    if (
        integrity < 50
        or critical_count >= 2
        or warning_count >= 4
        or attempt.submission_reason == QuizAttempt.SubmissionReason.MAX_WARNINGS_AUTO_SUBMIT
    ):
        status = QuizAttempt.ProctorStatus.HIGH_RISK
    elif warning_count > 0 or integrity < 85:
        status = QuizAttempt.ProctorStatus.FLAGGED
    else:
        status = QuizAttempt.ProctorStatus.CLEAN

    attempt.warning_count = warning_count
    attempt.integrity_score = integrity
    attempt.proctor_status = status
    attempt.proctor_summary = counts
    attempt.save(update_fields=['warning_count', 'integrity_score', 'proctor_status', 'proctor_summary', 'updated_at'])
    return {
        'warning_count': warning_count,
        'integrity_score': integrity,
        'proctor_status': status,
        'summary': counts,
    }
