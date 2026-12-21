"""Manage PostgreSQL Row-Level Security (RLS) tenant-isolation policies across all tenant-owned tables.

Usage:
    python manage.py configure_tenant_rls --check
    python manage.py configure_tenant_rls --apply
    python manage.py configure_tenant_rls --disable
"""
from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import connection


def _tenant_tables() -> list[str]:
    tables = []
    for model in apps.get_models():
        if model._meta.proxy or model._meta.abstract:
            continue
        if any(f.name == 'organization' for f in model._meta.concrete_fields):
            tables.append(model._meta.db_table)
    return sorted(set(tables))


class Command(BaseCommand):
    help = 'Check, apply, or disable PostgreSQL Row-Level Security policies on all tenant-owned tables.'

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument('--check', action='store_true', help='Report RLS status for every tenant-owned table.')
        group.add_argument('--apply', action='store_true', help='Enable PostgreSQL RLS + vaani_tenant_isolation policy on every tenant-owned table.')
        group.add_argument('--disable', action='store_true', help='Disable PostgreSQL RLS policies on tenant-owned tables.')

    def handle(self, *args, **options):
        if connection.vendor != 'postgresql':
            raise CommandError('PostgreSQL Row-Level Security requires a PostgreSQL database backend.')

        tables = _tenant_tables()
        if not tables:
            self.stdout.write('No tenant-owned tables found.')
            return

        with connection.cursor() as cursor:
            if options['check']:
                cursor.execute(
                    "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = ANY(%s) ORDER BY relname",
                    [tables],
                )
                status_map = {row[0]: (bool(row[1]), bool(row[2])) for row in cursor.fetchall()}
                enabled = sum(1 for rls, _ in status_map.values() if rls)
                forced = sum(1 for rls, frc in status_map.values() if rls and frc)
                for tbl in tables:
                    rls, frc = status_map.get(tbl, (False, False))
                    flag = 'ENABLED+FORCED' if (rls and frc) else ('ENABLED' if rls else 'disabled')
                    self.stdout.write(f'  {tbl:42s} RLS={flag}')
                self.stdout.write(
                    self.style.SUCCESS(
                        f'Checked {len(tables)} tenant tables ({enabled} RLS enabled, {forced} FORCE RLS).'
                    )
                )
                return

            if options['apply']:
                for tbl in tables:
                    q_tbl = connection.ops.quote_name(tbl)
                    cursor.execute(f'ALTER TABLE {q_tbl} ENABLE ROW LEVEL SECURITY;')
                    cursor.execute(f'ALTER TABLE {q_tbl} FORCE ROW LEVEL SECURITY;')
                    cursor.execute(f'DROP POLICY IF EXISTS vaani_tenant_isolation ON {q_tbl};')
                    if tbl == 'accounts_user':
                        predicate = (
                            "NULLIF(current_setting('app.current_org_id', true), '') IS NULL "
                            "OR is_superuser = true "
                            "OR organization_id IS NULL "
                            "OR organization_id::text = current_setting('app.current_org_id', true)"
                        )
                    else:
                        predicate = (
                            "NULLIF(current_setting('app.current_org_id', true), '') IS NULL "
                            "OR organization_id::text = current_setting('app.current_org_id', true)"
                        )
                    cursor.execute(
                        f"""
                        CREATE POLICY vaani_tenant_isolation ON {q_tbl}
                        USING ({predicate})
                        WITH CHECK ({predicate});
                        """
                    )
                self.stdout.write(
                    self.style.SUCCESS(f'Applied PostgreSQL FORCE RLS policy on {len(tables)} tenant tables.')
                )
                return

            if options['disable']:
                for tbl in tables:
                    q_tbl = connection.ops.quote_name(tbl)
                    cursor.execute(f'DROP POLICY IF EXISTS vaani_tenant_isolation ON {q_tbl};')
                    cursor.execute(f'ALTER TABLE {q_tbl} NO FORCE ROW LEVEL SECURITY;')
                    cursor.execute(f'ALTER TABLE {q_tbl} DISABLE ROW LEVEL SECURITY;')
                self.stdout.write(self.style.WARNING(f'Disabled PostgreSQL RLS policy on {len(tables)} tenant tables.'))
