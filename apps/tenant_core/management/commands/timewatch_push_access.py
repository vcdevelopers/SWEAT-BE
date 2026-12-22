"""
Register upcoming bookings' QR credentials onto TimeWatch turnstiles (registration half).

Finds confirmed bookings whose class starts within the window and pushes each member's
QR + access window to their branch IN/OUT devices. Idempotent (re-running refreshes).
Device writes require settings.TIMEWATCH_REGISTRATION_ENABLED; --dry-run always just prints.

    # single-booking test (safe):
    python manage.py timewatch_push_access --tenant=sweat --booking=<uuid> --dry-run
    python manage.py timewatch_push_access --tenant=sweat --booking=<uuid>

    # studio-wide sweep (cron every ~10 min), pushes classes starting in the next 45 min:
    python manage.py timewatch_push_access --tenant=sweat --window-min=45
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone


ACTIVE = ['CONFIRMED', 'RESERVED']
PAST_START_GRACE_MIN = 12  # include classes up to ~10m past start (catches last-minute bookings through the :10 cron run)


class Command(BaseCommand):
    help = 'Push upcoming bookings\' QR credentials onto TimeWatch turnstiles, for one tenant.'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', default='sweat')
        parser.add_argument('--window-min', type=int, default=45, help='Push classes starting within N minutes.')
        parser.add_argument('--booking', default=None, help='Push only this booking id (ignores window).')
        parser.add_argument('--member', default=None, help='Filter by member_number or UserProfile id.')
        parser.add_argument('--branch', default=None, help='Filter by branch code, e.g. SWEAT_ANDHERI_WEST.')
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        from apps.master.models_tenant import Tenant
        from apps.tenant_core.context import tenant_database_context
        from config.routers import get_tenant_db_alias

        tenant = Tenant.objects.using('default').filter(slug=options['tenant']).first()
        if not tenant:
            raise CommandError(f"No tenant with slug '{options['tenant']}'.")
        with tenant_database_context(tenant.id):
            self._run(get_tenant_db_alias(), options)

    def _run(self, alias, opts):
        from apps.tenant_core.models_bookings import Booking
        from apps.tenant_core.models_org import Branch
        from apps.tenant_core import services_turnstile_registration as reg_svc

        qs = Booking.objects.using(alias).select_related('occurrence', 'user_profile', 'branch')

        if opts['booking']:
            qs = qs.filter(id=opts['booking'])
        else:
            now = timezone.now()
            # Push classes that start within the window AND up to PAST_START_GRACE_MIN past start,
            # so a last-minute booking made minutes before start is still picked up through the :10 run
            # without re-pushing every 5 minutes for the rest of the class.
            qs = qs.filter(status__in=ACTIVE,
                           occurrence__start_at__gte=now - timedelta(minutes=PAST_START_GRACE_MIN),
                           occurrence__start_at__lte=now + timedelta(minutes=opts['window_min']))
            if opts['member']:
                m = opts['member']
                qs = qs.filter(user_profile__member_number=m) if not _looks_like_uuid(m) else qs.filter(user_profile_id=m)
            if opts['branch']:
                b = Branch.objects.using(alias).filter(code=opts['branch']).order_by('id').first()
                if not b:
                    raise CommandError(f"No branch with code '{opts['branch']}'.")
                qs = qs.filter(branch_id=b.id)

        bookings = list(qs[:1000])
        self.stdout.write(f'{len(bookings)} booking(s) to process (dry_run={opts["dry_run"]})')
        tot = {'pushed': 0, 'failed': 0, 'skipped_disabled': 0}
        for bk in bookings:
            r = reg_svc.push_booking_access(alias, bk, dry_run=opts['dry_run'])
            for k in tot:
                tot[k] += r.get(k, 0)
            self.stdout.write(
                f"  {bk.booking_number} {bk.user_profile.member_number or bk.user_profile_id} "
                f"@ {bk.occurrence.start_at:%Y-%m-%d %H:%M} -> {r}")
        # Trial guests (CRM / website trials). Skipped when a single booking or member is targeted.
        if not opts['booking'] and not opts['member']:
            from apps.tenant_core.models_crm import TrialBooking
            now = timezone.now()
            tq = (TrialBooking.objects.using(alias).select_related('lead')
                  .filter(status__in=reg_svc.TRIAL_ACTIVE_STATUSES,
                          scheduled_start__gte=now - timedelta(minutes=PAST_START_GRACE_MIN),
                          scheduled_start__lte=now + timedelta(minutes=opts['window_min']))
                  .exclude(confirmation_status__in=reg_svc.TRIAL_DEAD_CONFIRMATION)
                  .exclude(branch_id__isnull=True))
            if opts['branch']:
                tq = tq.filter(branch_id=b.id)
            trials = list(tq[:500])
            self.stdout.write(f'{len(trials)} trial(s) to process')
            for tr in trials:
                if reg_svc.trial_has_member_booking(alias, tr):
                    self.stdout.write(f'  trial {tr.id} -> covered by its class booking')
                    continue
                r = reg_svc.push_trial_access(alias, tr, dry_run=opts['dry_run'])
                for k in tot:
                    tot[k] += r.get(k, 0)
                who = (getattr(tr.lead, 'first_name', '') or '') if tr.lead_id else ''
                self.stdout.write(f"  trial {who} @ {tr.scheduled_start:%Y-%m-%d %H:%M} -> {r}")
        self.stdout.write(self.style.SUCCESS(
            f'{"[dry-run] " if opts["dry_run"] else ""}done: {tot}'))


def _looks_like_uuid(s):
    import uuid
    try:
        uuid.UUID(str(s))
        return True
    except (ValueError, TypeError):
        return False
