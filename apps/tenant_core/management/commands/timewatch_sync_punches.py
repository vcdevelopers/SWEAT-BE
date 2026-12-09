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
from django.db import IntegrityError, transaction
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


def _find_class_booking(alias, member, branch_id, ptime):
    """The member's class booking at this branch that the punch belongs to: a live booking whose
    class runs from 60 min before start to its end (+15 min). Nearest start wins."""
    from apps.tenant_core.models_bookings import Booking
    if not member or not branch_id or not ptime:
        return None
    cands = (Booking.objects.using(alias)
             .filter(user_profile=member, branch_id=branch_id,
                     status__in=['CONFIRMED', 'RESERVED', 'COMPLETED'],
                     occurrence__start_at__gte=ptime - timedelta(hours=3),
                     occurrence__start_at__lte=ptime + timedelta(minutes=60))
             .select_related('occurrence__class_template', 'occurrence__branch__organization', 'branch__organization'))
    best, best_gap = None, None
    for b in cands:
        occ = b.occurrence
        start = occ.start_at
        end = occ.end_at or (start + timedelta(minutes=60))
        if not (start - timedelta(minutes=60) <= ptime <= end + timedelta(minutes=15)):
            continue
        gap = abs((start - ptime).total_seconds())
        if best is None or gap < best_gap:
            best, best_gap = b, gap
    return best


def _record_gate_event(alias, member, branch_id, direction, serial, user_id, ptime):
    """Write the gate ENTRY/EXIT. When it belongs to a class booking, go through the shared
    access-event service so attendance is auto-marked on ENTRY (PRESENT/LATE by grace period)
    and checked out on EXIT -- same as the front-desk scan. Returns the AccessEvent."""
    from apps.tenant_core.models_attendance import AccessEvent, AttendanceRecord
    from apps.tenant_core.models_org import Branch
    from apps.tenant_core.services_bookings import BookingWaitlistAttendanceService
    direction = direction if direction in ('ENTRY', 'EXIT') else 'ENTRY'
    booking = _find_class_booking(alias, member, branch_id, ptime)
    if booking is not None:
        try:
            ev = BookingWaitlistAttendanceService.log_access_event(
                user_profile=member, branch=Branch.objects.using(alias).get(id=branch_id),
                event_type=direction, direction=direction, booking=booking,
                device_reference=serial, provider_reference='TIMEWATCH_TURNSTILE',
                scanned_at=ptime, db_alias=alias,
            )
            if ev.raw_reference != user_id:
                AccessEvent.objects.using(alias).filter(id=ev.id).update(raw_reference=user_id)
            if direction == 'ENTRY' and ev.event_type == 'ENTRY':
                # record_attendance stamps "now"; use the real gate time (sync runs every 10 min).
                AttendanceRecord.objects.using(alias).filter(booking=booking).update(check_in_at=ptime)
            return ev
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning('TimeWatch auto-attendance failed for booking %s: %s', booking.id, exc)
    return AccessEvent.objects.using(alias).create(
        user_profile_id=getattr(member, 'id', None),
        branch_id=branch_id,
        booking=booking,
        event_type=direction,
        direction=direction,
        device_reference=serial,
        provider_reference='TIMEWATCH_TURNSTILE',
        raw_reference=user_id,
        event_at=ptime or timezone.now(),
    )


class Command(BaseCommand):
    help = 'Sync TimeWatch turnstile punches into TimeWatchPunch (+ AccessEvent when matched).'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', default='sweat', help='Tenant slug (default: sweat).')
        parser.add_argument('--days', type=int, default=1, help='Days back to sync, inclusive of today (default 1).')
        parser.add_argument('--dry-run', action='store_true', help='Fetch + map but write nothing.')
        parser.add_argument('--relink-days', type=int, default=0,
                            help='Instead of fetching: link already-synced gate punches of the last N days '
                                 'to class bookings and mark attendance (with --dry-run: report only).')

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

        if options.get('relink_days'):
            with tenant_database_context(tenant.id):
                self._relink(get_tenant_db_alias(), options['relink_days'], dry_run)
            return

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

        # Preload existing dedupe keys for idempotency -- by key, not by date: punch_time is stored
        # in UTC, so an IST early-morning punch falls on the previous UTC date and was missed,
        # re-inserted, and crashed the whole run on the unique constraint.
        all_keys = [
            _dedupe_key((p.get('DeviceID') or '').strip(), str(p.get('UserID') or '').strip(), p.get('PunchTime') or '')
            for p in punches
        ]
        existing = set()
        for i in range(0, len(all_keys), 500):
            existing.update(
                TimeWatchPunch.objects.using(alias)
                .filter(dedupe_key__in=all_keys[i:i + 500])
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

            # One punch per transaction: save the raw punch first (unique dedupe_key), and only then
            # write the gate event / attendance, so a duplicate can never create a second event or
            # abort the rest of the run.
            try:
                with transaction.atomic(using=alias):
                    punch = TimeWatchPunch.objects.using(alias).create(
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
                        access_event=None,
                        is_matched=bool(member),
                        raw=p,
                    )
                    if member and branch_id:
                        punch.access_event = _record_gate_event(alias, member, branch_id, direction, serial,
                                                                user_id, ptime or timezone.now())
                        punch.save(using=alias, update_fields=['access_event'])
            except IntegrityError:
                dup += 1
                new -= 1
                if member:
                    matched -= 1
                else:
                    unmatched -= 1

        self.stdout.write(self.style.SUCCESS(
            f'{"[dry-run] " if dry_run else ""}window {from_date}..{to_date} | '
            f'fetched={total} new={new} (matched={matched}, unmatched={unmatched}) '
            f'dup={dup} skipped={skipped} | devices_mapped={len(serial_map)}'))

    def _relink(self, alias, days, dry_run):
        """Backfill: gate events synced before auto-attendance existed have no booking."""
        from apps.tenant_core.models_attendance import AccessEvent, AttendanceRecord
        from apps.tenant_core.models_devices import TimeWatchPunch
        since = timezone.now() - timedelta(days=days)
        evs = (AccessEvent.objects.using(alias)
               .filter(provider_reference='TIMEWATCH_TURNSTILE', booking__isnull=True,
                       user_profile__isnull=False, event_at__gte=since)
               .order_by('event_at'))
        linked = marked = 0
        for ev in evs:
            b = _find_class_booking(alias, ev.user_profile, ev.branch_id, ev.event_at)
            if not b:
                continue
            linked += 1
            already = AttendanceRecord.objects.using(alias).filter(
                booking=b, status__in=['PRESENT', 'LATE', 'LATE_SHOW', 'ATTENDED']).exists()
            will_mark = ev.direction == 'ENTRY' and not already
            marked += int(will_mark)
            self.stdout.write(f"{'[dry-run] ' if dry_run else ''}{ev.event_at:%Y-%m-%d %H:%M} {ev.direction} "
                              f"{b.booking_number} {b.status}{' -> mark attendance' if will_mark else ''}")
            if dry_run:
                continue
            new_ev = _record_gate_event(alias, ev.user_profile, ev.branch_id, ev.direction,
                                        ev.device_reference, ev.raw_reference, ev.event_at)
            TimeWatchPunch.objects.using(alias).filter(access_event=ev).update(access_event=new_ev)
            ev.delete(using=alias)
        self.stdout.write(self.style.SUCCESS(
            f"{'[dry-run] ' if dry_run else ''}relink last {days}d: events={evs.count() if dry_run else '-'} "
            f"linked={linked} attendance_marked={marked}"))
