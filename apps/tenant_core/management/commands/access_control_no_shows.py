"""
Access-control no-show job ("+N minute" rule).

A booked member who has not scanned in by class start + N minutes (default 6) is a No-Show.
Rolls out safely via --mode: report (shadow, no change) -> mark (mark + report, no charge)
-> charge (full enforcement). See apps/tenant_core/services_noshow_autocancel.py.

    # shadow (prove scans land first; no member impact), cron every 2 min:
    python manage.py access_control_no_shows --tenant=sweat --cutoff-min=6 --mode=report

    # mark + report (flip NO_SHOW, no session charge/restriction):
    python manage.py access_control_no_shows --tenant=sweat --cutoff-min=6 --mode=mark

    # full enforcement (needs an active AttendancePolicySet + penalty rule):
    python manage.py access_control_no_shows --tenant=sweat --cutoff-min=6 --mode=charge
"""
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone


class Command(BaseCommand):
    help = 'Mark booked members who did not scan in by class start + N minutes as No-Show.'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', default='sweat')
        parser.add_argument('--cutoff-min', type=int, default=6, help='No-show cutoff: start + N minutes.')
        parser.add_argument('--lookback-min', type=int, default=180, help='Only evaluate classes whose start is within the last N minutes.')
        parser.add_argument('--mode', default='report', choices=['report', 'mark', 'charge'])
        parser.add_argument('--dry-run', action='store_true', help='Detect + report only, never write (same as --mode=report).')

    def handle(self, *args, **options):
        from apps.master.models_tenant import Tenant
        from apps.tenant_core.context import tenant_database_context
        from config.routers import get_tenant_db_alias

        tenant = Tenant.objects.using('default').filter(slug=options['tenant']).first()
        if not tenant:
            raise CommandError(f"No tenant with slug '{options['tenant']}'.")

        with tenant_database_context(tenant.id):
            from apps.tenant_core.services_noshow_autocancel import process_plus_n_no_shows
            alias = get_tenant_db_alias()
            ts = timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')
            summary = process_plus_n_no_shows(
                alias,
                cutoff_min=options['cutoff_min'],
                lookback_min=options['lookback_min'],
                mode=options['mode'],
                dry_run=options['dry_run'],
                emit=lambda m: self.stdout.write(m),
            )
            self.stdout.write(
                f"[{ts}] done mode={summary['mode']} dry_run={summary['dry_run']} cutoff={summary['cutoff_min']}m "
                f"occ={summary['occurrences']} checked={summary['checked']} "
                f"no_show={summary['no_show']} attended={summary['attended']} healed={summary['healed']}"
            )
