"""
Trial follow-through: every trial ends up marked ATTENDED or NO_SHOW, and the rep is told.

1. Evening reminder (from 20:00 IST): each rep gets one notification listing today's trials on
   their leads that are still not marked attended / no-show.
2. Next-day close-out: a trial whose session ended before today (IST) and is still BOOKED or
   CONFIRMED is closed automatically:
     - ATTENDED when there is proof the person came: a class attendance record for their trial
       booking, or a gate ENTRY scan with their trial QR;
     - otherwise NO_SHOW. Marking no-show runs the normal CRM flow, which moves the lead to No Show
       and creates an urgent "follow up and rebook" task for the lead owner. No message is sent to
       the lead.
Both steps are idempotent.
"""
import logging
from collections import defaultdict
from datetime import datetime, time, timedelta

from django.utils import timezone

logger = logging.getLogger(__name__)

IST = timezone.get_fixed_timezone(330)
OPEN_TRIAL_STATUSES = ('BOOKED', 'CONFIRMED', 'SCHEDULED')
REMINDER_HOUR_IST = 20
STALE_FOLLOWUP_DAYS = 14
AUTO_CLOSE_NOTE = 'Closed automatically the next day: attendance was not marked by staff.'


def _today_start_ist(now=None):
    now = now or timezone.now()
    d = now.astimezone(IST).date()
    return datetime.combine(d, time.min, tzinfo=IST)


def _session_window(alias, trial):
    from .models_classes import ClassOccurrence
    start, end = trial.scheduled_start, trial.scheduled_end
    if trial.class_occurrence_id:
        occ = ClassOccurrence.objects.using(alias).filter(id=trial.class_occurrence_id).first()
        if occ:
            start, end = occ.start_at, occ.end_at
    if start and not end:
        end = start + timedelta(hours=1)
    return start, end


def attendance_evidence(alias, trial):
    """Why we believe the person came, or None."""
    from .models_attendance import AttendanceRecord
    from .models_bookings import Booking
    from .models_devices import TimeWatchRegistration, TimeWatchPunch, TurnstileDevice

    start, end = _session_window(alias, trial)
    if trial.user_profile_id and trial.class_occurrence_id:
        bk_ids = list(Booking.objects.using(alias).filter(
            user_profile_id=trial.user_profile_id, occurrence_id=trial.class_occurrence_id,
        ).values_list('id', flat=True))
        if bk_ids and AttendanceRecord.objects.using(alias).filter(
            booking_id__in=bk_ids, status__in=['PRESENT', 'LATE', 'LATE_SHOW', 'ATTENDED'],
        ).exists():
            return 'class attendance record'
    if start:
        uids = set(TimeWatchRegistration.objects.using(alias).filter(trial_booking=trial)
                   .exclude(tw_user_id='').values_list('tw_user_id', flat=True))
        if uids:
            entry_serials = list(TurnstileDevice.objects.using(alias).filter(direction='ENTRY')
                                 .exclude(device_serial='').values_list('device_serial', flat=True))
            if TimeWatchPunch.objects.using(alias).filter(
                tw_user_id__in=uids, device_serial__in=entry_serials,
                punch_time__gte=start - timedelta(minutes=30), punch_time__lte=end,
            ).exists():
                return 'gate entry scan'
    return None


def close_unmarked_trials(alias, now=None, dry_run=False, limit=None):
    """Close trials whose session ended before today (IST) and were never marked."""
    from .models_crm import TrialBooking
    from .services_crm import CRMLeadService
    now = now or timezone.now()
    cutoff = _today_start_ist(now)
    qs = (TrialBooking.objects.using(alias)
          .filter(status__in=OPEN_TRIAL_STATUSES, scheduled_start__lt=cutoff)
          .exclude(confirmation_status__in=['CANCELLED', 'DECLINED'])
          .select_related('lead', 'lead__organization', 'branch')
          .order_by('scheduled_start'))
    if limit:
        qs = qs[:limit]
    res = {'checked': 0, 'attended': 0, 'no_show': 0, 'skipped': 0, 'errors': 0, 'items': []}
    for t in qs:
        start, end = _session_window(alias, t)
        if end and end >= cutoff:
            continue
        res['checked'] += 1
        # a newer active trial replaced this one: leave it to that one
        if TrialBooking.objects.using(alias).filter(rescheduled_from=t, status__in=OPEN_TRIAL_STATUSES).exists():
            res['skipped'] += 1
            continue
        why = attendance_evidence(alias, t)
        outcome = 'ATTENDED' if why else 'NO_SHOW'
        res['items'].append((str(t.id), t.lead.first_name if t.lead else '', start, outcome, why or ''))
        if dry_run:
            res['attended' if why else 'no_show'] += 1
            continue
        try:
            if why:
                t = CRMLeadService.mark_trial_attended(
                    t, notes=f'Marked attended automatically ({why}).', actor_user=None,
                    allow_override=True, skip_window_validation=True, db_alias=alias)
                res['attended'] += 1
            else:
                t = CRMLeadService.mark_trial_no_show(
                    t, notes=AUTO_CLOSE_NOTE, actor_user=None, allow_override=True, db_alias=alias)
                res['no_show'] += 1
            # a trial from weeks ago: don't hand the rep a stale "urgent" task
            task = getattr(t, '_generated_followup', None)
            if task is not None and start and start < now - timedelta(days=STALE_FOLLOWUP_DAYS) and task.status == 'PENDING':
                task.status = 'CANCELLED'
                task.outcome = ((task.outcome or '') + '\nClosed: trial was more than 14 days ago when it was closed automatically.').strip()
                task.save(using=alias, update_fields=['status', 'outcome', 'updated_at'])
                res['stale_followups_closed'] = res.get('stale_followups_closed', 0) + 1
        except Exception as exc:
            res['errors'] += 1
            logger.warning('Trial %s could not be closed automatically: %s', t.id, exc)
    return res


def remind_unmarked_trials(alias, now=None, dry_run=False):
    """One evening notification per rep: today's trials on their leads still not marked."""
    from .models_crm import TrialBooking
    from .services_crm import send_in_app_notification
    now = now or timezone.now()
    local = now.astimezone(IST)
    if local.hour < REMINDER_HOUR_IST:
        return {'sent': 0, 'note': 'before reminder time'}
    day_start = _today_start_ist(now)
    trials = (TrialBooking.objects.using(alias)
              .filter(status__in=OPEN_TRIAL_STATUSES, scheduled_start__gte=day_start, scheduled_start__lt=now)
              .exclude(confirmation_status__in=['CANCELLED', 'DECLINED'])
              .select_related('lead', 'lead__assigned_sales_user', 'lead__organization'))
    per_rep = defaultdict(list)
    for t in trials:
        rep = t.lead.assigned_sales_user if t.lead else None
        if rep is not None and (rep.status or '').upper() == 'ACTIVE':
            per_rep[rep].append(t)
    sent = 0
    for rep, items in per_rep.items():
        names = ', '.join(sorted({(t.lead.first_name or '').strip() or 'lead' for t in items})[:5])
        n = len(items)
        if dry_run:
            sent += 1
            continue
        send_in_app_notification(
            organization=items[0].lead.organization,
            user=rep,
            notification_type='TRIAL_OUTCOME_REMINDER',
            title=f"Mark {n} trial{'s' if n != 1 else ''} from today",
            message=(f"{names}{' and more' if n > 5 else ''}: mark attended or no-show. "
                     "Trials not marked by tomorrow are closed as no-show automatically."),
            deep_link='/crm/leads?scope=MY_DAY&bucket=TRIALS',
            idempotency_key=f"trial-outcome-reminder:{rep.id}:{local.date().isoformat()}",
            db_alias=alias,
        )
        sent += 1
    return {'sent': sent, 'reps': len(per_rep)}
