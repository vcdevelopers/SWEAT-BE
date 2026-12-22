"""Unit tests for TimeWatch TWAPI error handling and push-access past-start grace window."""
from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.tenant_core import services_timewatch
from apps.tenant_core.management.commands import timewatch_push_access


def _mock_resp(payload: dict, status_code: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = str(payload)
    return resp


class TimeWatchClientErrorTests(SimpleTestCase):
    """Ensure write calls raise TimeWatchError on Success=false while read calls stay tolerant."""

    @override_settings(TIMEWATCH_API_BASE_URL='http://127.0.0.1:9600/TimeWatchAPI/', TIMEWATCH_API_KEY='test-key')
    @patch('apps.tenant_core.services_timewatch.requests.post')
    def test_add_user_raises_on_success_false(self, mock_post):
        mock_post.return_value = _mock_resp({'Success': False, 'Message': 'Device offline'})
        with self.assertRaises(services_timewatch.TimeWatchError) as ctx:
            services_timewatch.add_user(
                user_id='100001',
                name='Test Member',
                device_id='TW30000006260171',
                card='A1B2C3D4E5F67890',
            )
        self.assertIn('Device offline', str(ctx.exception))

    @override_settings(TIMEWATCH_API_BASE_URL='http://127.0.0.1:9600/TimeWatchAPI/', TIMEWATCH_API_KEY='test-key')
    @patch('apps.tenant_core.services_timewatch.requests.post')
    def test_delete_user_raises_on_success_false(self, mock_post):
        mock_post.return_value = _mock_resp({'Success': False, 'Message': 'Delete failed'})
        with self.assertRaises(services_timewatch.TimeWatchError) as ctx:
            services_timewatch.delete_user(user_id='100001', device_id='TW30000006260171')
        self.assertIn('Delete failed', str(ctx.exception))

    @override_settings(TIMEWATCH_API_BASE_URL='http://127.0.0.1:9600/TimeWatchAPI/', TIMEWATCH_API_KEY='test-key')
    @patch('apps.tenant_core.services_timewatch.requests.post')
    def test_get_punch_data_does_not_raise_on_success_false(self, mock_post):
        mock_post.return_value = _mock_resp({'Success': False, 'Message': 'No data found', 'Data': []})
        punches = services_timewatch.get_punch_data('2026-12-22', '2026-12-22')
        self.assertEqual(punches, [])


class TimeWatchPushWindowTests(SimpleTestCase):
    """Ensure timewatch_push_access includes classes up to PAST_START_GRACE_MIN past start."""

    def test_past_start_grace_window_covers_10_min_after_start(self):
        self.assertGreaterEqual(timewatch_push_access.PAST_START_GRACE_MIN, 10)

        now = timezone.now()
        cmd = timewatch_push_access.Command()
        cmd.stdout = StringIO()

        fake_b_qs = MagicMock()
        fake_b_qs.select_related.return_value = fake_b_qs
        fake_b_qs.filter.return_value = fake_b_qs
        fake_b_qs.__getitem__.return_value = []

        fake_t_qs = MagicMock()
        fake_t_qs.select_related.return_value = fake_t_qs
        fake_t_qs.filter.return_value = fake_t_qs
        fake_t_qs.exclude.return_value = fake_t_qs
        fake_t_qs.__getitem__.return_value = []

        with (
            patch('django.utils.timezone.now', return_value=now),
            patch('apps.tenant_core.models_bookings.Booking.objects') as b_mgr,
            patch('apps.tenant_core.models_crm.TrialBooking.objects') as t_mgr,
        ):
            b_mgr.using.return_value = fake_b_qs
            t_mgr.using.return_value = fake_t_qs
            cmd._run('sweat', {'booking': None, 'window_min': 45, 'member': None, 'branch': None, 'dry_run': True})

        expected_gte = now - timedelta(minutes=timewatch_push_access.PAST_START_GRACE_MIN)
        b_kwargs = fake_b_qs.filter.call_args.kwargs
        t_kwargs = fake_t_qs.filter.call_args.kwargs
        self.assertEqual(b_kwargs['occurrence__start_at__gte'], expected_gte)
        self.assertEqual(t_kwargs['scheduled_start__gte'], expected_gte)
