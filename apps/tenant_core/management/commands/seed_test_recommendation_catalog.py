"""
Idempotent management command to seed a diverse test catalog of Programs & Packages
for testing the Assessment-Based Membership Recommendation Engine (R2-R5).

Usage:
    python manage.py seed_test_recommendation_catalog --tenant=<tenant_slug>
    python manage.py seed_test_recommendation_catalog --database=<tenant_db_alias>
"""

from decimal import Decimal
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.master.models_infra import TenantDataSource
from apps.master.models_tenant import Tenant
from apps.tenant_core.models_catalog import (
    Package,
    PackageBranchAvailability,
    PackageEntitlementDefinition,
    PackagePrice,
    PackageVersion,
    Program,
    ProgramBranchAvailability,
    ProgramCategory,
    ProgramType,
)
from apps.tenant_core.models_org import Branch, Organization
from apps.tenant_core.models_users import TenantUser
from config.routers import build_tenant_db_alias, set_tenant_db_alias
from config.tenant_middleware import _register_tenant_connection


SEED_ITEMS = [
    {
        'category': ('TEST-CAT-PILATES', 'Pilates'),
        'program_type': ('TEST-TYPE-GROUP', 'Group Studio'),
        'program_code': 'TEST-PRG-REFORMER',
        'program_name': 'Reformer Pilates',
        'delivery_mode': 'GROUP_CLASS',
        'credits': 0,
        'package_code': 'TEST-PKG-REFORMER-3M',
        'package_name': '3-Month Reformer Group Membership',
        'duration_value': 3,
        'duration_unit': 'MONTH',
        'total_days': 90,
        'price': Decimal('14000.00'),
        'is_trial': False,
        'entitlements': [
            ('CLASS_SESSION', Decimal('36'), False),
        ],
    },
    {
        'category': ('TEST-CAT-STRENGTH', 'Strength & Conditioning'),
        'program_type': ('TEST-TYPE-GROUP', 'Group Studio'),
        'program_code': 'TEST-PRG-STRENGTH-GRP',
        'program_name': 'Strength Group Studio',
        'delivery_mode': 'GROUP_CLASS',
        'credits': 0,
        'package_code': 'TEST-PKG-STARTER-30D',
        'package_name': '30-Day Starter Studio Pass',
        'duration_value': 1,
        'duration_unit': 'MONTH',
        'total_days': 30,
        'price': Decimal('5500.00'),
        'is_trial': False,
        'entitlements': [
            ('CLASS_SESSION', Decimal('12'), False),
        ],
    },
    {
        'category': ('TEST-CAT-PILATES', 'Pilates'),
        'program_type': ('TEST-TYPE-PT', '1-on-1 Coaching'),
        'program_code': 'TEST-PRG-POSTURE-PT',
        'program_name': 'Posture & Rehab Personal Training',
        'delivery_mode': 'PERSONAL_TRAINING',
        'credits': 0,
        'package_code': 'TEST-PKG-POSTURE-PT-24',
        'package_name': '1-on-1 Posture Rehab PT (24 Sessions)',
        'duration_value': 3,
        'duration_unit': 'MONTH',
        'total_days': 90,
        'price': Decimal('32000.00'),
        'is_trial': False,
        'entitlements': [
            ('PERSONAL_TRAINING_SESSION', Decimal('24'), False),
            ('ASSESSMENT', Decimal('2'), False),
        ],
    },
    {
        'category': ('TEST-CAT-PILATES', 'Pilates'),
        'program_type': ('TEST-TYPE-HYBRID', 'Hybrid Coaching'),
        'program_code': 'TEST-PRG-HYBRID',
        'program_name': 'Hybrid Studio & Home Coaching',
        'delivery_mode': 'HYBRID',
        'credits': 0,
        'package_code': 'TEST-PKG-HYBRID-3M',
        'package_name': 'Hybrid Studio & Home Coaching (3 Months)',
        'duration_value': 3,
        'duration_unit': 'MONTH',
        'total_days': 90,
        'price': Decimal('18000.00'),
        'is_trial': False,
        'entitlements': [
            ('CLASS_SESSION', Decimal('24'), False),
            ('PERSONAL_TRAINING_SESSION', Decimal('4'), False),
        ],
    },
    {
        'category': ('TEST-CAT-STRENGTH', 'Strength & Conditioning'),
        'program_type': ('TEST-TYPE-OPEN', 'Open Access'),
        'program_code': 'TEST-PRG-OPEN-GYM',
        'program_name': 'Open Gym Access',
        'delivery_mode': 'OPEN_ACCESS',
        'credits': 0,
        'package_code': 'TEST-PKG-OPEN-90D',
        'package_name': 'Open Gym Unlimited (90 Days)',
        'duration_value': 3,
        'duration_unit': 'MONTH',
        'total_days': 90,
        'price': Decimal('9000.00'),
        'is_trial': False,
        'entitlements': [
            ('OPEN_ACCESS', None, True),
        ],
    },
    {
        'category': ('TEST-CAT-STRENGTH', 'Strength & Conditioning'),
        'program_type': ('TEST-TYPE-GROUP', 'Group Studio'),
        'program_code': 'TEST-PRG-CREDIT-PACK',
        'program_name': 'Flexible Credit Studio',
        'delivery_mode': 'GROUP_CLASS',
        'credits': 2,
        'package_code': 'TEST-PKG-WALLET-24C',
        'package_name': '24-Credit Flexible Studio Wallet',
        'duration_value': 2,
        'duration_unit': 'MONTH',
        'total_days': 60,
        'price': Decimal('8500.00'),
        'is_trial': False,
        'entitlements': [
            ('CREDIT_WALLET', Decimal('24'), False),
        ],
    },
    {
        'category': ('TEST-CAT-CONDITIONING', 'Conditioning'),
        'program_type': ('TEST-TYPE-GROUP', 'Group Studio'),
        'program_code': 'TEST-PRG-HIIT-BOOTCAMP',
        'program_name': 'High-Intensity HIIT Bootcamp',
        'delivery_mode': 'GROUP_CLASS',
        'credits': 0,
        'package_code': 'TEST-PKG-HIIT-3M',
        'package_name': 'High-Intensity Bootcamp (3 Months)',
        'duration_value': 3,
        'duration_unit': 'MONTH',
        'total_days': 90,
        'price': Decimal('6000.00'),
        'is_trial': False,
        'entitlements': [
            ('CLASS_SESSION', Decimal('36'), False),
        ],
    },
    {
        'category': ('TEST-CAT-PILATES', 'Pilates'),
        'program_type': ('TEST-TYPE-GROUP', 'Group Studio'),
        'program_code': 'TEST-PRG-TRIAL-PILATES',
        'program_name': 'Reformer Trial Intro',
        'delivery_mode': 'GROUP_CLASS',
        'credits': 0,
        'package_code': 'TEST-PKG-TRIAL-7D',
        'package_name': '7-Day Pilates Trial (Excluded from Paid Recs)',
        'duration_value': 7,
        'duration_unit': 'DAY',
        'total_days': 7,
        'price': Decimal('999.00'),
        'is_trial': True,
        'entitlements': [
            ('CLASS_SESSION', Decimal('3'), False),
        ],
    },
]


class Command(BaseCommand):
    help = 'Seeds diverse test Programs & Packages for testing Assessment Recommendation Engine.'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', type=str, help='Tenant slug (resolves DB from master)')
        parser.add_argument('--database', type=str, help='Explicit tenant database alias')
        parser.add_argument('--org-code', type=str, help='Optional Organization code (defaults to first active org)')

    def handle(self, *args, **options):
        db_alias = options.get('database')
        tenant_slug = options.get('tenant')

        if not db_alias:
            if not tenant_slug:
                self.stderr.write(self.style.ERROR('Provide either --tenant=<slug> or --database=<alias>.'))
                return
            tenant = Tenant.objects.using('default').filter(slug=tenant_slug).first()
            if not tenant:
                self.stderr.write(self.style.ERROR(f"Tenant '{tenant_slug}' not found."))
                return
            ds = TenantDataSource.objects.using('default').filter(tenant=tenant).first()
            if not ds or not ds.db_name:
                self.stderr.write(self.style.ERROR(f"No TenantDataSource found for '{tenant_slug}'."))
                return
            db_alias = build_tenant_db_alias(tenant.id)
            _register_tenant_connection(db_alias, ds.db_name, data_source=ds, tenant_id=tenant.id)

        set_tenant_db_alias(db_alias)
        try:
            self._seed_for_db(db_alias, options)
        finally:
            set_tenant_db_alias(None)

    def _seed_for_db(self, db_alias, options):
        org_qs = Organization.objects.using(db_alias).filter(status='ACTIVE')
        if options.get('org_code'):
            org_qs = org_qs.filter(code=options['org_code'])
        org = org_qs.first()
        if not org:
            self.stderr.write(self.style.ERROR(f"No active Organization found in '{db_alias}'."))
            return

        branches = list(Branch.objects.using(db_alias).filter(organization=org, status='ACTIVE'))
        actor = TenantUser.objects.using(db_alias).filter(organization=org).first()
        if not actor:
            self.stderr.write(self.style.ERROR('No TenantUser found to assign created_by_user.'))
            return

        now = timezone.now()
        created_pkgs = 0

        with transaction.atomic(using=db_alias):
            for item in SEED_ITEMS:
                cat_code, cat_name = item['category']
                cat, _ = ProgramCategory.objects.using(db_alias).get_or_create(
                    organization=org,
                    code=cat_code,
                    defaults={'name': cat_name, 'status': 'ACTIVE'},
                )
                pt_code, pt_name = item['program_type']
                ptype, _ = ProgramType.objects.using(db_alias).get_or_create(
                    organization=org,
                    code=pt_code,
                    defaults={'name': pt_name, 'status': 'ACTIVE'},
                )
                prog, _ = Program.objects.using(db_alias).update_or_create(
                    organization=org,
                    code=item['program_code'],
                    defaults={
                        'category': cat,
                        'program_type': ptype,
                        'name': item['program_name'],
                        'delivery_mode': item['delivery_mode'],
                        'credits': item['credits'],
                        'status': 'ACTIVE',
                    },
                )
                for br in branches:
                    ProgramBranchAvailability.objects.using(db_alias).update_or_create(
                        program=prog,
                        branch=br,
                        defaults={'is_active': True},
                    )

                pkg, pkg_created = Package.objects.using(db_alias).update_or_create(
                    organization=org,
                    code=item['package_code'],
                    defaults={
                        'program': prog,
                        'name': item['package_name'],
                        'status': 'ACTIVE',
                    },
                )
                if pkg_created:
                    created_pkgs += 1

                for br in branches:
                    PackageBranchAvailability.objects.using(db_alias).update_or_create(
                        package=pkg,
                        branch=br,
                        defaults={'status': 'ENABLED'},
                    )

                ver, _ = PackageVersion.objects.using(db_alias).update_or_create(
                    package=pkg,
                    version_number=1,
                    defaults={
                        'name_snapshot': item['package_name'],
                        'duration_value': item['duration_value'],
                        'duration_unit': item['duration_unit'],
                        'total_days': item['total_days'],
                        'validity_days': item['total_days'],
                        'is_trial': item['is_trial'],
                        'is_trial_package': item['is_trial'],
                        'only_for_trial': item['is_trial'],
                        'effective_from': now,
                        'status': 'ACTIVE',
                        'created_by_user': actor,
                    },
                )

                PackagePrice.objects.using(db_alias).update_or_create(
                    package_version=ver,
                    branch=None,
                    defaults={
                        'base_price': item['price'],
                        'currency': 'INR',
                        'effective_from': now,
                        'status': 'ACTIVE',
                        'created_by_user': actor,
                    },
                )

                for etype, units, is_unlim in item['entitlements']:
                    PackageEntitlementDefinition.objects.using(db_alias).update_or_create(
                        package_version=ver,
                        entitlement_type=etype,
                        defaults={
                            'allocated_units': units,
                            'is_unlimited': is_unlim,
                            'validity_days': item['total_days'],
                            'status': 'ACTIVE',
                        },
                    )

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded {len(SEED_ITEMS)} test packages ({created_pkgs} newly created) across "
                f"{len(branches)} active branch(es) for org '{org.name}' in '{db_alias}'."
            )
        )
