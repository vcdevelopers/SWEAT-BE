"""
Django Management Command: reconcile_membership_freezes

Keeps MembershipFreeze records and membership freeze-status in sync with the calendar,
so the member app stops showing a "freeze" once the window has ended. Needed because the
only existing reconciler (MembershipLifecycleService.auto_sync_freeze_status) runs lazily
on a member's next booking, so a freeze on a member who is not booking never advances and
the membership-detail API keeps returning it as active_freeze (it keys on status, ignoring
dates).

Conservative by default — it only:
  1. Marks SCHEDULED/ACTIVE freezes whose window has already ENDED (freeze_until < today)
     as COMPLETED.
  2. Restores a membership to ACTIVE when it is FROZEN but has no live freeze window
     covering today.

It does NOT auto-activate scheduled freezes (SCHEDULED -> ACTIVE + membership FROZEN);
that would newly block members who are mid-window but still booking. Pass --activate to
enable that step as well.

Usage:
    python manage.py reconcile_membership_freezes            # tenant "sweat"
    python manage.py reconcile_membership_freezes --all
    python manage.py reconcile_membership_freezes --dry-run
    python manage.py reconcile_membership_freezes --activate  # also flip due SCHEDULED -> FROZEN
"""

import sys
import logging
from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.master.models_tenant import Tenant
from apps.master.models_infra import TenantDataSource
from config.tenant_middleware import _register_tenant_connection
from config.routers import build_tenant_db_alias, set_tenant_db_alias, get_tenant_db_alias
from apps.tenant_core.models_memberships import Membership, MembershipFreeze, MembershipStatusHistory

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Reconciles membership freeze records with the calendar (completes ended freezes, restores status).'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', type=str, default='sweat',
                            help='Tenant slug to process (default "sweat"). Use --all for every tenant.')
        parser.add_argument('--all', action='store_true', help='Process all active tenants.')
        parser.add_argument('--dry-run', action='store_true', help='Report only; make no changes.')
        parser.add_argument('--activate', action='store_true',
                            help='Also activate due SCHEDULED freezes (SCHEDULED->ACTIVE, membership->FROZEN).')

    def handle(self, *args, **options):
        process_all = options.get('all', False)
        tenant_slug = options.get('tenant')
        dry_run = options.get('dry_run', False)
        do_activate = options.get('activate', False)

        qs = Tenant.objects.using('default').filter(status='ACTIVE')
        if not process_all:
            qs = qs.filter(slug=tenant_slug)
        tenants = list(qs)
        if not tenants:
            self.stdout.write(self.style.WARNING(f"No active tenants matching '{tenant_slug}'."))
            return

        today = timezone.now().date()
        grand_completed = grand_restored = grand_activated = 0

        for tenant in tenants:
            ds = TenantDataSource.objects.using('default').filter(tenant=tenant, status='ACTIVE').first()
            if not ds:
                continue
            db_name = ds.database_name or ds.db_name
            if 'test' in sys.argv and 'tenant_test' in settings.DATABASES:
                db_alias = 'tenant_test'
            else:
                db_alias = build_tenant_db_alias(tenant.id)
            _register_tenant_connection(db_alias, db_name, data_source=ds, tenant_id=tenant.id)

            prev_alias = get_tenant_db_alias()
            set_tenant_db_alias(db_alias)
            completed = restored = activated = 0
            try:
                # 1. Complete freezes whose window has ended.
                ended = MembershipFreeze.objects.using(db_alias).filter(
                    status__in=['SCHEDULED', 'ACTIVE'], freeze_until__lt=today,
                )
                completed = ended.count()
                if completed and not dry_run:
                    ended.update(status='COMPLETED', updated_at=timezone.now())

                # 2. (optional) Activate due scheduled freezes.
                if do_activate:
                    due = list(MembershipFreeze.objects.using(db_alias).filter(
                        status='SCHEDULED', freeze_from__lte=today, freeze_until__gte=today,
                    ).select_related('membership'))
                    activated = len(due)
                    if not dry_run:
                        for fz in due:
                            MembershipFreeze.objects.using(db_alias).filter(id=fz.id).update(
                                status='ACTIVE', updated_at=timezone.now())
                            m = fz.membership
                            if m.status != 'FROZEN':
                                old = m.status
                                m.status = 'FROZEN'
                                m.save(using=db_alias, update_fields=['status', 'updated_at'])
                                MembershipStatusHistory.objects.using(db_alias).create(
                                    membership=m, from_status=old, to_status='FROZEN',
                                    reason_code='FREEZE_AUTO_ACTIVATED',
                                    reason_text=f'Scheduled freeze became active on {today}.')

                # 3. Restore memberships FROZEN past their window (no live freeze covering today).
                for m in Membership.objects.using(db_alias).filter(status='FROZEN'):
                    live = MembershipFreeze.objects.using(db_alias).filter(
                        membership=m, status__in=['ACTIVE', 'SCHEDULED'],
                        freeze_from__lte=today, freeze_until__gte=today,
                    ).exists()
                    if not live:
                        restored += 1
                        if not dry_run:
                            old = m.status
                            m.status = 'ACTIVE'
                            m.save(using=db_alias, update_fields=['status', 'updated_at'])
                            MembershipStatusHistory.objects.using(db_alias).create(
                                membership=m, from_status=old, to_status='ACTIVE',
                                reason_code='FREEZE_AUTO_RECONCILED',
                                reason_text=f'No active freeze window on {today}; status restored.')

                tag = '[DRY-RUN] ' if dry_run else ''
                self.stdout.write(self.style.SUCCESS(
                    f"{tag}Tenant '{tenant.slug}': completed={completed} restored={restored} activated={activated}"))
            finally:
                set_tenant_db_alias(prev_alias)

            grand_completed += completed
            grand_restored += restored
            grand_activated += activated

        self.stdout.write(self.style.SUCCESS(
            f"\nFreeze reconcile done: completed={grand_completed} restored={grand_restored} activated={grand_activated}"))
