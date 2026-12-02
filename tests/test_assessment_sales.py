"""Pure unit tests for Phase 3 motivational discovery & objection guide (no database required)."""

import os
import unittest
from types import SimpleNamespace

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()

from apps.tenant_core.services_assessment_sales import (  # noqa: E402
    FOLLOWUP_OUTCOMES,
    OUTCOME_TO_LEAD_STATUS,
    get_objection_guide,
)


class SalesDiscoveryAndObjectionTests(unittest.TestCase):
    def test_price_objection_returns_price_card(self):
        a = SimpleNamespace(
            primary_objection='PRICE',
            member_confidence_score=8,
            perceived_barrier='budget',
            recommended_package_id=None,
        )
        cards = get_objection_guide(a)
        keys = {c['key'] for c in cards}
        self.assertIn('PRICE', keys)

    def test_low_confidence_adds_support_card(self):
        a = SimpleNamespace(
            primary_objection='TIME',
            member_confidence_score=5,
            perceived_barrier='',
            recommended_package_id=None,
        )
        cards = get_objection_guide(a)
        keys = {c['key'] for c in cards}
        self.assertIn('TIME', keys)
        self.assertIn('LOW_CONFIDENCE', keys)

    def test_no_objection_with_barrier_anchors_barrier(self):
        a = SimpleNamespace(
            primary_objection='NONE',
            member_confidence_score=9,
            perceived_barrier='Evening travel',
            recommended_package_id=None,
        )
        cards = get_objection_guide(a)
        self.assertEqual(cards[0]['key'], 'BARRIER_ANCHOR')
        self.assertIn('Evening travel', cards[0]['acknowledge'])

    def test_no_objection_high_confidence_returns_ready_close(self):
        a = SimpleNamespace(
            primary_objection='NONE',
            member_confidence_score=9,
            perceived_barrier='',
            recommended_package_id=None,
        )
        cards = get_objection_guide(a)
        self.assertEqual(cards[0]['key'], 'READY_CLOSE')

    def test_outcome_to_lead_status_and_followup_sets(self):
        self.assertEqual(OUTCOME_TO_LEAD_STATUS['CONVERTED_MEMBERSHIP'], 'CONVERTED')
        self.assertEqual(OUTCOME_TO_LEAD_STATUS['FOLLOW_UP_SCHEDULED'], 'FOLLOW_UP_PENDING')
        self.assertEqual(OUTCOME_TO_LEAD_STATUS['DECLINED_PRICE'], 'NOT_INTERESTED')
        self.assertIn('FOLLOW_UP_SCHEDULED', FOLLOWUP_OUTCOMES)
        self.assertNotIn('DECLINED_PRICE', FOLLOWUP_OUTCOMES)
        self.assertNotIn('CONVERTED_MEMBERSHIP', FOLLOWUP_OUTCOMES)


if __name__ == '__main__':
    unittest.main()
