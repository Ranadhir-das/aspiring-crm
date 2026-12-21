"""Optional Celery worker integration with safe synchronous fallback.

When `celery` is installed and `CELERY_BROKER_URL` (or `REDIS_URL`) is configured with
`CELERY_TASK_ALWAYS_EAGER=False`, heavy jobs (FFmpeg conversion, AI transcription,
WhatsApp/Email campaign batches, push notifications, and proctor analysis) execute
asynchronously on dedicated Celery worker queues.

In local dev, tests, or single-node demo setups where Celery isn't running, `enqueue_task()`
cleanly runs the callable without failing imports.
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

try:
    from celery import Celery  # type: ignore

    app = Celery('vaani_saas')
    app.config_from_object('django.conf:settings', namespace='CELERY')
    app.autodiscover_tasks()
except ImportError:
    app = None


def enqueue_task(func, *args, queue: str = 'default', **kwargs):
    """Dispatch via Celery `.apply_async()` if configured, else run inline cleanly."""
    from django.conf import settings

    always_eager = getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', True)
    if app is not None and not always_eager and hasattr(func, 'apply_async'):
        try:
            return func.apply_async(args=args, kwargs=kwargs, queue=queue)
        except Exception as exc:
            logger.warning('Celery dispatch failed for %s (%s); falling back inline.', func, exc)
    return func(*args, **kwargs)
