"""
Remove expired/cancelled turnstile registrations (registration-half cleanup).

A pushed registration is removed once its access window has ended (class_end + grace), or if
its booking was cancelled. Because a member shares ONE device UserID across their bookings,
we only call DeleteUser when the member has no other still-active registration on that device
(so back-to-back classes keep access). Device writes require TIMEWATCH_REGISTRATION_ENABLED;
--dry-run always just prints.

    python manage.py timewatch_cleanup_access --tenant=sweat --grace-min=30 --dry-run
    python manage.py timewatch_cleanup_access --tenant=sweat --grace-min=30
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone


class Command(BaseCommand):
    help = 'Remove expired/cancelled TimeWatch registrations, for one tenant.'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', default='sweat')
        parser.add_argument('--grace-min', type=int, default=30, help='Remove this many minutes after class end.')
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
        from apps.tenant_core.models_devices import TimeWatchRegistration
        from apps.tenant_core import services_turnstile_registration as reg_svc

        now = timezone.now()
        cutoff = now - timedelta(minutes=opts['grace_min'])

        candidates = list(
            TimeWatchRegistration.objects.using(alias)
            .filter(status='PUSHED')
            .filter(Q(access_to__lt=cutoff) | Q(booking__status='CANCELLED')
                    | Q(trial_booking__status__in=['CANCELLED', 'RESCHEDULED', 'NO_SHOW'])
                    | Q(trial_booking__confirmation_status__in=['CANCELLED', 'DECLINED']))
            .select_related('device', 'booking')
        )
        self.stdout.write(f'{len(candidates)} expired/cancelled registration(s) (dry_run={opts["dry_run"]})')

        removed = kept_backtoback = 0
        for reg in candidates:
            # Shared device UserID: keep the device user if another active reg still needs it.
            still_active = (TimeWatchRegistration.objects.using(alias)
                            .filter(tw_user_id=reg.tw_user_id, device_id=reg.device_id, status='PUSHED')
                            .filter(access_to__gte=cutoff)
                            .exclude(id=reg.id)
                            .exclude(booking__status='CANCELLED')
                            .exclude(trial_booking__status__in=['CANCELLED', 'RESCHEDULED', 'NO_SHOW'])
                            .exclude(trial_booking__confirmation_status__in=['CANCELLED', 'DECLINED'])
                            .exists())
            if still_active:
                # Mark this row done but do NOT DeleteUser — the member has a later class on this device.
                if not opts['dry_run']:
                    reg.status = 'REMOVED'
                    reg.removed_at = now
                    reg.save(using=alias)
                kept_backtoback += 1
                continue
            reg_svc.remove_registration(alias, reg, dry_run=opts['dry_run'])
            removed += 1

        self.stdout.write(self.style.SUCCESS(
            f'{"[dry-run] " if opts["dry_run"] else ""}done: deleted_from_device={removed} '
            f'kept_for_back_to_back={kept_backtoback}'))
