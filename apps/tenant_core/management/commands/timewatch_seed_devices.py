"""
Seed/refresh TurnstileDevice rows from the live TimeWatch (TWAPI) device list.

Reads GetDeviceList from the TWAPI gateway and upserts one TurnstileDevice per physical
device (keyed on device_serial), filling host/port (the gateway), direction (from the
device name IN/OUT) and branch (from the device-name city, resolved to the busiest
matching branch row). Read-only against the gateway; only writes TurnstileDevice rows in
the tenant DB.

    python manage.py timewatch_seed_devices --tenant=sweat --dry-run
    python manage.py timewatch_seed_devices --tenant=sweat
"""
from django.core.management.base import BaseCommand, CommandError


CITY_TO_CODE = {
    'ANDHERI': 'SWEAT_ANDHERI_WEST',
    'GOREGAON': 'SWEAT_GOREGAON_WEST',
    'MALAD': 'SWEAT_MALAD_WEST',
}


class Command(BaseCommand):
    help = 'Upsert TurnstileDevice rows from the live TimeWatch device list, for one tenant.'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', default='sweat', help='Tenant slug (default: sweat).')
        parser.add_argument('--dry-run', action='store_true', help='Show changes without writing.')

    def handle(self, *args, **options):
        tenant_slug = options['tenant']
        dry_run = options['dry_run']

        from apps.master.models_tenant import Tenant
        from apps.tenant_core.context import tenant_database_context
        from config.routers import get_tenant_db_alias
        from apps.tenant_core import services_timewatch

        tenant = Tenant.objects.using('default').filter(slug=tenant_slug).first()
        if not tenant:
            raise CommandError(f"No tenant with slug '{tenant_slug}'.")

        try:
            devices = services_timewatch.get_device_list()
        except services_timewatch.TimeWatchError as exc:
            raise CommandError(f'TWAPI GetDeviceList failed: {exc}')
        if not devices:
            raise CommandError('TWAPI returned no devices.')

        with tenant_database_context(tenant.id):
            alias = get_tenant_db_alias()
            self._seed(alias, devices, dry_run)

    def _resolve_branch(self, alias, device_name):
        from django.db.models import Count
        from apps.tenant_core.models_org import Branch
        from apps.tenant_core.models_classes import ClassOccurrence

        city = (device_name or '').strip().upper().split()[0] if device_name else ''
        code = CITY_TO_CODE.get(city)
        if not code:
            return None
        # Duplicate branch rows exist per code; pick the one carrying the most occurrences.
        branches = list(Branch.objects.using(alias).filter(code=code))
        if not branches:
            return None
        if len(branches) == 1:
            return branches[0]
        best, best_n = None, -1
        for b in branches:
            n = ClassOccurrence.objects.using(alias).filter(branch_id=b.id).count()
            if n > best_n:
                best, best_n = b, n
        return best

    def _seed(self, alias, devices, dry_run):
        from apps.tenant_core.models_devices import TurnstileDevice

        GATEWAY_HOST = '156.238.99.79'
        GATEWAY_PORT = 9600
        created = updated = skipped = 0

        for d in devices:
            serial = (d.get('SerialNumber') or '').strip()
            name = (d.get('DeviceName') or '').strip()
            if not serial:
                continue
            direction = 'EXIT' if 'OUT' in name.upper() else 'ENTRY'
            branch = self._resolve_branch(alias, name)
            if not branch:
                self.stdout.write(f'  SKIP {serial} "{name}" — could not resolve branch')
                skipped += 1
                continue

            dev = TurnstileDevice.objects.using(alias).filter(device_serial=serial).first()
            if not dev:
                # Adopt a pre-existing gateway row for this branch+direction with no serial yet.
                dev = (TurnstileDevice.objects.using(alias)
                       .filter(branch_id=branch.id, direction=direction, device_serial='').first())

            fields = dict(
                name=name, direction=direction, branch_id=branch.id,
                host=GATEWAY_HOST, port=GATEWAY_PORT, device_serial=serial, is_active=True,
            )
            if dev:
                changed = {k: v for k, v in fields.items() if getattr(dev, k) != v}
                action = 'UPDATE' if changed else 'OK    '
                self.stdout.write(f'  {action} {serial} "{name}" dir={direction} branch={branch.name}')
                if changed and not dry_run:
                    for k, v in fields.items():
                        setattr(dev, k, v)
                    dev.save(using=alias)
                updated += 1 if changed else 0
            else:
                self.stdout.write(f'  CREATE {serial} "{name}" dir={direction} branch={branch.name}')
                if not dry_run:
                    TurnstileDevice.objects.using(alias).create(**fields)
                created += 1

        self.stdout.write(self.style.SUCCESS(
            f'{"[dry-run] " if dry_run else ""}devices: {created} created, {updated} updated, {skipped} skipped'))
