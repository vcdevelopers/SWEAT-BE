"""
Idempotent management command to seed realistic member renewal test data
for /members/renewals across:
  - Expiring Soon (Paid & Trial)
  - Already Expired (Paid & Trial, including exhausted-session trials with future end_date)
  - All Active Contracts (Paid & Trial, > 30 days remaining)

Usage:
    python manage.py seed_renewals_test_data
    python manage.py seed_renewals_test_data --tenant=<tenant_slug>
    python manage.py seed_renewals_test_data --database=<tenant_db_alias>
"""

from datetime import timedelta
from decimal import Decimal
import uuid

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.master.models_infra import TenantDataSource
from apps.master.models_tenant import Tenant
from apps.tenant_core.models_catalog import (
    Package,
    PackagePrice,
    PackageVersion,
    Program,
    ProgramCategory,
    ProgramType,
)
from apps.tenant_core.models_memberships import Membership, MembershipEntitlement
from apps.tenant_core.models_org import Branch, Location, Organization
from apps.tenant_core.models_users import TenantUser
from apps.tenant_core.models_workforce import UserProfile
from config.routers import build_tenant_db_alias, set_tenant_db_alias
from config.tenant_middleware import _register_tenant_connection


TEST_MEMBERS = [
    # --- Expiring Soon (Paid: 0..30 days left) ---
    {
        'code': 'RNW-PAID-SOON-1',
        'first_name': 'Apeksha',
        'last_name': 'Malviya',
        'phone': '+917000758901',
        'email': 'apeksha.renewtest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Malad West',
        'pkg_key': 'ESSENTIAL_12',
        'status': 'ACTIVE',
        'start_offset': -10,
        'end_offset': 20,
        'alloc_sessions': 12,
        'consumed_sessions': 3,
    },
    {
        'code': 'RNW-PAID-SOON-2',
        'first_name': 'Drishti',
        'last_name': 'Gada',
        'phone': '+917000758902',
        'email': 'drishti.renewtest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Andheri West',
        'pkg_key': 'ESSENTIAL_12',
        'status': 'ACTIVE',
        'start_offset': -13,
        'end_offset': 17,
        'alloc_sessions': 12,
        'consumed_sessions': 5,
    },
    {
        'code': 'RNW-PAID-SOON-3',
        'first_name': 'Kavitta',
        'last_name': 'Verrma',
        'phone': '+917000758903',
        'email': 'kavitta.renewtest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Goregaon West',
        'pkg_key': 'PERFORMANCE_36',
        'status': 'ACTIVE',
        'start_offset': -72,
        'end_offset': 18,
        'alloc_sessions': 36,
        'consumed_sessions': 36,
    },
    {
        'code': 'RNW-PAID-SOON-4',
        'first_name': 'Harshini',
        'last_name': 'Pathak',
        'phone': '+917000758904',
        'email': 'harshini.renewtest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Malad West',
        'pkg_key': 'ESSENTIAL_12',
        'status': 'ACTIVE',
        'start_offset': -15,
        'end_offset': 15,
        'alloc_sessions': 12,
        'consumed_sessions': 8,
    },
    {
        'code': 'RNW-PAID-SOON-5',
        'first_name': 'Naini',
        'last_name': 'Mistry',
        'phone': '+917000758905',
        'email': 'naini.renewtest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Andheri West',
        'pkg_key': 'ESSENTIAL_12',
        'status': 'ACTIVE',
        'start_offset': -4,
        'end_offset': 26,
        'alloc_sessions': 12,
        'consumed_sessions': 8,
    },
    # --- Expiring Soon (Trials: 0..30 days left) ---
    {
        'code': 'RNW-TRIAL-SOON-1',
        'first_name': 'Kinjal',
        'last_name': 'Agarwal',
        'phone': '+917000758906',
        'email': 'kinjal.trialtest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Goregaon West',
        'pkg_key': 'TRIAL_GENERIC',
        'status': 'ACTIVE',
        'start_offset': -5,
        'end_offset': 2,
        'alloc_sessions': 1,
        'consumed_sessions': 0,
    },
    {
        'code': 'RNW-TRIAL-SOON-2',
        'first_name': 'Timram',
        'last_name': 'A',
        'phone': '+917000758907',
        'email': 'timram.trialtest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Goregaon West',
        'pkg_key': 'TRIAL_PILATES',
        'status': 'ACTIVE',
        'start_offset': -2,
        'end_offset': 28,
        'alloc_sessions': 1,
        'consumed_sessions': 0,
    },
    # --- Already Expired (Paid) ---
    {
        'code': 'RNW-PAID-EXP-1',
        'first_name': 'Kalpana',
        'last_name': 'Swaminathan',
        'phone': '+917000758908',
        'email': 'kalpana.exptest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Andheri West',
        'pkg_key': 'PERFORMANCE_36',
        'status': 'EXPIRED',
        'start_offset': -111,
        'end_offset': -21,
        'alloc_sessions': 36,
        'consumed_sessions': 36,
    },
    {
        'code': 'RNW-PAID-EXP-2',
        'first_name': 'Megha',
        'last_name': 'Rane',
        'phone': '+917000758909',
        'email': 'megha.exptest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Andheri West',
        'pkg_key': 'ESSENTIAL_12',
        'status': 'EXPIRED',
        'start_offset': -40,
        'end_offset': -10,
        'alloc_sessions': 12,
        'consumed_sessions': 10,
    },
    {
        'code': 'RNW-PAID-EXP-3',
        'first_name': 'Mayank',
        'last_name': 'Jain',
        'phone': '+917000758910',
        'email': 'mayank.exptest@sweat.local',
        'gender': 'Male',
        'branch': 'Sweat Malad West',
        'pkg_key': 'ESSENTIAL_12',
        'status': 'EXPIRED',
        'start_offset': -35,
        'end_offset': -5,
        'alloc_sessions': 12,
        'consumed_sessions': 12,
    },
    # --- Already Expired (Trials — including exhausted-session future end_date edge case) ---
    {
        'code': 'RNW-TRIAL-EXP-1',
        'first_name': 'Somrita',
        'last_name': 'Sur',
        'phone': '+917000758911',
        'email': 'somrita.trialexptest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Andheri West',
        'pkg_key': 'TRIAL_GENERIC',
        'status': 'EXPIRED',
        'start_offset': -10,
        'end_offset': 59,
        'alloc_sessions': 1,
        'consumed_sessions': 1,
    },
    {
        'code': 'RNW-TRIAL-EXP-2',
        'first_name': 'Shagufta',
        'last_name': 'Abrar',
        'phone': '+917000758912',
        'email': 'shagufta.trialexptest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Andheri West',
        'pkg_key': 'TRIAL_PILATES',
        'status': 'EXPIRED',
        'start_offset': -5,
        'end_offset': 65,
        'alloc_sessions': 1,
        'consumed_sessions': 1,
    },
    {
        'code': 'RNW-TRIAL-EXP-3',
        'first_name': 'Rhea',
        'last_name': 'Kapoor',
        'phone': '+917000758913',
        'email': 'rhea.trialexptest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Malad West',
        'pkg_key': 'TRIAL_GENERIC',
        'status': 'EXPIRED',
        'start_offset': -20,
        'end_offset': -13,
        'alloc_sessions': 1,
        'consumed_sessions': 0,
    },
    # --- All Active Contracts (> 30 days left, Paid & Trial) ---
    {
        'code': 'RNW-PAID-ACT-1',
        'first_name': 'Dhairya',
        'last_name': 'Sharma',
        'phone': '+917000758914',
        'email': 'dhairya.acttest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Malad West',
        'pkg_key': 'PERFORMANCE_36',
        'status': 'ACTIVE',
        'start_offset': -30,
        'end_offset': 60,
        'alloc_sessions': 36,
        'consumed_sessions': 13,
    },
    {
        'code': 'RNW-PAID-ACT-2',
        'first_name': 'Rozal',
        'last_name': 'Chopra',
        'phone': '+917000758915',
        'email': 'rozal.acttest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Malad West',
        'pkg_key': 'PERFORMANCE_36',
        'status': 'ACTIVE',
        'start_offset': -15,
        'end_offset': 75,
        'alloc_sessions': 36,
        'consumed_sessions': 9,
    },
    {
        'code': 'RNW-TRIAL-ACT-1',
        'first_name': 'Ananya',
        'last_name': 'Desai',
        'phone': '+917000758916',
        'email': 'ananya.trialacttest@sweat.local',
        'gender': 'Female',
        'branch': 'Sweat Goregaon West',
        'pkg_key': 'TRIAL_PILATES',
        'status': 'ACTIVE',
        'start_offset': -2,
        'end_offset': 45,
        'alloc_sessions': 1,
        'consumed_sessions': 0,
    },
]


class Command(BaseCommand):
    help = 'Seed realistic member renewals test data (paid & trial, expiring soon, expired, active).'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', type=str, help='Tenant slug (defaults to first active tenant)')
        parser.add_argument('--database', type=str, help='Direct tenant DB alias')

    def handle(self, *args, **options):
        db_alias = options.get('database')
        tenant_slug = options.get('tenant')

        if not db_alias:
            tenant_qs = Tenant.objects.using('default').filter(status='ACTIVE')
            if tenant_slug:
                tenant_qs = tenant_qs.filter(slug=tenant_slug)
            tenant = tenant_qs.first()
            if not tenant:
                self.stderr.write(self.style.ERROR('No matching active Tenant found in master DB.'))
                return
            ds = TenantDataSource.objects.using('default').filter(tenant=tenant).first()
            if not ds or not ds.db_name:
                self.stderr.write(self.style.ERROR(f"No TenantDataSource found for '{tenant.slug}'."))
                return
            db_alias = build_tenant_db_alias(tenant.id)
            _register_tenant_connection(db_alias, ds.db_name, data_source=ds, tenant_id=tenant.id)
            self.stdout.write(f"Using tenant '{tenant.slug}' -> DB alias '{db_alias}'")

        set_tenant_db_alias(db_alias)
        try:
            self._seed(db_alias)
        finally:
            set_tenant_db_alias(None)

    def _seed(self, db_alias: str):
        org = Organization.objects.using(db_alias).filter(status='ACTIVE').first()
        if not org:
            self.stderr.write(self.style.ERROR(f"No active Organization found in '{db_alias}'."))
            return

        actor = TenantUser.objects.using(db_alias).filter(organization=org).first()
        if not actor:
            self.stderr.write(self.style.ERROR('No TenantUser found to assign created_by_user.'))
            return

        loc, _ = Location.objects.using(db_alias).get_or_create(
            organization=org,
            code='MUM-WEST',
            defaults={'name': 'Mumbai West'},
        )

        branch_map = {}
        for idx, b_name in enumerate(['Sweat Malad West', 'Sweat Andheri West', 'Sweat Goregaon West'], start=1):
            br = Branch.objects.using(db_alias).filter(organization=org, name=b_name).first()
            if not br:
                br, _ = Branch.objects.using(db_alias).get_or_create(
                    organization=org,
                    code=f'SW-RNW-BR-{idx}',
                    defaults={'location': loc, 'name': b_name, 'status': 'ACTIVE'},
                )
            branch_map[b_name] = br

        now = timezone.now()
        today = now.date()

        with transaction.atomic(using=db_alias):
            cat, _ = ProgramCategory.objects.using(db_alias).get_or_create(
                organization=org,
                code='RNW-CAT-PILATES',
                defaults={'name': 'Pilates', 'status': 'ACTIVE'},
            )
            ptype, _ = ProgramType.objects.using(db_alias).get_or_create(
                organization=org,
                code='RNW-TYPE-GROUP',
                defaults={'name': 'Group Studio', 'status': 'ACTIVE'},
            )
            prog, _ = Program.objects.using(db_alias).get_or_create(
                organization=org,
                code='RNW-PRG-PILATES',
                defaults={
                    'category': cat,
                    'program_type': ptype,
                    'name': 'Sweat Pilates',
                    'delivery_mode': 'GROUP_CLASS',
                    'credits': 0,
                    'status': 'ACTIVE',
                },
            )

            pkg_specs = {
                'ESSENTIAL_12': ('RNW-PKG-ESS12', 'Essential 12', 30, Decimal('12000.00'), False),
                'PERFORMANCE_36': ('RNW-PKG-PERF36', 'Performance 36', 90, Decimal('30000.00'), False),
                'TRIAL_GENERIC': ('RNW-PKG-TRIAL1', 'Trial session', 7, Decimal('999.00'), True),
                'TRIAL_PILATES': ('RNW-PKG-TRIAL2', 'Sweat Pilates - 1 Trial Session', 7, Decimal('999.00'), True),
            }
            pkg_versions = {}
            for key, (p_code, p_name, days, price, is_trial) in pkg_specs.items():
                pkg, _ = Package.objects.using(db_alias).get_or_create(
                    organization=org,
                    code=p_code,
                    defaults={'program': prog, 'name': p_name, 'status': 'ACTIVE'},
                )
                pv, _ = PackageVersion.objects.using(db_alias).get_or_create(
                    package=pkg,
                    version_number=1,
                    defaults={
                        'name_snapshot': p_name,
                        'duration_value': days,
                        'duration_unit': 'DAY',
                        'total_days': days,
                        'is_trial': is_trial,
                        'is_trial_package': is_trial,
                        'only_for_trial': is_trial,
                        'status': 'ACTIVE',
                        'effective_from': now,
                        'created_by_user': actor,
                    },
                )
                PackagePrice.objects.using(db_alias).get_or_create(
                    package_version=pv,
                    defaults={
                        'base_price': price,
                        'currency': 'INR',
                        'status': 'ACTIVE',
                        'effective_from': now,
                        'created_by_user': actor,
                    },
                )
                pkg_versions[key] = (pkg, pv)

            created_count = 0
            for item in TEST_MEMBERS:
                user, _ = TenantUser.objects.using(db_alias).get_or_create(
                    email=item['email'],
                    defaults={
                        'username': item['code'].lower().replace('-', '_'),
                        'first_name': item['first_name'],
                        'last_name': item['last_name'],
                        'phone': item['phone'],
                        'status': 'ACTIVE',
                        'organization': org,
                    },
                )
                branch = branch_map[item['branch']]
                profile, _ = UserProfile.objects.using(db_alias).get_or_create(
                    user=user,
                    defaults={
                        'member_number': f"MEM-{item['code']}",
                        'first_name_snapshot': item['first_name'],
                        'last_name_snapshot': item['last_name'],
                        'gender': item['gender'],
                        'preferred_branch': branch,
                        'member_status': 'ACTIVE' if item['status'] == 'ACTIVE' else 'EXPIRED',
                        'member_type': 'MEMBER',
                        'acquisition_source': 'PORTAL_OTP',
                        'joining_date': today + timedelta(days=item['start_offset']),
                    },
                )
                pkg, pv = pkg_versions[item['pkg_key']]
                ms_num = f"MS-{item['code']}"
                start_date = today + timedelta(days=item['start_offset'])
                end_date = today + timedelta(days=item['end_offset'])

                membership, m_created = Membership.objects.using(db_alias).get_or_create(
                    membership_number=ms_num,
                    defaults={
                        'user_profile': profile,
                        'program': prog,
                        'package': pkg,
                        'package_version': pv,
                        'purchase_branch': branch,
                        'home_branch': branch,
                        'start_date': start_date,
                        'end_date': end_date,
                        'status': item['status'],
                        'activated_at': now,
                    },
                )
                if m_created:
                    created_count += 1
                    MembershipEntitlement.objects.using(db_alias).create(
                        membership=membership,
                        entitlement_type='CLASS_SESSION',
                        allocated_units=Decimal(str(item['alloc_sessions'])),
                        consumed_units=Decimal(str(item['consumed_sessions'])),
                        is_unlimited=False,
                        valid_from=now + timedelta(days=item['start_offset']),
                        valid_until=now + timedelta(days=item['end_offset']),
                        status='ACTIVE' if item['status'] == 'ACTIVE' else 'EXPIRED',
                    )

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded renewals test data in '{db_alias}': {len(TEST_MEMBERS)} profiles verified, {created_count} new memberships created."
            )
        )
