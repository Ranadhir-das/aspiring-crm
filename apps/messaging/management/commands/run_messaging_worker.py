"""Background dispatch worker for Vaani Omnichannel WhatsApp & Email Campaigns.

Usage:
  # Continuous systemd daemon:
  python manage.py run_messaging_worker

  # Process due messages once and exit:
  python manage.py run_messaging_worker --once --limit 100
"""
import signal
import time
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from apps.messaging.models import MessageLog
from apps.messaging.services import process_pending_queue


class Command(BaseCommand):
    help = 'Dispatches queued WhatsApp & Email messages, scheduled campaigns, and delayed automations.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help='Process due queue items once and exit.')
        parser.add_argument('--limit', type=int, default=50, help='Batch size per poll cycle.')
        parser.add_argument('--poll-seconds', type=float, default=2.0, help='Idle sleep seconds in daemon mode.')

    def handle(self, *args, **options):
        stop_requested = False

        def _handle_stop(signum, frame):
            nonlocal stop_requested
            stop_requested = True
            self.stdout.write(self.style.WARNING(f'Signal {signum} received; draining current batch...'))

        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)

        # Recover orphaned SENDING rows from any prior unclean shutdown
        recovered = MessageLog.objects.filter(status=MessageLog.Status.SENDING).update(status=MessageLog.Status.QUEUED)
        if recovered:
            self.stdout.write(self.style.WARNING(f'Recovered {recovered} interrupted SENDING message(s) back to QUEUED.'))

        once = bool(options['once'])
        batch_limit = max(1, int(options['limit'] or 50))
        poll_seconds = max(0.5, float(options['poll_seconds'] or 2.0))
        self.stdout.write(self.style.SUCCESS(f'Vaani Messaging Worker started (once={once}, batch={batch_limit}).'))

        total_processed = 0
        while not stop_requested:
            if not once:
                close_old_connections()
            stats = process_pending_queue(limit=batch_limit)
            total_processed += stats['processed']
            if stats['processed'] > 0:
                self.stdout.write(
                    f"Batch complete: processed={stats['processed']} sent={stats['sent']} "
                    f"failed={stats['failed']} skipped={stats['skipped']}"
                )
            if once:
                break
            if stats['processed'] == 0:
                time.sleep(poll_seconds)

        self.stdout.write(self.style.SUCCESS(f'Messaging worker finished. Total processed: {total_processed}.'))
