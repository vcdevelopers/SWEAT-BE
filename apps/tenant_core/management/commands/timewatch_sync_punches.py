"""
Pull TimeWatch (TWAPI) turnstile punches into SWEAT.

GetPunchData is polled for a date window and each punch is upserted into TimeWatchPunch
(idempotent via dedupe_key) — the permanent raw log. Each punch is routed to a branch +
direction via its device serial. When a punch can be attributed to a SWEAT member
(see _resolve_member), an AccessEvent (ENTRY/EXIT) is also written and linked. Unmatched
punches (e.g. legacy iDMS face enrollments we didn't register) are retained for later
reconciliation.

Safe: reads the gateway and writes only our own tables. It does NOT write to any device.

    python manage.py timewatch_sync_punches --tenant=sweat --days=1 --dry-run
    python manage.py timewatch_sync_punches --tenant=sweat --days=1
"""
import hashlib
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone


IST = timezone.get_fixed_timezone(330)


def _dedupe_key(serial, user_id, punch_time_str):
    raw = f'{serial}|{user_id}|{punch_time_str}'
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _parse_punch_time(s):
    """TWAPI PunchTime is device-local (IST), e.g. '2026-12-07T17:52:02'."""
    from django.utils.dateparse import parse_datetime
    dt = parse_datetime(s) if s else None
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = dt.replace(tzinfo=IST)
    return dt


def _resolve_member(alias, tw_user_id):
    """Map a device UserID to a SWEAT UserProfile via the registration ledger.

    Attribution works for members we registered via AddUser (we assigned the UserID and
    recorded it in TimeWatchRegistration). Legacy face-enrolled users (iDMS small-int ids we
    never assigned) have no ledger row and stay unmatched.
    """
    from apps.tenant_core.models_devices import TimeWatchRegistration
    reg = (TimeWatchRegistration.objects.using(alias)
           .filter(tw_user_id=str(tw_user_id))
           .exclude(user_profile__isnull=True)
           .order_by('-created_at')
           .select_related('user_profile')
           .first())
    return reg.user_profile if reg else None


class Command(BaseCommand):
    help = 'Sync TimeWatch turnstile punches into TimeWatchPunch (+ AccessEvent when matched).'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', default='sweat', help='Tenant slug (default: sweat).')
        parser.add_argument('--days', type=int, default=1, help='Days back to sync, inclusive of today (default 1).')
        parser.add_argument('--dry-run', action='store_true', help='Fetch + map but write nothing.')

    def handle(self, *args, **options):
        tenant_slug = options['tenant']
        days = max(1, options['days'])
        dry_run = options['dry_run']

        from apps.master.models_tenant import Tenant
        from apps.tenant_core.context import tenant_database_context
        from config.routers import get_tenant_db_alias
        from apps.tenant_core import services_timewatch

        tenant = Tenant.objects.using('default').filter(slug=tenant_slug).first()
        if not tenant:
            raise CommandError(f"No tenant with slug '{tenant_slug}'.")

        today_ist = timezone.now().astimezone(IST).date()
        from_date = (today_ist - timedelta(days=days - 1)).strftime('%Y-%m-%d')
        to_date = today_ist.strftime('%Y-%m-%d')

        try:
            punches = services_timewatch.get_punch_data(from_date, to_date)
        except services_timewatch.TimeWatchError as exc:
            raise CommandError(f'TWAPI GetPunchData failed: {exc}')

        with tenant_database_context(tenant.id):
            alias = get_tenant_db_alias()
            self._ingest(alias, punches, from_date, to_date, dry_run)

    def _ingest(self, alias, punches, from_date, to_date, dry_run):
        from apps.tenant_core.models_devices import TurnstileDevice, TimeWatchPunch
        from apps.tenant_core.models_attendance import AccessEvent

        # serial -> (device, branch_id, direction)
        serial_map = {}
        for dev in TurnstileDevice.objects.using(alias).filter(is_active=True).exclude(device_serial=''):
            serial_map[dev.device_serial] = (dev, dev.branch_id, dev.direction)

        # Preload existing dedupe keys for idempotency.
        existing = set(
            TimeWatchPunch.objects.using(alias)
            .filter(punch_time__date__gte=from_date, punch_time__date__lte=to_date)
            .values_list('dedupe_key', flat=True)
        )

        total = len(punches)
        new = matched = unmatched = dup = skipped = 0

        for p in punches:
            serial = (p.get('DeviceID') or '').strip()
            user_id = str(p.get('UserID') or '').strip()
            ptime_str = p.get('PunchTime') or ''
            if not serial or not user_id or not ptime_str:
                skipped += 1
                continue
            key = _dedupe_key(serial, user_id, ptime_str)
            if key in existing:
                dup += 1
                continue
            existing.add(key)

            ptime = _parse_punch_time(ptime_str)
            dev, branch_id, direction = serial_map.get(serial, (None, None, 'UNKNOWN'))
            member = _resolve_member(alias, user_id)

            new += 1
            if member:
                matched += 1
            else:
                unmatched += 1

            if dry_run:
                continue

            access_event = None
            if member and branch_id:
                access_event = AccessEvent.objects.using(alias).create(
                    user_profile_id=getattr(member, 'id', None),
                    branch_id=branch_id,
                    event_type=direction if direction in ('ENTRY', 'EXIT') else 'ENTRY',
                    direction=direction if direction in ('ENTRY', 'EXIT') else 'ENTRY',
                    device_reference=serial,
                    provider_reference='TIMEWATCH_TURNSTILE',
                    raw_reference=user_id,
                    event_at=ptime or timezone.now(),
                )

            TimeWatchPunch.objects.using(alias).create(
                device_serial=serial,
                tw_user_id=user_id,
                punch_time=ptime or timezone.now(),
                in_out_mode=str(p.get('InOutMode') or ''),
                verify_mode=str(p.get('VerifyMode') or ''),
                dedupe_key=key,
                device=dev,
                branch_id=branch_id,
                direction=direction if direction in ('ENTRY', 'EXIT') else 'UNKNOWN',
                user_profile_id=getattr(member, 'id', None) if member else None,
                access_event=access_event,
                is_matched=bool(member),
                raw=p,
            )

        self.stdout.write(self.style.SUCCESS(
            f'{"[dry-run] " if dry_run else ""}window {from_date}..{to_date} | '
            f'fetched={total} new={new} (matched={matched}, unmatched={unmatched}) '
            f'dup={dup} skipped={skipped} | devices_mapped={len(serial_map)}'))
