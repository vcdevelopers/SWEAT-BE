"""Unit tests for R2-R5: Assessment-Based Membership Recommendation Engine."""

import os
import unittest
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import django
from django.utils import timezone

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()

from apps.tenant_core.services_assessment_entitlements import (  # noqa: E402
    resolve_active_price,
    resolve_package_version_entitlements,
)
from apps.tenant_core.services_assessment_recommendation import (  # noqa: E402
    build_requirement_profile,
    check_package_eligibility,
    is_recommendation_stale,
    recommend_packages_for_inputs,
    score_package_for_profile,
)


class _FakeQS:
    def __init__(self, items):
        self._items = list(items)

    def all(self):
        return self

    def using(self, _alias):
        return self

    def filter(self, **kwargs):
        res = self._items
        if 'status' in kwargs:
            res = [x for x in res if getattr(x, 'status', None) == kwargs['status']]
        if 'organization' in kwargs:
            org_id = getattr(kwargs['organization'], 'id', kwargs['organization'])
            res = [x for x in res if getattr(x, 'organization_id', None) == org_id]
        return _FakeQS(res)

    def select_related(self, *_args):
        return self

    def prefetch_related(self, *_args):
        return self

    def order_by(self, *_args):
        return self

    def __iter__(self):
        return iter(self._items)


def _make_ent(etype, units=None, unlimited=False, validity_days=None, status='ACTIVE', configuration=None):
    return SimpleNamespace(
        entitlement_type=etype,
        allocated_units=Decimal(str(units)) if units is not None else None,
        is_unlimited=unlimited,
        validity_days=validity_days,
        configuration=configuration or {},
        status=status,
    )


def _make_price(total_price, *, branch_id=None, status='ACTIVE', effective_from=None, effective_until=None, currency='INR'):
    return SimpleNamespace(
        id=uuid.uuid4(),
        branch_id=branch_id,
        total_price=Decimal(str(total_price)),
        currency=currency,
        status=status,
        effective_from=effective_from,
        effective_until=effective_until,
    )


def _make_program(
    *,
    name='Reformer Pilates',
    status='ACTIVE',
    delivery_mode='GROUP_CLASS',
    credits=0,
    category_name='Pilates',
    program_type_name='Group Studio',
    branch_availabilities=None,
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        status=status,
        delivery_mode=delivery_mode,
        credits=credits,
        category=SimpleNamespace(name=category_name),
        program_type=SimpleNamespace(name=program_type_name),
        branch_availabilities=_FakeQS(branch_availabilities or []),
    )


def _make_version(
    *,
    pkg=None,
    ents=None,
    prices=None,
    version_number=1,
    status='ACTIVE',
    total_days=90,
    duration_value=3,
    duration_unit='MONTH',
    validity_days=90,
    is_trial=False,
    is_trial_package=False,
    only_for_trial=False,
    effective_from=None,
    effective_until=None,
    perks_config=None,
    name_snapshot=None,
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        package=pkg,
        version_number=version_number,
        status=status,
        name_snapshot=name_snapshot,
        total_days=total_days,
        duration_value=duration_value,
        duration_unit=duration_unit,
        validity_days=validity_days,
        is_trial=is_trial,
        is_trial_package=is_trial_package,
        only_for_trial=only_for_trial,
        effective_from=effective_from,
        effective_until=effective_until,
        perks_config=perks_config or {},
        entitlement_definitions=_FakeQS(ents or []),
        prices=_FakeQS(prices or []),
    )


def _make_pkg(
    *,
    org_id,
    name='Reformer Club',
    status='ACTIVE',
    program=None,
    versions=None,
    branch_availabilities=None,
):
    v_list = list(versions or [])

    def _get_active_version(as_of=None):
        active = [v for v in v_list if getattr(v, 'status', None) == 'ACTIVE']
        return active[0] if active else None

    pkg = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org_id,
        name=name,
        description='',
        status=status,
        program=program or _make_program(),
        branch_availabilities=_FakeQS(branch_availabilities or []),
        versions=_FakeQS(v_list),
        get_active_version=_get_active_version,
    )
    for v in v_list:
        v.package = pkg
    return pkg


class RecommendationEligibilityAndEntitlementTests(unittest.TestCase):
    def setUp(self):
        self.org_id = uuid.uuid4()
        self.other_org_id = uuid.uuid4()
        self.branch_id = uuid.uuid4()
        self.other_branch_id = uuid.uuid4()
        self.org = SimpleNamespace(id=self.org_id, name='Sweat Studio')
        self.branch = SimpleNamespace(id=self.branch_id, name='Indiranagar')
        self.now = timezone.now()

    def test_cross_tenant_package_rejected(self):
        ver = _make_version(
            ents=[_make_ent('CLASS_SESSION', units=24)],
            prices=[_make_price(12000)],
        )
        pkg = _make_pkg(org_id=self.other_org_id, versions=[ver])
        ok, err, _, _ = check_package_eligibility(pkg, organization=self.org, branch=self.branch, as_of=self.now)
        self.assertFalse(ok)
        self.assertIn('organization', err.lower())

    def test_branch_availability_enforced_for_program_and_package(self):
        ver = _make_version(
            ents=[_make_ent('CLASS_SESSION', units=24)],
            prices=[_make_price(12000)],
        )
        prog = _make_program(
            branch_availabilities=[
                SimpleNamespace(branch_id=self.other_branch_id, is_active=True, effective_from=None, effective_to=None)
            ]
        )
        pkg = _make_pkg(org_id=self.org_id, program=prog, versions=[ver])
        ok, err, _, _ = check_package_eligibility(pkg, organization=self.org, branch=self.branch, as_of=self.now)
        self.assertFalse(ok)
        self.assertIn('branch', err.lower())

        # Program active at branch, but package restricted to another branch
        prog_ok = _make_program(
            branch_availabilities=[
                SimpleNamespace(branch_id=self.branch_id, is_active=True, effective_from=None, effective_to=None)
            ]
        )
        pkg2 = _make_pkg(
            org_id=self.org_id,
            program=prog_ok,
            versions=[ver],
            branch_availabilities=[
                SimpleNamespace(branch_id=self.other_branch_id, status='ENABLED', available_from=None, available_until=None)
            ],
        )
        ok2, err2, _, _ = check_package_eligibility(pkg2, organization=self.org, branch=self.branch, as_of=self.now)
        self.assertFalse(ok2)
        self.assertIn('branch', err2.lower())

    def test_expired_version_and_expired_price_rejected(self):
        expired_ver = _make_version(
            ents=[_make_ent('CLASS_SESSION', units=12)],
            prices=[_make_price(8000)],
            effective_until=self.now - timedelta(days=1),
        )
        pkg = _make_pkg(org_id=self.org_id, versions=[expired_ver])
        ok, err, _, _ = check_package_eligibility(pkg, organization=self.org, branch=self.branch, as_of=self.now)
        self.assertFalse(ok)
        self.assertIn('expired', err.lower())

        active_ver_expired_price = _make_version(
            ents=[_make_ent('CLASS_SESSION', units=12)],
            prices=[_make_price(8000, effective_until=self.now - timedelta(days=1))],
        )
        pkg2 = _make_pkg(org_id=self.org_id, versions=[active_ver_expired_price])
        ok2, err2, _, _ = check_package_eligibility(pkg2, organization=self.org, branch=self.branch, as_of=self.now)
        self.assertFalse(ok2)
        self.assertIn('price', err2.lower())

    def test_branch_price_precedence_over_org_default(self):
        ver = _make_version(
            ents=[_make_ent('CLASS_SESSION', units=12)],
            prices=[
                _make_price(10000, branch_id=None),
                _make_price(11500, branch_id=self.branch_id),
            ],
        )
        price = resolve_active_price(ver, branch=self.branch, as_of=self.now)
        self.assertIsNotNone(price)
        self.assertEqual(price['total_price'], 11500.0)
        self.assertEqual(price['price_source'], 'branch')

        fallback_price = resolve_active_price(ver, branch=SimpleNamespace(id=self.other_branch_id), as_of=self.now)
        self.assertEqual(fallback_price['total_price'], 10000.0)
        self.assertEqual(fallback_price['price_source'], 'organization_default')

    def test_trial_packages_excluded_from_primary_recommendations(self):
        for flag in ('is_trial', 'is_trial_package', 'only_for_trial'):
            ver = _make_version(
                ents=[_make_ent('CLASS_SESSION', units=3)],
                prices=[_make_price(999)],
                **{flag: True},
            )
            pkg = _make_pkg(org_id=self.org_id, name=f'Trial {flag}', versions=[ver])
            ok, err, _, _ = check_package_eligibility(pkg, organization=self.org, branch=self.branch, as_of=self.now)
            self.assertFalse(ok, msg=f'{flag}=True should be excluded')
            self.assertIn('trial', err.lower())

    def test_unlimited_and_credit_wallet_and_mixed_entitlements_preserved(self):
        # 1. Unlimited OPEN_ACCESS is not converted into 365 sessions
        unlim_ver = _make_version(
            ents=[_make_ent('OPEN_ACCESS', unlimited=True)],
            prices=[_make_price(6000)],
            total_days=30,
        )
        unlim_pkg = _make_pkg(org_id=self.org_id, program=_make_program(delivery_mode='OPEN_ACCESS'), versions=[unlim_ver])
        unlim_ent = resolve_package_version_entitlements(unlim_pkg, unlim_ver, branch=self.branch, as_of=self.now)
        self.assertTrue(unlim_ent['has_unlimited_access'])
        self.assertEqual(unlim_ent['access_type'], 'UNLIMITED')
        self.assertTrue(unlim_ent['capacity_by_type']['OPEN_ACCESS']['is_unlimited'])
        self.assertEqual(unlim_ent['capacity_by_type']['OPEN_ACCESS']['units'], 0)

        # 2. CREDIT_WALLET with verified redemption rule vs unverified Program.credits alone
        cred_ver_verified = _make_version(
            ents=[_make_ent('CREDIT_WALLET', units=24, configuration={'credits_per_session': 2})],
            prices=[_make_price(9000)],
            total_days=60,
        )
        cred_pkg_ok = _make_pkg(org_id=self.org_id, program=_make_program(credits=2), versions=[cred_ver_verified])
        ent_ok = resolve_package_version_entitlements(cred_pkg_ok, cred_ver_verified, branch=self.branch, as_of=self.now)
        self.assertEqual(ent_ok['credit_wallet']['credits'], 24.0)
        self.assertEqual(ent_ok['credit_wallet']['estimated_sessions'], 12)
        self.assertTrue(ent_ok['credit_wallet']['has_verified_redemption_rule'])

        cred_ver_unverified = _make_version(
            ents=[_make_ent('CREDIT_WALLET', units=24)],
            prices=[_make_price(9000)],
            total_days=60,
        )
        cred_pkg_no_rule = _make_pkg(org_id=self.org_id, program=_make_program(credits=2), versions=[cred_ver_unverified])
        ent_no_rule = resolve_package_version_entitlements(cred_pkg_no_rule, cred_ver_unverified, branch=self.branch, as_of=self.now)
        self.assertEqual(ent_no_rule['credit_wallet']['credits'], 24.0)
        self.assertIsNone(ent_no_rule['credit_wallet']['estimated_sessions'])
        self.assertFalse(ent_no_rule['credit_wallet']['has_verified_redemption_rule'])

        # 3. Mixed entitlements stay separated
        mixed_ver = _make_version(
            ents=[
                _make_ent('PERSONAL_TRAINING_SESSION', units=8),
                _make_ent('CLASS_SESSION', units=16),
                _make_ent('ASSESSMENT', units=2),
            ],
            prices=[_make_price(24000)],
            total_days=90,
        )
        mixed_pkg = _make_pkg(org_id=self.org_id, versions=[mixed_ver])
        mixed_ent = resolve_package_version_entitlements(mixed_pkg, mixed_ver, branch=self.branch, as_of=self.now)
        self.assertEqual(mixed_ent['capacity_by_type']['PERSONAL_TRAINING_SESSION']['units'], 8.0)
        self.assertEqual(mixed_ent['capacity_by_type']['CLASS_SESSION']['units'], 16.0)
        self.assertEqual(mixed_ent['capacity_by_type']['ASSESSMENT']['units'], 2.0)


class RecommendationScoringAndRankingTests(unittest.TestCase):
    def setUp(self):
        self.org_id = uuid.uuid4()
        self.branch_id = uuid.uuid4()
        self.org = SimpleNamespace(id=self.org_id, name='Sweat Studio')
        self.branch = SimpleNamespace(id=self.branch_id, name='Indiranagar')

    def _build_catalog(self):
        p_pt = _make_pkg(
            org_id=self.org_id,
            name='1-on-1 Posture Rehab PT (24 Sessions)',
            program=_make_program(name='Posture PT', delivery_mode='PERSONAL_TRAINING', category_name='Pilates', program_type_name='1-on-1'),
            versions=[
                _make_version(
                    ents=[_make_ent('PERSONAL_TRAINING_SESSION', units=24), _make_ent('ASSESSMENT', units=2)],
                    prices=[_make_price(32000)],
                    total_days=90,
                )
            ],
        )
        p_group = _make_pkg(
            org_id=self.org_id,
            name='3-Month Reformer Group Membership',
            program=_make_program(name='Reformer Pilates', delivery_mode='GROUP_CLASS', category_name='Pilates', program_type_name='Group'),
            versions=[
                _make_version(
                    ents=[_make_ent('CLASS_SESSION', units=36)],
                    prices=[_make_price(14000)],
                    total_days=90,
                )
            ],
        )
        p_flex = _make_pkg(
            org_id=self.org_id,
            name='30-Day Starter Studio Pass',
            program=_make_program(name='Strength Group', delivery_mode='GROUP_CLASS', category_name='Strength', program_type_name='Group'),
            versions=[
                _make_version(
                    ents=[_make_ent('CLASS_SESSION', units=12)],
                    prices=[_make_price(5500)],
                    total_days=30,
                )
            ],
        )
        p_hybrid = _make_pkg(
            org_id=self.org_id,
            name='Hybrid Studio & Home Coaching',
            program=_make_program(name='Hybrid Coaching', delivery_mode='HYBRID', category_name='Pilates', program_type_name='Hybrid'),
            versions=[
                _make_version(
                    ents=[_make_ent('CLASS_SESSION', units=24), _make_ent('PERSONAL_TRAINING_SESSION', units=4)],
                    prices=[_make_price(18000)],
                    total_days=90,
                )
            ],
        )
        p_bootcamp = _make_pkg(
            org_id=self.org_id,
            name='High-Intensity Bootcamp',
            program=_make_program(name='HIIT Bootcamp', delivery_mode='GROUP_CLASS', category_name='Conditioning', program_type_name='Group'),
            versions=[
                _make_version(
                    ents=[_make_ent('CLASS_SESSION', units=36)],
                    prices=[_make_price(4500)],
                    total_days=90,
                )
            ],
        )
        return [p_pt, p_group, p_flex, p_hybrid, p_bootcamp]

    def test_safety_gating_excludes_uncoached_bootcamp_when_medical_deferred(self):
        catalog = self._build_catalog()
        with patch('apps.tenant_core.services_assessment_recommendation.Package') as MockPkg:
            MockPkg.objects.using.return_value = _FakeQS(catalog)
            profile = build_requirement_profile(
                target_goal='POSTURE_ALIGNMENT',
                preferred_training_style='PILATES',
                weekly_frequency_days=3,
                target_timeline_months=3,
                screening_outcome='DEFER_MEDICAL_CLEARANCE',
            )
            res = recommend_packages_for_inputs(organization=self.org, branch=self.branch, profile=profile)
        names = [r['name'] for r in res['recommendations']]
        self.assertNotIn('High-Intensity Bootcamp', names)

    def test_budget_normalization_when_budget_skipped_and_distinct_categories(self):
        catalog = self._build_catalog()
        with patch('apps.tenant_core.services_assessment_recommendation.Package') as MockPkg:
            MockPkg.objects.using.return_value = _FakeQS(catalog)
            profile_no_budget = build_requirement_profile(
                target_goal='POSTURE_ALIGNMENT',
                preferred_training_style='PILATES',
                weekly_frequency_days=3,
                target_timeline_months=3,
                goal_discovery_answers={'preferred_format': 'Studio', 'budget_comfort': 'Prefer to discuss'},
            )
            res = recommend_packages_for_inputs(organization=self.org, branch=self.branch, profile=profile_no_budget)

        self.assertEqual(res['status'], 'MATCHED')
        recs = res['recommendations']
        pkg_ids = [r['package_id'] for r in recs]
        categories = [r['category'] for r in recs]
        self.assertEqual(len(pkg_ids), len(set(pkg_ids)), 'Duplicate packages across categories must not appear')
        self.assertNotIn('Within Your Budget', categories)
        self.assertIn('Best Overall Fit', categories)
        self.assertTrue(all(0.0 <= r['staff_details']['suitability_score'] <= 100.0 for r in recs))

        # With explicit budget comfort, "Within Your Budget" appears when an eligible plan fits
        with patch('apps.tenant_core.services_assessment_recommendation.Package') as MockPkg:
            MockPkg.objects.using.return_value = _FakeQS(catalog)
            profile_budget = build_requirement_profile(
                target_goal='POSTURE_ALIGNMENT',
                preferred_training_style='PILATES',
                weekly_frequency_days=3,
                target_timeline_months=3,
                goal_discovery_answers={'preferred_format': 'Studio', 'budget_comfort': 'Standard studio plan'},
            )
            res_budget = recommend_packages_for_inputs(organization=self.org, branch=self.branch, profile=profile_budget)
        self.assertIn('Within Your Budget', [r['category'] for r in res_budget['recommendations']])

    def test_low_confidence_does_not_force_expensive_pt(self):
        catalog = self._build_catalog()
        with patch('apps.tenant_core.services_assessment_recommendation.Package') as MockPkg:
            MockPkg.objects.using.return_value = _FakeQS(catalog)
            profile = build_requirement_profile(
                target_goal='FAT_LOSS',
                preferred_training_style='PILATES',
                weekly_frequency_days=3,
                target_timeline_months=3,
                training_experience='INTERMEDIATE',
                member_confidence_score=4,
                screening_outcome='CLEARED',
                goal_discovery_answers={'preferred_format': 'Studio', 'budget_comfort': 'Standard studio plan'},
            )
            res = recommend_packages_for_inputs(organization=self.org, branch=self.branch, profile=profile)
        top = res['recommendations'][0]
        self.assertEqual(top['name'], '3-Month Reformer Group Membership')

    def test_no_match_when_no_eligible_packages_exist(self):
        with patch('apps.tenant_core.services_assessment_recommendation.Package') as MockPkg:
            MockPkg.objects.using.return_value = _FakeQS([])
            profile = build_requirement_profile(target_goal='FAT_LOSS')
            res = recommend_packages_for_inputs(organization=self.org, branch=self.branch, profile=profile)
        self.assertEqual(res['status'], 'NO_MATCH')
        self.assertEqual(res['recommendations'], [])
        self.assertIn('No suitable membership package', res['recommendation_reason'])

    def test_snapshot_staleness_detection(self):
        catalog = self._build_catalog()
        with patch('apps.tenant_core.services_assessment_recommendation.Package') as MockPkg:
            MockPkg.objects.using.return_value = _FakeQS(catalog)
            profile = build_requirement_profile(target_goal='FAT_LOSS', preferred_training_style='PILATES')
            res = recommend_packages_for_inputs(organization=self.org, branch=self.branch, profile=profile)

        assessment = SimpleNamespace(
            organization=self.org,
            branch=self.branch,
            target_goal='FAT_LOSS',
            preferred_training_style='PILATES',
            weekly_frequency_days=3,
            target_timeline_months=3,
            training_experience='BEGINNER',
            perceived_barrier='',
            member_confidence_score=None,
            readiness_stage='',
            par_q_outcome='CLEARED',
            capability_matrix={},
            goal_discovery_answers={},
            package_recommendation_snapshot={'source_hash': res['source_hash']},
        )
        with patch('apps.tenant_core.services_assessment_recommendation.Package') as MockPkg:
            MockPkg.objects.using.return_value = _FakeQS(catalog)
            self.assertFalse(is_recommendation_stale(assessment))

        assessment.target_goal = 'MUSCLE_BUILDING'
        with patch('apps.tenant_core.services_assessment_recommendation.Package') as MockPkg:
            MockPkg.objects.using.return_value = _FakeQS(catalog)
            self.assertTrue(is_recommendation_stale(assessment))

    def test_deterministic_tie_breaking(self):
        p_a = _make_pkg(
            org_id=self.org_id,
            name='Alpha Pilates',
            program=_make_program(delivery_mode='GROUP_CLASS', category_name='Pilates'),
            versions=[_make_version(ents=[_make_ent('CLASS_SESSION', units=24)], prices=[_make_price(12000)], total_days=90, name_snapshot='Alpha Pilates')],
        )
        p_b = _make_pkg(
            org_id=self.org_id,
            name='Beta Pilates',
            program=_make_program(delivery_mode='GROUP_CLASS', category_name='Pilates'),
            versions=[_make_version(ents=[_make_ent('CLASS_SESSION', units=24)], prices=[_make_price(12000)], total_days=90, name_snapshot='Beta Pilates')],
        )
        # Ensure deterministic UUID ordering between versions
        v_a = p_a.versions._items[0]
        v_b = p_b.versions._items[0]
        v_a.id = uuid.UUID('00000000-0000-0000-0000-000000000001')
        v_b.id = uuid.UUID('00000000-0000-0000-0000-000000000002')
        profile = build_requirement_profile(target_goal='FAT_LOSS', preferred_training_style='PILATES', weekly_frequency_days=2, target_timeline_months=3)
        s_a = score_package_for_profile(p_a, v_a, resolve_package_version_entitlements(p_a, v_a), profile)
        s_b = score_package_for_profile(p_b, v_b, resolve_package_version_entitlements(p_b, v_b), profile)
        self.assertEqual(s_a['score'], s_b['score'])

        with patch('apps.tenant_core.services_assessment_recommendation.Package') as MockPkg:
            MockPkg.objects.using.return_value = _FakeQS([p_b, p_a])
            res = recommend_packages_for_inputs(organization=self.org, branch=self.branch, profile=profile)
        self.assertEqual(res['recommendations'][0]['name'], 'Alpha Pilates')


if __name__ == '__main__':
    unittest.main()
