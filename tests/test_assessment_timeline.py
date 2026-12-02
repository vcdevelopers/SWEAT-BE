"""
Tests for the transformation timeline.

The specification forbids promising a result by a fixed date and requires a range whose
assumptions are visible, recalculated at reassessment from what actually happened. These
tests exist to keep it a range.
"""

import unittest

from apps.tenant_core.services_assessment_timeline import (
    _round_half_up,
    _run_dynamic_weight_model,
    build_dynamic_checkpoints,
    estimate_timeline,
)


class RangeShapeTests(unittest.TestCase):

    def test_a_range_is_returned_never_a_single_date(self):
        out = estimate_timeline(goal='FAT_LOSS', current_weight_kg=80, target_weight_kg=74)
        self.assertIsNotNone(out['weeks_low'])
        self.assertIsNotNone(out['weeks_high'])
        self.assertLess(out['weeks_low'], out['weeks_high'])
        self.assertNotIn('date', out)

    def test_every_estimate_shows_its_assumptions(self):
        out = estimate_timeline(goal='FAT_LOSS', current_weight_kg=80, target_weight_kg=74)
        self.assertTrue(out['assumptions'])
        self.assertTrue(out['is_estimate'])
        self.assertIn('not a promise', out['disclosure'])

    def test_a_bigger_change_takes_longer(self):
        small = estimate_timeline(goal='FAT_LOSS', current_weight_kg=80, target_weight_kg=78)
        large = estimate_timeline(goal='FAT_LOSS', current_weight_kg=80, target_weight_kg=70)
        self.assertGreater(large['weeks_high'], small['weeks_high'])

    def test_training_more_often_shortens_the_range(self):
        rare = estimate_timeline(goal='FAT_LOSS', current_weight_kg=80, target_weight_kg=74,
                                 weekly_frequency_days=2)
        often = estimate_timeline(goal='FAT_LOSS', current_weight_kg=80, target_weight_kg=74,
                                  weekly_frequency_days=4)
        self.assertLessEqual(often['weeks_high'], rare['weeks_high'])

    def test_no_measurable_target_falls_back_to_capability_progression(self):
        out = estimate_timeline(goal='POSTURE_ALIGNMENT')
        self.assertIsNotNone(out['weeks_low'])
        self.assertIn('strength', out['driver'])

    def test_a_target_already_reached_does_not_produce_a_weight_range(self):
        out = estimate_timeline(goal='FAT_LOSS', current_weight_kg=70, target_weight_kg=74)
        self.assertIn('strength', out['driver'])

    def test_very_low_frequency_is_warned_about(self):
        out = estimate_timeline(goal='FAT_LOSS', current_weight_kg=80, target_weight_kg=74,
                                weekly_frequency_days=1)
        self.assertTrue(any('do not hold' in w for w in out['warnings']))


class RecalculationTests(unittest.TestCase):
    """At reassessment the member's own trend replaces the generic rate."""

    def test_observed_trend_overrides_the_assumed_rate(self):
        out = estimate_timeline(
            goal='FAT_LOSS', current_weight_kg=78, target_weight_kg=72,
            observed={'weeks_elapsed': 6, 'weight_change_kg': 2.0, 'remaining_kg': 6.0},
        )
        self.assertEqual(out['basis'], 'observed')
        self.assertAlmostEqual(out['observed_rate_per_week'], 0.333, places=2)

    def test_a_slower_member_gets_a_longer_range(self):
        fast = estimate_timeline(
            goal='FAT_LOSS', current_weight_kg=78, target_weight_kg=72,
            observed={'weeks_elapsed': 6, 'weight_change_kg': 3.0, 'remaining_kg': 6.0})
        slow = estimate_timeline(
            goal='FAT_LOSS', current_weight_kg=78, target_weight_kg=72,
            observed={'weeks_elapsed': 6, 'weight_change_kg': 1.0, 'remaining_kg': 6.0})
        self.assertGreater(slow['weeks_high'], fast['weeks_high'])

    def test_too_short_a_window_falls_back_and_says_so(self):
        out = estimate_timeline(
            goal='FAT_LOSS', current_weight_kg=78, target_weight_kg=72,
            observed={'weeks_elapsed': 1, 'weight_change_kg': 0.4, 'remaining_kg': 6.0})
        self.assertEqual(out['basis'], 'planned')
        self.assertTrue(any('Not enough observed change' in w for w in out['warnings']))

    def test_poor_attendance_is_surfaced(self):
        out = estimate_timeline(
            goal='FAT_LOSS', current_weight_kg=78, target_weight_kg=72,
            observed={'weeks_elapsed': 6, 'weight_change_kg': 2.0, 'remaining_kg': 6.0,
                      'sessions_attended': 8, 'sessions_planned': 18})
        self.assertEqual(out['attendance_pct'], 44)
        self.assertTrue(any('Attendance is 44%' in w for w in out['warnings']))

    def test_good_attendance_raises_no_warning(self):
        out = estimate_timeline(
            goal='FAT_LOSS', current_weight_kg=78, target_weight_kg=72,
            observed={'weeks_elapsed': 6, 'weight_change_kg': 2.0, 'remaining_kg': 6.0,
                      'sessions_attended': 17, 'sessions_planned': 18})
        self.assertFalse(any('Attendance' in w for w in out['warnings']))


class Phase1DaysAndDynamicCheckpointTests(unittest.TestCase):

    def test_dynamic_checkpoints_match_three_equal_intervals(self):
        for total_days, expected in (
            (100, (33, 67, 100)),
            (270, (90, 180, 270)),
            (300, (100, 200, 300)),
            (9, (3, 6, 9)),
        ):
            cps = build_dynamic_checkpoints(total_days)
            self.assertEqual(len(cps), 3)
            self.assertEqual(tuple(c['offset_days'] for c in cps), expected)
            self.assertEqual([c['id'] for c in cps], ['checkpoint_1', 'checkpoint_2', 'checkpoint_3'])

    def test_days_range_and_checkpoints_returned_for_long_goal(self):
        out = estimate_timeline(goal='FAT_LOSS', current_weight_kg=90, target_weight_kg=72, weekly_frequency_days=3)
        self.assertEqual(out['status'], 'ESTIMATED')
        self.assertIsNotNone(out['days_low'])
        self.assertIsNotNone(out['days_high'])
        self.assertLess(out['days_low'], out['days_high'])
        self.assertIn('days', out['estimated_days_display'])
        self.assertEqual(len(out['milestones']), 3)
        self.assertGreater(out['days_high'], 90)
        self.assertEqual(out['milestones'][-1]['offset_days'], out['planning_duration_days'])

    def test_weight_gain_strategy_uses_target_above_current(self):
        out = estimate_timeline(goal='WEIGHT_GAIN', current_weight_kg=60, target_weight_kg=66, weekly_frequency_days=3)
        self.assertEqual(out['status'], 'ESTIMATED')
        self.assertEqual(out['goal_metric'], 'weight_kg')
        self.assertGreater(out['days_high'], out['days_low'])

    def test_abdominal_definition_missing_data_returns_insufficient_data(self):
        out = estimate_timeline(goal='ABDOMINAL_DEFINITION')
        self.assertEqual(out['status'], 'INSUFFICIENT_DATA')
        self.assertIsNone(out['days_low'])
        self.assertTrue(out['missing_inputs'])

    def test_abdominal_definition_with_waist_proxy_returns_estimated_days(self):
        out = estimate_timeline(
            goal='ABDOMINAL_DEFINITION',
            current_waist_cm=94.0,
            target_metric='waist_cm',
            baseline_value=94.0,
            target_value=82.0,
            target_unit='cm',
            weekly_frequency_days=4,
        )
        self.assertEqual(out['status'], 'ESTIMATED')
        self.assertEqual(out['goal_metric'], 'waist_cm')
        self.assertEqual(len(out['milestones']), 3)

    def test_static_energy_balance_fat_loss_examples(self):
        # 80 -> 70 kg at 400 kcal/day deficit => 193 days (64, 129, 193)
        out = estimate_timeline(
            goal='FAT_LOSS',
            current_weight_kg=80.0,
            target_weight_kg=70.0,
            tdee_kcal=2400,
            daily_calorie_target=2000,
        )
        self.assertEqual(out['estimation_method'], 'static_energy_balance')
        self.assertEqual(out['planning_duration_days'], 193)
        self.assertEqual(out['days_low'], 164)
        self.assertEqual(out['days_high'], 241)
        self.assertLessEqual(out['days_low'], out['planning_duration_days'])
        self.assertLessEqual(out['planning_duration_days'], out['days_high'])
        self.assertEqual([c['offset_days'] for c in out['milestones']], [64, 129, 193])

    def test_zero_or_negative_deficit_requires_review(self):
        out = estimate_timeline(
            goal='FAT_LOSS',
            current_weight_kg=60.0,
            target_weight_kg=55.0,
            tdee_kcal=1200,
            daily_calorie_target=1200,
        )
        self.assertEqual(out['status'], 'REVIEW_REQUIRED')

    def test_deterministic_half_up_rounding_192_5(self):
        self.assertEqual(_round_half_up(192.5), 193)
        self.assertEqual(_round_half_up(192.4), 192)

    def test_dynamic_weight_model_hook_returns_none_until_implemented(self):
        self.assertIsNone(_run_dynamic_weight_model(goal='FAT_LOSS', current_weight_kg=80.0, target_weight_kg=70.0))

    def test_transformation_prompt_includes_dynamic_offset_days(self):
        from apps.tenant_core.services_transformation import build_edit_prompt
        prompt = build_edit_prompt(waist_reduction_pct=4.0, goal_code='FAT_LOSS', offset_days=64)
        self.assertIn('64 days', prompt)
        self.assertIsNone(out['planning_duration_days'])

    def test_weight_gain_uses_separate_strategy_not_7700_formula(self):
        out = estimate_timeline(
            goal='WEIGHT_GAIN',
            current_weight_kg=60.0,
            target_weight_kg=66.0,
            tdee_kcal=2200,
            daily_calorie_target=2450,
        )
        self.assertEqual(out['estimation_method'], 'weight_gain_progression')

    def test_very_short_durations_have_no_duplicate_checkpoints(self):
        for d in (1, 2, 5):
            cps = build_dynamic_checkpoints(d)
            offsets = [c['offset_days'] for c in cps]
            self.assertEqual(len(offsets), len(set(offsets)))
            self.assertEqual(offsets, sorted(offsets))

    def test_reassessment_regression_and_plateau_are_not_treated_as_progress(self):
        # Gained 1 kg when goal is FAT_LOSS -> regression, must NOT use abs() as positive progress
        reg = estimate_timeline(
            goal='FAT_LOSS',
            current_weight_kg=81.0,
            target_weight_kg=70.0,
            tdee_kcal=2400,
            daily_calorie_target=2000,
            observed={'weeks_elapsed': 4, 'weight_change_kg': -1.0, 'remaining_kg': 11.0},
        )
        self.assertNotEqual(reg['estimation_method'], 'observed_progress')
        self.assertTrue(any('opposite' in l.lower() for l in reg['limitations']))

        # Plateau (0 kg change)
        plat = estimate_timeline(
            goal='FAT_LOSS',
            current_weight_kg=80.0,
            target_weight_kg=70.0,
            tdee_kcal=2400,
            daily_calorie_target=2000,
            observed={'weeks_elapsed': 4, 'weight_change_kg': 0.0, 'remaining_kg': 10.0},
        )
        self.assertNotEqual(plat['estimation_method'], 'observed_progress')
        self.assertTrue(any('plateau' in l.lower() for l in plat['limitations']))

    def test_safety_restrictions_trigger_review_required(self):
        out = estimate_timeline(
            goal='FAT_LOSS',
            current_weight_kg=80.0,
            target_weight_kg=70.0,
            tdee_kcal=2400,
            daily_calorie_target=2000,
            health_screening={'pregnancy_or_postpartum': True},
        )
        self.assertEqual(out['status'], 'REVIEW_REQUIRED')

    def test_deterministic_half_up_rounding_192_5(self):
        self.assertEqual(_round_half_up(192.5), 193)
        self.assertEqual(_round_half_up(192.4), 192)

    def test_dynamic_weight_model_hook_returns_none_until_implemented(self):
        self.assertIsNone(_run_dynamic_weight_model(goal='FAT_LOSS', current_weight_kg=80.0, target_weight_kg=70.0))

    def test_transformation_prompt_includes_dynamic_offset_days(self):
        from apps.tenant_core.services_transformation import build_edit_prompt
        prompt = build_edit_prompt(waist_reduction_pct=4.0, goal_code='FAT_LOSS', offset_days=64)
        self.assertIn('64 days', prompt)


if __name__ == '__main__':
    unittest.main()
