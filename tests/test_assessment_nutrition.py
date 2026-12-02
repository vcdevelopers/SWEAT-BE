"""Pure unit tests for Phase 2 15-day nutrition onboarding logic (no database required)."""

import os
import unittest
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()

from apps.tenant_core.models_wellness import FoodCategory, FoodItem, FoodProvenance  # noqa: E402
from apps.tenant_core.services_assessment_nutrition import (  # noqa: E402
    NUTRITION_DISCLAIMER,
    VALID_ONBOARDING_TRANSITIONS,
    _scale_item_for_slot,
    filter_foods_for_assessment,
    generate_fifteen_day_plan,
)


def _fake_food(name: str, category: str, kcal: str = '200.00', protein: str = '15.00') -> FoodItem:
    return FoodItem(
        id=uuid.uuid4(),
        name=name,
        category=category,
        serving_unit='g',
        serving_weight_grams=Decimal('100.00'),
        calories=Decimal(kcal),
        protein_g=Decimal(protein),
        carbs_g=Decimal('20.00'),
        fat_g=Decimal('5.00'),
        fiber_g=Decimal('3.00'),
        provenance=FoodProvenance.USDA_DIRECT,
        is_nutritionist_verified=True,
    )


class NutritionFilteringAndPlanTests(unittest.TestCase):
    def setUp(self):
        self.oats = _fake_food('Rolled Oats', FoodCategory.GRAINS, '190.00', '6.50')
        self.dal = _fake_food('Moong Dal Chilla', FoodCategory.PULSES_LEGUMES, '210.00', '12.00')
        self.paneer = _fake_food('Grilled Paneer', FoodCategory.DAIRY, '265.00', '18.00')
        self.eggs = _fake_food('Boiled Eggs', FoodCategory.DAIRY, '155.00', '13.00')
        self.chicken = _fake_food('Grilled Chicken Breast', FoodCategory.MEAT_POULTRY, '165.00', '31.00')
        self.peanut_bar = _fake_food('Peanut Protein Bar', FoodCategory.NUTS_SEEDS, '220.00', '10.00')
        self.catalog = [self.oats, self.dal, self.paneer, self.eggs, self.chicken, self.peanut_bar]

    def test_vegan_excludes_meat_eggs_and_dairy(self):
        res = filter_foods_for_assessment(self.catalog, dietary_preference='VEGAN')
        names = {f.name for f in res}
        self.assertEqual(names, {'Rolled Oats', 'Moong Dal Chilla', 'Peanut Protein Bar'})

    def test_vegetarian_excludes_meat_and_eggs_keeps_dairy(self):
        res = filter_foods_for_assessment(self.catalog, dietary_preference='VEGETARIAN')
        names = {f.name for f in res}
        self.assertEqual(names, {'Rolled Oats', 'Moong Dal Chilla', 'Grilled Paneer', 'Peanut Protein Bar'})

    def test_eggetarian_keeps_eggs_and_dairy_excludes_meat(self):
        res = filter_foods_for_assessment(self.catalog, dietary_preference='EGGETARIAN')
        names = {f.name for f in res}
        self.assertNotIn('Grilled Chicken Breast', names)
        self.assertIn('Boiled Eggs', names)
        self.assertIn('Grilled Paneer', names)

    def test_allergy_and_avoidance_tokens_filtered(self):
        res = filter_foods_for_assessment(
            self.catalog,
            dietary_preference='NON_VEGETARIAN',
            food_allergies=['peanut'],
            foods_to_avoid='paneer',
        )
        names = {f.name for f in res}
        self.assertNotIn('Peanut Protein Bar', names)
        self.assertNotIn('Grilled Paneer', names)

    def test_scale_item_for_slot_uses_food_item_nutrients(self):
        scaled = _scale_item_for_slot(self.oats, 380.0)
        self.assertEqual(scaled['calories'], 380)
        self.assertEqual(scaled['portion_g'], 200.0)
        self.assertEqual(scaled['protein_g'], 13.0)

    def test_unknown_allergies_forces_review_required(self):
        fake_assessment = SimpleNamespace(
            organization=None,
            daily_calorie_target=2000,
            nutrition_macros={'protein_g': 140, 'carbs_g': 200, 'fat_g': 65, 'fiber_g': 30, 'hydration_liters': 2.8},
            measured_weight_kg=75,
            measured_height_cm=175,
            user_profile=None,
            member_age_years=30,
            member_sex='MALE',
            current_activity_level='MODERATELY_ACTIVE',
            target_goal='FAT_LOSS',
            dietary_preference='VEGETARIAN',
            allergies_status='UNKNOWN',
            food_allergies=[],
            foods_to_avoid='',
            screening_outcome='CLEARED',
            health_screening={},
            nutrition_plan_status='NOT_GENERATED',
            fifteen_day_nutrition_plan=None,
            save=lambda **kwargs: None,
        )
        with patch('apps.tenant_core.services_assessment_nutrition._ensure_food_catalog', return_value=self.catalog):
            plan = generate_fifteen_day_plan(fake_assessment, db_alias='default', use_ai=False)

        self.assertEqual(fake_assessment.nutrition_plan_status, 'REVIEW_REQUIRED')
        self.assertEqual(len(plan['days']), 15)
        self.assertEqual(plan['disclaimer'], NUTRITION_DISCLAIMER)
        self.assertTrue(any('unknown' in r.lower() for r in plan['review_reasons']))

    def test_confirmed_no_allergies_produces_draft_15_days(self):
        fake_assessment = SimpleNamespace(
            organization=None,
            daily_calorie_target=1900,
            nutrition_macros={'protein_g': 130, 'carbs_g': 190, 'fat_g': 60, 'fiber_g': 28, 'hydration_liters': 2.6},
            measured_weight_kg=70,
            measured_height_cm=170,
            user_profile=None,
            member_age_years=28,
            member_sex='FEMALE',
            current_activity_level='MODERATELY_ACTIVE',
            target_goal='GENERAL_FITNESS',
            dietary_preference='VEGAN',
            allergies_status='NONE_REPORTED',
            food_allergies=[],
            foods_to_avoid='',
            screening_outcome='CLEARED',
            health_screening={},
            nutrition_plan_status='NOT_GENERATED',
            fifteen_day_nutrition_plan=None,
            save=lambda **kwargs: None,
        )
        with patch('apps.tenant_core.services_assessment_nutrition._ensure_food_catalog', return_value=self.catalog):
            plan = generate_fifteen_day_plan(fake_assessment, db_alias='default', use_ai=False)

        self.assertEqual(fake_assessment.nutrition_plan_status, 'DRAFT')
        self.assertEqual(len(plan['days']), 15)
        self.assertEqual(plan['review_reasons'], [])

    def test_onboarding_transition_matrix_blocks_invalid_paths(self):
        self.assertNotIn('ACTIVE', VALID_ONBOARDING_TRANSITIONS['COMPLETED'])
        self.assertNotIn('ACTIVE', VALID_ONBOARDING_TRANSITIONS['DECLINED'])
        self.assertIn('ACTIVE', VALID_ONBOARDING_TRANSITIONS['OFFERED'])
        self.assertIn('COMPLETED', VALID_ONBOARDING_TRANSITIONS['ACTIVE'])


if __name__ == '__main__':
    unittest.main()
