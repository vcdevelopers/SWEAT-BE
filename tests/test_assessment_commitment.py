"""Unit tests for Phase 4 Enhancement: Personalized Transformation Commitment Engine (M2-M3)."""

import os
import unittest
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()

from apps.tenant_core.services_assessment_commitment import (  # noqa: E402
    approve_commitment_summary,
    build_commitment_summary,
    get_effective_commitment_status,
    resolve_package_entitlements,
    validate_commitment_summary,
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
        return _FakeQS(res)

    def order_by(self, *_args):
        return self

    def __iter__(self):
        return iter(self._items)


def _make_ent(etype, units=None, unlimited=False, validity_days=None, status='ACTIVE'):
    return SimpleNamespace(
        entitlement_type=etype,
        allocated_units=Decimal(str(units)) if units is not None else None,
        is_unlimited=unlimited,
        validity_days=validity_days,
        configuration={},
        status=status,
    )


def _make_version(pkg, ents, perks=None, name_snapshot='Monthly Unlimited Fitness Pass'):
    return SimpleNamespace(
        id=uuid.uuid4(),
        package=pkg,
        name_snapshot=name_snapshot,
        duration_value=1,
        duration_unit='MONTH',
        perks_config=perks or {},
        entitlement_definitions=_FakeQS(ents),
    )


def _make_assessment(**overrides):
    org_id = overrides.pop('organization_id', uuid.uuid4())
    base = {
        'id': uuid.uuid4(),
        'organization_id': org_id,
        'target_goal': 'FAT_LOSS',
        'stated_goal_outcome': 'Feel lighter and stronger',
        'motivation_why': 'have to attend wedding.',
        'past_attempts_summary': 'Home workouts',
        'perceived_barrier': 'Time',
        'weekly_frequency_days': 3,
        'member_confidence_score': 7,
        'readiness_stage': 'READY_THIS_WEEK',
        'goal_discovery_answers': {
            'trying_duration': '3–6 months',
            'desired_outcome_change': 'Confidence',
            'preferred_format': 'Studio',
            'time_preference': 'Morning',
            'budget_comfort': 'Standard studio plan',
        },
        'capability_matrix': {'core': 'Developing', 'mobility': 'Within Protocol'},
        'screening_outcome': 'CLEARED',
        'recommended_package_id': None,
        'recommended_package': None,
        'recommended_package_version': None,
        'nutrition_plan_status': 'NOT_GENERATED',
        'nutrition_onboarding_status': 'NOT_OFFERED',
        'reassessment_due_date': date(2027, 1, 20),
        'reassessment_interval_weeks': 6,
        'commitment_status': 'NOT_GENERATED',
        'commitment_summary': {},
        'commitment_reviewed_by': None,
        'commitment_reviewed_at': None,
        'save': lambda **kwargs: None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


class CommitmentEngineTests(unittest.TestCase):
    def test_wedding_motivation_normalizes_fragment_and_excludes_sensitive_keys(self):
        a = _make_assessment()
        summary = build_commitment_summary(a)
        self.assertEqual(summary['headline'], 'Your Transformation Starts Here')
        self.assertNotIn('status', summary)
        self.assertIn('special day', summary['personalized_headline'].lower())
        self.assertNotIn('have to attend wedding.', summary['personal_why']['message'])
        self.assertNotIn('budget_comfort', str(summary))
        self.assertNotIn('Standard studio plan', str(summary))
        self.assertNotIn('FAT_LOSS', str(summary))
        self.assertNotIn('READY_THIS_WEEK', str(summary))

    def test_entitlement_resolver_uses_exact_quantities_and_never_assumes_unlimited(self):
        org_id = uuid.uuid4()
        pkg = SimpleNamespace(id=uuid.uuid4(), organization_id=org_id, name='Starter PT Pack')
        ver = _make_version(
            pkg,
            [
                _make_ent('PERSONAL_TRAINING_SESSION', units=4, unlimited=False),
                _make_ent('CLASS_SESSION', units=12, unlimited=False, validity_days=30),
                _make_ent('ASSESSMENT', units=1, unlimited=False),
                _make_ent('CLASS_SESSION', units=99, unlimited=True, status='INACTIVE'),
            ],
            name_snapshot='Starter PT Pack v2',
        )
        a = _make_assessment(
            organization_id=org_id,
            recommended_package_id=pkg.id,
            recommended_package=pkg,
            recommended_package_version=ver,
            nutrition_plan_status='APPROVED',
        )
        ent = resolve_package_entitlements(a)
        self.assertEqual(ent['version_source'], 'recommended_package_version')
        self.assertIn('4 personal training sessions included', ent['verified_benefits'])
        self.assertIn('12 group classes included (valid 30 days)', ent['verified_benefits'])
        self.assertIn('1 fitness assessment included', ent['verified_benefits'])
        self.assertFalse(any('99' in b or 'Unlimited' in b for b in ent['verified_benefits']))
        # Approved nutrition plan does NOT imply nutrition coaching is included in membership
        self.assertFalse(ent['has_nutrition_service'])

        summary = build_commitment_summary(a)
        self.assertTrue(summary['starter_nutrition']['approved_plan_available'])
        self.assertFalse(summary['membership']['nutrition_service_included'])

    def test_cross_tenant_package_blocked(self):
        pkg = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), name='Other Org Pkg')
        ver = _make_version(pkg, [_make_ent('OPEN_ACCESS', unlimited=True)])
        a = _make_assessment(
            organization_id=uuid.uuid4(),
            recommended_package_id=pkg.id,
            recommended_package=pkg,
            recommended_package_version=ver,
        )
        ent = resolve_package_entitlements(a)
        self.assertEqual(ent['version_source'], 'tenant_mismatch_blocked')
        self.assertEqual(ent['verified_benefits'], [])

    def test_missing_package_and_missing_reassessment_date_handled_cleanly(self):
        a = _make_assessment(
            target_goal='MUSCLE_BUILDING',
            motivation_why='',
            perceived_barrier='',
            past_attempts_summary='',
            reassessment_due_date=None,
            member_confidence_score=3,
            readiness_stage='NEEDS_TIME',
        )
        summary = build_commitment_summary(a)
        self.assertEqual(summary['membership']['verified_benefits'], [])
        self.assertIsNone(summary['progress_milestone']['reassessment_due_date'])
        self.assertEqual(summary['next_step']['action'], 'CHOOSE_START_DATE')

    def test_confidence_and_readiness_drive_next_step_without_leaking_labels(self):
        a_low = _make_assessment(member_confidence_score=3, readiness_stage='')
        self.assertEqual(build_commitment_summary(a_low)['next_step']['action'], 'BOOK_STARTER_SESSION')

        a_mid = _make_assessment(member_confidence_score=6, readiness_stage='')
        self.assertEqual(build_commitment_summary(a_mid)['next_step']['action'], 'LOCK_FIRST_SESSIONS')

        a_price = _make_assessment(member_confidence_score=8, readiness_stage='PRICE_SENSITIVE')
        s_price = build_commitment_summary(a_price)
        self.assertEqual(s_price['next_step']['action'], 'REVIEW_OPTIONS')
        self.assertNotIn('PRICE_SENSITIVE', str(s_price))

    def test_staleness_detection_and_approval_block(self):
        a = _make_assessment()
        a.commitment_summary = build_commitment_summary(a)
        a.commitment_status = 'APPROVED'
        self.assertEqual(get_effective_commitment_status(a), 'APPROVED')

        # Mutate weekly_frequency_days -> becomes STALE
        a.weekly_frequency_days = 5
        self.assertEqual(get_effective_commitment_status(a), 'STALE')
        with self.assertRaises(ValueError):
            approve_commitment_summary(a, reviewer_user=SimpleNamespace(id=uuid.uuid4()))

    def test_validation_rejects_duplicate_status_and_raw_enums(self):
        a = _make_assessment()
        summary = build_commitment_summary(a)
        summary_with_status = {**summary, 'status': 'APPROVED'}
        with self.assertRaises(ValueError):
            validate_commitment_summary(summary_with_status)

        bad_enum = {**summary, 'personalized_headline': 'Goal FAT_LOSS now'}
        with self.assertRaises(ValueError):
            validate_commitment_summary(bad_enum)

    def test_ai_polish_succeeds_with_valid_sanitized_json(self):
        import json
        from unittest.mock import patch

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return json.dumps({
                    'choices': [{
                        'message': {
                            'content': json.dumps({
                                'personalized_headline': 'Step into your celebration feeling confident and strong.',
                                'personal_why_message': 'You are starting with a meaningful milestone ahead.',
                                'transformation_vision_message': 'Build steady habits that last well beyond the event.',
                            })
                        }
                    }]
                }).encode('utf-8')

        a = _make_assessment()
        with patch.dict(os.environ, {'NVIDIA_API_KEY': 'test-key', 'NVIDIA_COMMITMENT_MODEL': 'test-model'}), \
                patch('urllib.request.urlopen', return_value=_FakeResp()):
            summary = build_commitment_summary(a, use_ai=True)

        self.assertEqual(summary['generation_source'], 'NVIDIA_AI_ASSISTED')
        self.assertEqual(summary['weekly_commitment']['sessions_per_week'], 3)
        self.assertEqual(summary['personalized_headline'], 'Step into your celebration feeling confident and strong.')

    def test_ai_polish_falls_back_to_deterministic_on_raw_enum_or_error(self):
        import json
        from unittest.mock import patch

        class _BadResp:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return json.dumps({
                    'choices': [{
                        'message': {
                            'content': json.dumps({
                                'personalized_headline': 'Achieve FAT_LOSS fast!',
                            })
                        }
                    }]
                }).encode('utf-8')

        a = _make_assessment()
        with patch.dict(os.environ, {'NVIDIA_API_KEY': 'test-key', 'NVIDIA_COMMITMENT_MODEL': 'test-model'}), \
                patch('urllib.request.urlopen', return_value=_BadResp()):
            summary = build_commitment_summary(a, use_ai=True)

        self.assertEqual(summary['generation_source'], 'DETERMINISTIC')
        self.assertNotIn('FAT_LOSS', str(summary))

    def test_portal_report_serializer_vitals_bmi_valid_and_missing(self):
        from apps.tenant_core.serializers_assessment import MemberAssessmentPortalReportSerializer

        ser = MemberAssessmentPortalReportSerializer()
        with_calc = SimpleNamespace(
            measured_height_cm=175,
            measured_weight_kg=80,
            waist_circumference_cm=90,
            calculated_bmi=26.1,
            resting_heart_rate_bpm=68,
            resting_blood_pressure='120/80',
        )
        self.assertEqual(ser.get_vitals(with_calc)['bmi'], 26.1)

        with_derived = SimpleNamespace(
            measured_height_cm=165,
            measured_weight_kg=60,
            waist_circumference_cm=None,
            calculated_bmi=None,
            resting_heart_rate_bpm=None,
            resting_blood_pressure='',
        )
        self.assertEqual(ser.get_vitals(with_derived)['bmi'], 22.0)

        with_missing = SimpleNamespace(
            measured_height_cm=None,
            measured_weight_kg=None,
            waist_circumference_cm=None,
            calculated_bmi=None,
            resting_heart_rate_bpm=None,
            resting_blood_pressure='',
        )
        vitals_missing = ser.get_vitals(with_missing)
        self.assertIsNone(vitals_missing['bmi'])
        self.assertIsNone(vitals_missing['height_cm'])
        self.assertIsNone(vitals_missing['weight_kg'])


if __name__ == '__main__':
    unittest.main()
