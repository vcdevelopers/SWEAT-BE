from datetime import date, timedelta

from django.test import SimpleTestCase

from apps.tenant_core.views_mobile import _should_hide_expired_credit_pack


class MobileMyCreditsExpiryFilterTests(SimpleTestCase):
    def setUp(self):
        self.today = date(2026, 12, 18)

    def test_active_pack_over_144_sessions_remains_visible(self):
        self.assertFalse(
            _should_hide_expired_credit_pack(
                'ACTIVE', 200, self.today + timedelta(days=5), self.today
            )
        )

    def test_expired_pack_over_144_sessions_is_hidden(self):
        self.assertTrue(
            _should_hide_expired_credit_pack(
                'EXPIRED', 145, self.today - timedelta(days=10), self.today
            )
        )

    def test_expired_pack_with_144_sessions_is_hidden_only_after_90_days(self):
        self.assertFalse(
            _should_hide_expired_credit_pack(
                'EXPIRED', 144, self.today - timedelta(days=90), self.today
            )
        )
        self.assertTrue(
            _should_hide_expired_credit_pack(
                'EXPIRED', 144, self.today - timedelta(days=91), self.today
            )
        )
