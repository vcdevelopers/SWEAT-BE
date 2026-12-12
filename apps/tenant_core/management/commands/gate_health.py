"""Check TimeWatch gate connectivity and raise/resolve PulseCube items.

    python manage.py gate_health --tenant=sweat
"""
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Raise PulseCube alerts for offline gates; resolve them when gates come back.'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', default='sweat')

    def handle(self, *args, **opts):
        from apps.master.models_tenant import Tenant
        from apps.tenant_core.context import tenant_database_context
        from config.routers import get_tenant_db_alias
        from apps.tenant_core.services_gate_health import check_gate_health

        tenant = Tenant.objects.using('default').filter(slug=opts['tenant']).first()
        if not tenant:
            raise CommandError(f"No tenant with slug '{opts['tenant']}'.")
        with tenant_database_context(tenant.id):
            self.stdout.write(str(check_gate_health(get_tenant_db_alias())))
