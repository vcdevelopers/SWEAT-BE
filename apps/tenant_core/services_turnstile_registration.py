"""
TimeWatch turnstile registration half — pushes/removes per-booking QR credentials.

Members access gates with a per-class QR only (no face). For each booking we register the
member on their branch's IN+OUT devices via TWAPI AddUser:
  - UserID  = a device id we assign and reuse per member (stored in TimeWatchRegistration).
  - Card    = the booking's deterministic QR token (what the member's app shows).
  - window  = ENTRY readers [class_start - PRE_MIN, class_start + ENTRY_CLOSE_MIN];
              EXIT readers [class_start - PRE_MIN, class_end + POST_MIN] (the device enforces this).

All device writes are gated by settings.TIMEWATCH_REGISTRATION_ENABLED (OFF by default) and
never fire on a dry run. The ledger (TimeWatchRegistration) is the source of truth for
cleanup and for attributing scans back to a member.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import Max
from django.utils import timezone

from . import services_timewatch
from .services_access_control import generate_booking_qr_token, generate_trial_qr_token

logger = logging.getLogger(__name__)

IST = timezone.get_fixed_timezone(330)
PRE_MIN = 10   # open the access window this many minutes before class start
POST_MIN = 30  # ...and keep it this many minutes after class end (members can exit up to 30 min after)
ENTRY_CLOSE_MIN = 6  # ENTRY readers stop admitting this many minutes after class start (no-show cutoff)


def _device_window(dev, start_at, access_from, access_to):
    """Per-reader access window.

    ENTRY readers admit only [start - PRE_MIN, start + ENTRY_CLOSE_MIN] — a member who has
    not scanned in by +ENTRY_CLOSE_MIN is a no-show and the gate no longer lets them in.
    EXIT readers keep the full [start - PRE_MIN, end + POST_MIN] window so a member can always
    scan out (including leaving early), never trapped inside.
    """
    if getattr(dev, 'direction', 'ENTRY') == 'EXIT':
        return access_from, access_to
    return access_from, start_at + timedelta(minutes=ENTRY_CLOSE_MIN)


def _fmt(dt):
    """TWAPI access window format, device-local (IST): 'yyyy-mm-dd HH:mm'."""
    return dt.astimezone(IST).strftime('%Y-%m-%d %H:%M') if dt else None


def _member_name(member):
    user = getattr(member, 'user', None)
    for attr in ('get_full_name',):
        fn = getattr(user, attr, None)
        if callable(fn):
            name = (fn() or '').strip()
            if name:
                return name[:60]
    for obj in (member, user):
        fn = (getattr(obj, 'first_name', '') or '').strip()
        ln = (getattr(obj, 'last_name', '') or '').strip()
        if fn or ln:
            return f'{fn} {ln}'.strip()[:60]
    return (getattr(getattr(member, 'user', None), 'email', '') or str(getattr(member, 'id', '')))[:60]


def assign_tw_user_id(alias, member):
    """Stable device UserID for a member: reuse any existing one, else allocate the next
    integer above the configured base (and above the legacy iDMS small-int range)."""
    from .models_devices import TimeWatchRegistration
    existing = (TimeWatchRegistration.objects.using(alias)
                .filter(user_profile=member).exclude(tw_user_id='')
                .values_list('tw_user_id', flat=True).first())
    if existing:
        return str(existing)
    base = int(getattr(settings, 'TIMEWATCH_USER_ID_BASE', 100001))
    agg = TimeWatchRegistration.objects.using(alias).aggregate(m=Max('tw_user_id'))
    top = 0
    if agg['m'] and str(agg['m']).isdigit():
        top = int(agg['m'])
    return str(max(base, top + 1))


def _branch_devices(alias, branch_id):
    from .models_devices import TurnstileDevice
    return list(TurnstileDevice.objects.using(alias)
                .filter(branch_id=branch_id, is_active=True).exclude(device_serial=''))


def push_booking_access(alias, booking, dry_run=False):
    """Register a booking's QR on its branch IN+OUT devices. Returns a result dict.
    Writes to hardware only when TIMEWATCH_REGISTRATION_ENABLED and not dry_run."""
    from .models_devices import TimeWatchRegistration

    enabled = bool(getattr(settings, 'TIMEWATCH_REGISTRATION_ENABLED', False))
    occ = booking.occurrence
    member = booking.user_profile
    devices = _branch_devices(alias, booking.branch_id)
    result = {'booking': str(booking.id), 'devices': len(devices), 'pushed': 0, 'failed': 0, 'skipped_disabled': 0}
    if not devices:
        result['note'] = 'no active devices with serials at branch'
        return result

    tw_user_id = assign_tw_user_id(alias, member)
    card = generate_booking_qr_token(str(booking.id), settings.SECRET_KEY)
    name = _member_name(member)
    access_from = occ.start_at - timedelta(minutes=PRE_MIN)
    access_to = occ.end_at + timedelta(minutes=POST_MIN)

    for dev in devices:
        dev_from, dev_to = _device_window(dev, occ.start_at, access_from, access_to)
        if dry_run:
            logger.info('[dry-run] AddUser uid=%s card=%s… dev=%s(%s) window=%s..%s',
                        tw_user_id, card[:6], dev.device_serial, dev.direction, _fmt(dev_from), _fmt(dev_to))
            result['pushed'] += 1
            continue

        reg, _ = TimeWatchRegistration.objects.using(alias).get_or_create(
            booking=booking, device=dev,
            defaults=dict(user_profile=member, branch_id=booking.branch_id),
        )
        reg.user_profile = member
        reg.branch_id = booking.branch_id
        reg.tw_user_id = tw_user_id
        reg.card = card
        reg.access_from = dev_from
        reg.access_to = dev_to

        if not enabled:
            reg.status = 'PENDING'
            reg.last_error = 'TIMEWATCH_REGISTRATION_ENABLED is off'
            reg.save(using=alias)
            result['skipped_disabled'] += 1
            continue

        try:
            services_timewatch.add_user(
                user_id=tw_user_id, name=name, device_id=dev.device_serial,
                access_from=_fmt(dev_from), access_to=_fmt(dev_to), card=card,
            )
            reg.status = 'PUSHED'
            reg.pushed_at = timezone.now()
            reg.last_error = ''
            result['pushed'] += 1
        except services_timewatch.TimeWatchError as exc:
            reg.status = 'FAILED'
            reg.last_error = str(exc)[:500]
            result['failed'] += 1
        reg.save(using=alias)

    return result


# Trial guests (CRM / website trials, usually no app account) get gate access with the trial QR
# the guest is sent. App trials also create a TRIAL Booking, which push_booking_access covers.
TRIAL_ACTIVE_STATUSES = ['BOOKED', 'CONFIRMED', 'ATTENDED', 'CONVERTED']
TRIAL_DEAD_CONFIRMATION = ['CANCELLED', 'DECLINED']


def trial_has_member_booking(alias, trial):
    """True when the same person already has a live class Booking for this trial's class."""
    if not trial.user_profile_id or not trial.class_occurrence_id:
        return False
    from .models_bookings import Booking
    return Booking.objects.using(alias).filter(
        user_profile_id=trial.user_profile_id, occurrence_id=trial.class_occurrence_id,
        status__in=['CONFIRMED', 'RESERVED']).exists()


def assign_trial_tw_user_id(alias, trial):
    """Device UserID for a trial: one per trial (a guest with two trials keeps both QRs working);
    re-pushing the same trial reuses its id."""
    from .models_devices import TimeWatchRegistration
    existing = (TimeWatchRegistration.objects.using(alias)
                .filter(trial_booking=trial).exclude(tw_user_id='')
                .values_list('tw_user_id', flat=True).first())
    if existing:
        return str(existing)
    base = int(getattr(settings, 'TIMEWATCH_USER_ID_BASE', 100001))
    agg = TimeWatchRegistration.objects.using(alias).aggregate(m=Max('tw_user_id'))
    top = int(agg['m']) if agg['m'] and str(agg['m']).isdigit() else 0
    return str(max(base, top + 1))


def _trial_window(alias, trial):
    """Returns (class_start, access_from, access_to) — start is needed for the ENTRY cap."""
    start, end = trial.scheduled_start, trial.scheduled_end
    if trial.class_occurrence_id:
        from .models_bookings import ClassOccurrence
        occ = ClassOccurrence.objects.using(alias).filter(id=trial.class_occurrence_id).first()
        if occ:
            start, end = occ.start_at, occ.end_at
    return start, start - timedelta(minutes=PRE_MIN), (end or start + timedelta(hours=1)) + timedelta(minutes=POST_MIN)


def push_trial_access(alias, trial, dry_run=False):
    """Register a trial guest's QR on the trial branch's IN+OUT devices. Same rules as bookings."""
    from .models_devices import TimeWatchRegistration

    enabled = bool(getattr(settings, 'TIMEWATCH_REGISTRATION_ENABLED', False))
    devices = _branch_devices(alias, trial.branch_id)
    result = {'trial': str(trial.id), 'devices': len(devices), 'pushed': 0, 'failed': 0, 'skipped_disabled': 0}
    if not devices:
        result['note'] = 'no active devices with serials at branch'
        return result

    tw_user_id = assign_trial_tw_user_id(alias, trial)
    card = generate_trial_qr_token(str(trial.id), settings.SECRET_KEY)
    lead = trial.lead
    name = (f"{getattr(lead, 'first_name', '') or ''} {getattr(lead, 'last_name', '') or ''}".strip()
            or 'Trial guest')[:60]
    start_at, access_from, access_to = _trial_window(alias, trial)

    for dev in devices:
        dev_from, dev_to = _device_window(dev, start_at, access_from, access_to)
        if dry_run:
            logger.info('[dry-run] AddUser trial uid=%s card=%s… dev=%s(%s) window=%s..%s',
                        tw_user_id, card[:6], dev.device_serial, dev.direction, _fmt(dev_from), _fmt(dev_to))
            result['pushed'] += 1
            continue

        reg, _ = TimeWatchRegistration.objects.using(alias).get_or_create(
            trial_booking=trial, device=dev,
            defaults=dict(user_profile_id=trial.user_profile_id, branch_id=trial.branch_id),
        )
        reg.user_profile_id = trial.user_profile_id
        reg.branch_id = trial.branch_id
        reg.tw_user_id = tw_user_id
        reg.card = card
        reg.access_from = dev_from
        reg.access_to = dev_to

        if not enabled:
            reg.status = 'PENDING'
            reg.last_error = 'TIMEWATCH_REGISTRATION_ENABLED is off'
            reg.save(using=alias)
            result['skipped_disabled'] += 1
            continue

        try:
            services_timewatch.add_user(
                user_id=tw_user_id, name=name, device_id=dev.device_serial,
                access_from=_fmt(dev_from), access_to=_fmt(dev_to), card=card,
            )
            reg.status = 'PUSHED'
            reg.pushed_at = timezone.now()
            reg.last_error = ''
            result['pushed'] += 1
        except services_timewatch.TimeWatchError as exc:
            reg.status = 'FAILED'
            reg.last_error = str(exc)[:500]
            result['failed'] += 1
        reg.save(using=alias)

    return result


def remove_registration(alias, reg, dry_run=False):
    """DeleteUser for one ledger row and mark it REMOVED."""
    enabled = bool(getattr(settings, 'TIMEWATCH_REGISTRATION_ENABLED', False))
    serial = reg.device.device_serial if reg.device_id else None
    if dry_run:
        logger.info('[dry-run] DeleteUser uid=%s dev=%s', reg.tw_user_id, serial)
        return True
    if enabled and serial:
        try:
            services_timewatch.delete_user(user_id=reg.tw_user_id, device_id=serial)
        except services_timewatch.TimeWatchError as exc:
            reg.status = 'FAILED'
            reg.last_error = str(exc)[:500]
            reg.save(using=alias)
            return False
    reg.status = 'REMOVED'
    reg.removed_at = timezone.now()
    reg.save(using=alias)
    return True
