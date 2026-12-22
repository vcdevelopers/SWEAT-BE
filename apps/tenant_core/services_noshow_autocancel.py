"""
Access-control no-show detector ("+N minute" rule).

Spec (09. SweatF Access Control Functions, 4.1): a booked member who has NOT scanned
in by class start + N minutes (default 6) is a No-Show.

This runs in three modes so enforcement can be rolled out safely:

    report  (default, shadow) : detect + log only. NO database change, NO member impact.
                                Use this first to prove every booked member's gate scan
                                actually lands within the cutoff before anything is enforced.
    mark                      : mark the booking NO_SHOW + write an AttendanceRecord and a
                                BookingStatusHistory entry. NO session charge, NO no-show
                                counter increment, NO booking restriction. ("mark + report")
    charge                    : full enforcement via record_attendance() — penalty rule
                                deduction + restriction threshold (only when an ACTIVE
                                AttendancePolicySet / AttendancePenaltyRule is configured).

Safeguards against false no-shows:
  * Before flagging a member, their legacy check-ins are re-pulled once per run, so a member
    who physically scanned (but whose check-in has not yet synced into reos) is not flagged.
  * Self-heal: a booking previously SYSTEM-marked NO_SHOW that later shows a SUCCESSFUL
    check-in (late sync) is flipped back to COMPLETED.
"""
import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

# Only real seats can become a physical no-show. RESERVED (provisional cart) bookings are
# handled by the unpaid/unconfirmed auto-cancel, not here.
BOOKED_STATUSES = ['CONFIRMED', 'BOOKED']

MODES = ('report', 'mark', 'charge')


def _checkin_record(alias, booking):
    from .models_attendance import AttendanceRecord
    return AttendanceRecord.objects.using(alias).filter(booking=booking).first()


def _legacy_resync(alias, user_profile):
    """Pull the member's legacy check-ins so a real attendee is never falsely flagged."""
    try:
        ref = (getattr(user_profile, 'legacy_reference', None) or '')
        if ref.startswith('user:'):
            luid = int(ref.split(':', 1)[1])
            from .services_legacy_live_sync import sync_member_attendance_from_legacy
            sync_member_attendance_from_legacy(luid, alias)
            return True
    except Exception:
        pass
    return False


def _member_label(up):
    if not up:
        return 'member=?'
    name = f"{(up.first_name_snapshot or '').strip()} {(up.last_name_snapshot or '').strip()}".strip()
    return f"{up.member_number or up.id}" + (f" ({name})" if name else "")


def _mark_no_show_light(alias, booking, rec, occ, now):
    """Mark NO_SHOW + AttendanceRecord + history. No counters / penalty / restriction."""
    from .models_attendance import AttendanceRecord
    from .models_bookings import BookingStatusHistory
    with transaction.atomic(using=alias):
        old = booking.status
        booking.status = 'NO_SHOW'
        booking.save(using=alias, update_fields=['status', 'updated_at'])
        if not rec:
            AttendanceRecord.objects.using(alias).create(
                booking=booking,
                user_profile=booking.user_profile,
                branch=booking.branch,
                occurrence=occ,
                status='NO_SHOW',
                check_in_status='NOT_ATTEMPTED',
                check_in_method='SYSTEM',
                no_show_evaluated_at=now,
            )
        else:
            rec.status = 'NO_SHOW'
            rec.check_in_status = 'NOT_ATTEMPTED'
            rec.no_show_evaluated_at = now
            rec.save(using=alias, update_fields=['status', 'check_in_status', 'no_show_evaluated_at', 'updated_at'])
        try:
            BookingStatusHistory.objects.using(alias).create(
                booking=booking,
                from_status=old,
                to_status='NO_SHOW',
                reason_code='ACCESS_CONTROL_PLUS_N_NO_SHOW',
                reason_text='Auto no-show: not scanned in by access-control cutoff (mark-and-report; no charge).',
                changed_at=now,
            )
        except Exception:
            pass


def _heal_to_completed(alias, booking, rec, now):
    booking.status = 'COMPLETED'
    booking.completed_at = (rec.check_in_at if rec else None) or now
    booking.save(using=alias, update_fields=['status', 'completed_at', 'updated_at'])


def process_plus_n_no_shows(alias, *, cutoff_min=6, lookback_min=180, mode='report',
                            dry_run=False, now=None, emit=None):
    """
    Evaluate class occurrences whose start + cutoff_min has passed within the lookback window
    and flag booked members with no successful check-in. Returns a summary dict.
    """
    from .models_classes import ClassOccurrence
    from .models_bookings import Booking

    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")

    now = now or timezone.now()
    emit = emit or (lambda m: logger.info(m))

    win_lo = now - timedelta(minutes=lookback_min)
    start_before = now - timedelta(minutes=cutoff_min)  # start + cutoff <= now

    occs = (
        ClassOccurrence.objects.using(alias)
        .filter(start_at__gte=win_lo, start_at__lte=start_before, end_at__gte=win_lo)
        .select_related('class_template', 'branch')
        .order_by('start_at')
    )

    s = {'occurrences': 0, 'checked': 0, 'no_show': 0, 'attended': 0,
         'skipped_non_booked': 0, 'healed': 0, 'mode': mode, 'dry_run': dry_run, 'cutoff_min': cutoff_min}

    for occ in occs:
        bks = list(
            Booking.objects.using(alias)
            .filter(occurrence=occ)
            .select_related('user_profile', 'branch', 'membership', 'entitlement')
        )
        if not bks:
            continue
        s['occurrences'] += 1
        cls_name = occ.class_template.name if occ.class_template else 'Class'
        br_name = occ.branch.name if occ.branch else '?'
        resynced = set()

        for b in bks:
            rec = _checkin_record(alias, b)

            # Self-heal a prior SYSTEM no-show that now has a real scan.
            if b.status == 'NO_SHOW' and rec and rec.check_in_status == 'SUCCESSFUL':
                s['healed'] += 1
                emit(f"HEAL   occ={occ.id} {cls_name}@{br_name} {_member_label(b.user_profile)} booking={b.id} -> COMPLETED (late scan)")
                if mode != 'report' and not dry_run:
                    _heal_to_completed(alias, b, rec, now)
                continue

            if b.status not in BOOKED_STATUSES:
                s['skipped_non_booked'] += 1
                continue

            s['checked'] += 1

            if rec and rec.check_in_status == 'SUCCESSFUL':
                s['attended'] += 1
                continue

            # Safeguard: re-pull this member's legacy check-ins once, then re-check.
            up = b.user_profile
            if up and up.id not in resynced:
                resynced.add(up.id)
                if _legacy_resync(alias, up):
                    rec = _checkin_record(alias, b)
                    if rec and rec.check_in_status == 'SUCCESSFUL':
                        s['attended'] += 1
                        continue

            # No scan by cutoff -> no-show.
            s['no_show'] += 1
            emit(f"NOSHOW occ={occ.id} {cls_name}@{br_name} start={timezone.localtime(occ.start_at).strftime('%H:%M')} "
                 f"{_member_label(up)} booking={b.id}")

            if dry_run or mode == 'report':
                continue

            if mode == 'mark':
                _mark_no_show_light(alias, b, rec, occ, now)
            elif mode == 'charge':
                from .services_bookings import BookingWaitlistAttendanceService
                BookingWaitlistAttendanceService.record_attendance(
                    booking=b, status='NO_SHOW', check_in_method='SYSTEM', db_alias=alias,
                )

    return s
