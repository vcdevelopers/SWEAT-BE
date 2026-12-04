"""
apps/tenant_core/services_assessment_nutrition.py — Phase 2 Nutrition Onboarding Service.

Responsibilities:
1. Local FoodItem catalog lookup + optional USDA FoodData Central caching.
2. Dietary preference & allergy filtering (UNKNOWN allergies -> REVIEW_REQUIRED).
3. Deterministic 15-day starter meal plan generation (with optional NVIDIA NIM meal selection
   strictly constrained to verified FoodItem IDs; all nutrient totals computed by Django).
4. Qualified staff review & approval snapshot (syncs NutritionTarget for members).
5. 15-day onboarding lifecycle transitions, check-ins, and idempotent Day-15 SalesFollowupTask.
"""

import json
import logging
import os
import re
import urllib.parse
import urllib.request
from datetime import timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models_assessment import MemberAssessment
from .models_crm import Lead, SalesFollowupTask
from .models_memberships import Membership
from .models_wellness import FoodCategory, FoodItem, FoodProvenance, NutritionTarget
from .services_assessment_metrics import calculate_metabolic_nutrition_plan

logger = logging.getLogger(__name__)

NUTRITION_DISCLAIMER = (
    'General nutrition education and starter guidance only — not a medical diet prescription. '
    'Individualized clinical nutrition needs must be reviewed by qualified staff. '
    'No rapid weight-loss outcomes are implied.'
)

MEAL_SLOTS: List[Tuple[str, str, float]] = [
    ('BREAKFAST', 'Breakfast', 0.25),
    ('LUNCH', 'Lunch', 0.35),
    ('EVENING_SNACK', 'Evening Snack', 0.15),
    ('DINNER', 'Dinner', 0.25),
]

VALID_ONBOARDING_TRANSITIONS: Dict[str, set] = {
    'NOT_OFFERED': {'OFFERED', 'DECLINED'},
    'OFFERED': {'ACCEPTED', 'ACTIVE', 'DECLINED', 'CANCELLED'},
    'ACCEPTED': {'ACTIVE', 'CANCELLED'},
    'ACTIVE': {'COMPLETED', 'CANCELLED'},
    'COMPLETED': set(),
    'DECLINED': {'OFFERED'},
    'CANCELLED': set(),
}

_MEAT_KEYWORDS = ('chicken', 'fish', 'mutton', 'prawn', 'shrimp', 'beef', 'pork', 'lamb', 'tuna', 'salmon', 'meat')
_EGG_KEYWORDS = ('egg', 'omelette', 'bhurji')
_DAIRY_KEYWORDS = ('milk', 'paneer', 'curd', 'yogurt', 'dahi', 'cheese', 'ghee', 'butter', 'whey', 'lassi')

# Minimal fallback seed used only if a tenant's food_items table is completely empty.
_FALLBACK_FOOD_SEEDS = [
    {
        'name': 'Rolled Oats Porridge',
        'category': FoodCategory.GRAINS,
        'serving_unit': 'g',
        'serving_weight_grams': Decimal('50.00'),
        'calories': Decimal('190.00'),
        'protein_g': Decimal('6.50'),
        'carbs_g': Decimal('33.00'),
        'fat_g': Decimal('3.50'),
        'fiber_g': Decimal('5.00'),
        'provenance': FoodProvenance.USDA_DIRECT,
        'source_reference_id': '173904',
        'is_nutritionist_verified': True,
    },
    {
        'name': 'Moong Dal Chilla',
        'category': FoodCategory.PULSES_LEGUMES,
        'serving_unit': 'g',
        'serving_weight_grams': Decimal('120.00'),
        'calories': Decimal('210.00'),
        'protein_g': Decimal('12.00'),
        'carbs_g': Decimal('28.00'),
        'fat_g': Decimal('5.00'),
        'fiber_g': Decimal('4.50'),
        'provenance': FoodProvenance.RECIPE_ESTIMATE,
        'is_nutritionist_verified': True,
    },
    {
        'name': 'Boiled Eggs (2 large)',
        'category': FoodCategory.DAIRY,
        'serving_unit': 'g',
        'serving_weight_grams': Decimal('100.00'),
        'calories': Decimal('155.00'),
        'protein_g': Decimal('13.00'),
        'carbs_g': Decimal('1.10'),
        'fat_g': Decimal('11.00'),
        'fiber_g': Decimal('0.00'),
        'provenance': FoodProvenance.USDA_DIRECT,
        'source_reference_id': '171287',
        'is_nutritionist_verified': True,
    },
    {
        'name': 'Toor Dal & Steamed Rice Bowl',
        'category': FoodCategory.PULSES_LEGUMES,
        'serving_unit': 'g',
        'serving_weight_grams': Decimal('300.00'),
        'calories': Decimal('360.00'),
        'protein_g': Decimal('13.00'),
        'carbs_g': Decimal('64.00'),
        'fat_g': Decimal('5.00'),
        'fiber_g': Decimal('6.00'),
        'provenance': FoodProvenance.RECIPE_ESTIMATE,
        'is_nutritionist_verified': True,
    },
    {
        'name': 'Grilled Chicken Breast & Stir-Fry Veg',
        'category': FoodCategory.MEAT_POULTRY,
        'serving_unit': 'g',
        'serving_weight_grams': Decimal('200.00'),
        'calories': Decimal('310.00'),
        'protein_g': Decimal('42.00'),
        'carbs_g': Decimal('10.00'),
        'fat_g': Decimal('9.00'),
        'fiber_g': Decimal('3.50'),
        'provenance': FoodProvenance.USDA_DIRECT,
        'source_reference_id': '171077',
        'is_nutritionist_verified': True,
    },
    {
        'name': 'Paneer Bhurji & Whole Wheat Phulka (2)',
        'category': FoodCategory.DAIRY,
        'serving_unit': 'g',
        'serving_weight_grams': Decimal('220.00'),
        'calories': Decimal('420.00'),
        'protein_g': Decimal('22.00'),
        'carbs_g': Decimal('38.00'),
        'fat_g': Decimal('19.00'),
        'fiber_g': Decimal('5.50'),
        'provenance': FoodProvenance.RECIPE_ESTIMATE,
        'is_nutritionist_verified': True,
    },
    {
        'name': 'Roasted Almonds & Apple',
        'category': FoodCategory.NUTS_SEEDS,
        'serving_unit': 'g',
        'serving_weight_grams': Decimal('180.00'),
        'calories': Decimal('230.00'),
        'protein_g': Decimal('6.50'),
        'carbs_g': Decimal('28.00'),
        'fat_g': Decimal('14.00'),
        'fiber_g': Decimal('6.00'),
        'provenance': FoodProvenance.USDA_DIRECT,
        'source_reference_id': '170567',
        'is_nutritionist_verified': True,
    },
    {
        'name': 'Roasted Chana & Sprouts Salad',
        'category': FoodCategory.PULSES_LEGUMES,
        'serving_unit': 'g',
        'serving_weight_grams': Decimal('120.00'),
        'calories': Decimal('195.00'),
        'protein_g': Decimal('11.50'),
        'carbs_g': Decimal('30.00'),
        'fat_g': Decimal('3.00'),
        'fiber_g': Decimal('7.00'),
        'provenance': FoodProvenance.RECIPE_ESTIMATE,
        'is_nutritionist_verified': True,
    },
    {
        'name': 'Rajma & Brown Rice Bowl',
        'category': FoodCategory.PULSES_LEGUMES,
        'serving_unit': 'g',
        'serving_weight_grams': Decimal('280.00'),
        'calories': Decimal('380.00'),
        'protein_g': Decimal('14.00'),
        'carbs_g': Decimal('66.00'),
        'fat_g': Decimal('5.50'),
        'fiber_g': Decimal('9.00'),
        'provenance': FoodProvenance.RECIPE_ESTIMATE,
        'is_nutritionist_verified': True,
    },
    {
        'name': 'Tofu & Mixed Vegetable Stir-Fry',
        'category': FoodCategory.VEGETABLES,
        'serving_unit': 'g',
        'serving_weight_grams': Decimal('220.00'),
        'calories': Decimal('260.00'),
        'protein_g': Decimal('20.00'),
        'carbs_g': Decimal('16.00'),
        'fat_g': Decimal('12.00'),
        'fiber_g': Decimal('5.00'),
        'provenance': FoodProvenance.RECIPE_ESTIMATE,
        'is_nutritionist_verified': True,
    },
]


def _ensure_food_catalog(alias: str, org) -> List[FoodItem]:
    items = list(
        FoodItem.objects.using(alias)
        .filter(is_active=True)
        .filter(Q(is_system=True) | Q(organization=org))
        .order_by('name')
    )
    if items:
        return items
    for seed in _FALLBACK_FOOD_SEEDS:
        FoodItem.objects.using(alias).create(is_system=True, organization=None, **seed)
    return list(
        FoodItem.objects.using(alias)
        .filter(is_active=True)
        .filter(Q(is_system=True) | Q(organization=org))
        .order_by('name')
    )


def search_food_catalog(query: str, *, db_alias: str = 'default', org=None, limit: int = 15) -> List[Dict[str, Any]]:
    """
    Searches local verified FoodItem rows, and optionally queries USDA FoodData Central
    when USDA_FDC_API_KEY is configured and local results are fewer than 5.
    """
    q = (query or '').strip()
    qs = FoodItem.objects.using(db_alias).filter(is_active=True)
    if org:
        qs = qs.filter(Q(is_system=True) | Q(organization=org))
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(preparation_notes__icontains=q))
    local_rows = list(qs[:limit])

    usda_key = (os.getenv('USDA_FDC_API_KEY') or '').strip()
    if q and usda_key and len(local_rows) < 5:
        try:
            url = (
                'https://api.nal.usda.gov/fdc/v1/foods/search?'
                + urllib.parse.urlencode({'api_key': usda_key, 'query': q, 'pageSize': 5})
            )
            req = urllib.request.Request(url, method='GET')
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            for food in (data.get('foods') or [])[:5]:
                fdc_id = str(food.get('fdcId') or '').strip()
                desc = (food.get('description') or '').strip()[:200]
                if not fdc_id or not desc:
                    continue
                existing = FoodItem.objects.using(db_alias).filter(source_reference_id=fdc_id).first()
                if existing:
                    if existing not in local_rows:
                        local_rows.append(existing)
                    continue
                nutrients = {
                    (n.get('nutrientName') or '').lower(): float(n.get('value') or 0)
                    for n in (food.get('foodNutrients') or [])
                }
                kcal = nutrients.get('energy', 0.0)
                prot = nutrients.get('protein', 0.0)
                carb = nutrients.get('carbohydrate, by difference', 0.0)
                fat = nutrients.get('total lipid (fat)', 0.0)
                fib = nutrients.get('fiber, total dietary', 0.0)
                if kcal <= 0:
                    continue
                created = FoodItem.objects.using(db_alias).create(
                    is_system=True,
                    organization=None,
                    name=desc.title(),
                    category=FoodCategory.OTHER,
                    serving_unit='g',
                    serving_weight_grams=Decimal('100.00'),
                    calories=Decimal(str(round(kcal, 2))),
                    protein_g=Decimal(str(round(prot, 2))),
                    carbs_g=Decimal(str(round(carb, 2))),
                    fat_g=Decimal(str(round(fat, 2))),
                    fiber_g=Decimal(str(round(fib, 2))),
                    provenance=FoodProvenance.USDA_DIRECT,
                    source_reference_id=fdc_id,
                    preparation_notes=f'Cached from USDA FoodData Central (fdcId={fdc_id}).',
                    is_nutritionist_verified=False,
                )
                local_rows.append(created)
        except Exception:
            logger.warning('USDA FoodData Central search failed for query=%s', q, exc_info=True)

    return [
        {
            'id': str(item.id),
            'name': item.name,
            'category': item.category,
            'serving_weight_grams': float(item.serving_weight_grams),
            'serving_unit': item.serving_unit,
            'calories': float(item.calories),
            'protein_g': float(item.protein_g),
            'carbs_g': float(item.carbs_g),
            'fat_g': float(item.fat_g),
            'fiber_g': float(item.fiber_g),
            'provenance': item.provenance,
            'is_nutritionist_verified': item.is_nutritionist_verified,
        }
        for item in local_rows[:limit]
    ]


def _item_text(item: FoodItem) -> str:
    aliases = ' '.join(str(a) for a in (item.regional_aliases or []))
    return f'{item.name} {aliases} {item.preparation_notes}'.lower()


def filter_foods_for_assessment(
    items: List[FoodItem],
    *,
    dietary_preference: str = '',
    food_allergies: Optional[List[str]] = None,
    foods_to_avoid: str = '',
) -> List[FoodItem]:
    """Filters FoodItem catalog strictly by dietary preference and allergen/avoidance tokens."""
    pref = (dietary_preference or '').strip().upper()
    avoid_tokens = [
        tok.strip().lower()
        for tok in list(food_allergies or []) + re.split(r'[,;\n]+', foods_to_avoid or '')
        if tok and tok.strip()
    ]

    filtered: List[FoodItem] = []
    for item in items:
        txt = _item_text(item)
        if pref == 'VEGAN':
            if item.category in (FoodCategory.MEAT_POULTRY, FoodCategory.DAIRY):
                continue
            if any(k in txt for k in _MEAT_KEYWORDS + _EGG_KEYWORDS + _DAIRY_KEYWORDS + ('honey',)):
                continue
        elif pref == 'VEGETARIAN':
            if item.category == FoodCategory.MEAT_POULTRY:
                continue
            if any(k in txt for k in _MEAT_KEYWORDS + _EGG_KEYWORDS):
                continue
        elif pref == 'EGGETARIAN':
            if item.category == FoodCategory.MEAT_POULTRY:
                continue
            if any(k in txt for k in _MEAT_KEYWORDS):
                continue

        if any(tok in txt for tok in avoid_tokens):
            continue
        filtered.append(item)
    return filtered


def _suggest_slots_with_nvidia(
    catalog: List[FoodItem],
    *,
    daily_kcal: int,
    dietary_preference: str,
) -> Optional[Dict[int, Dict[str, str]]]:
    """
    Optional NVIDIA NIM helper: asks an instruction LLM to pick FoodItem IDs from the
    verified catalog for days 1-15. Returns None if unconfigured or invalid; callers
    always fall back to deterministic selection and compute all nutrients from FoodItem rows.
    """
    api_key = (os.getenv('NVIDIA_API_KEY') or '').strip()
    model = (os.getenv('NVIDIA_NUTRITION_MODEL') or '').strip()
    if not api_key or not model or not catalog:
        return None

    catalog_summary = [
        {'id': str(it.id), 'name': it.name, 'kcal': float(it.calories)}
        for it in catalog[:30]
    ]
    prompt = (
        f'Select food item IDs from this verified list ONLY for a 15-day {dietary_preference or "balanced"} '
        f'starter plan (~{daily_kcal} kcal/day). Return strict JSON: '
        '{"days":[{"day":1,"BREAKFAST":"<id>","LUNCH":"<id>","EVENING_SNACK":"<id>","DINNER":"<id>"}]}.\n'
        f'Catalog: {json.dumps(catalog_summary)}'
    )
    body = json.dumps({
        'model': model,
        'messages': [{'role': 'user', 'content': prompt}],
        'temperature': 0.2,
        'max_tokens': 1200,
    }).encode('utf-8')
    try:
        req = urllib.request.Request(
            'https://integrate.api.nvidia.com/v1/chat/completions',
            data=body,
            headers={
                'Content-Type': 'application/json',
                'Authorization': f'Bearer {api_key}',
            },
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
        content = payload['choices'][0]['message']['content']
        match = re.search(r'\{.*\}', content, re.DOTALL)
        if not match:
            return None
        parsed = json.loads(match.group(0))
        valid_ids = {str(it.id) for it in catalog}
        out: Dict[int, Dict[str, str]] = {}
        for row in parsed.get('days') or []:
            day_num = int(row.get('day') or 0)
            if 1 <= day_num <= 15:
                out[day_num] = {
                    slot: str(row[slot])
                    for slot, _, _ in MEAL_SLOTS
                    if str(row.get(slot) or '') in valid_ids
                }
        return out or None
    except Exception:
        logger.info('NVIDIA nutrition suggestion unavailable; using deterministic catalog rotation.')
        return None


def _scale_item_for_slot(item: FoodItem, target_kcal: float) -> Dict[str, Any]:
    base_kcal = float(item.calories) or 100.0
    mult = max(0.5, min(2.5, target_kcal / base_kcal))
    portion_g = round(float(item.serving_weight_grams) * mult, 0)
    return {
        'food_item_id': str(item.id),
        'name': item.name,
        'portion_g': portion_g,
        'serving_label': f'{int(portion_g)} {item.serving_unit}',
        'calories': round(float(item.calories) * mult),
        'protein_g': round(float(item.protein_g) * mult, 1),
        'carbs_g': round(float(item.carbs_g) * mult, 1),
        'fat_g': round(float(item.fat_g) * mult, 1),
        'fiber_g': round(float(item.fiber_g) * mult, 1),
        'provenance': item.provenance,
    }


def generate_fifteen_day_plan(
    assessment: MemberAssessment,
    *,
    db_alias: str = 'default',
    use_ai: bool = False,
) -> Dict[str, Any]:
    """
    Generates a 15-day starter nutrition plan from verified FoodItem rows and saves it on
    the assessment. Enforces REVIEW_REQUIRED when allergies are UNKNOWN or safety flags exist.
    """
    daily_kcal = assessment.daily_calorie_target
    macros = dict(assessment.nutrition_macros or {})
    if not daily_kcal and assessment.measured_weight_kg and assessment.measured_height_cm:
        plan = calculate_metabolic_nutrition_plan(
            weight_kg=float(assessment.measured_weight_kg),
            height_cm=float(assessment.measured_height_cm),
            user_profile=assessment.user_profile,
            age=assessment.member_age_years,
            sex=assessment.member_sex or None,
            activity_level=assessment.current_activity_level,
            goal=assessment.target_goal,
        )
        daily_kcal = plan['daily_calorie_target']
        macros = plan['macros']
        assessment.daily_calorie_target = daily_kcal
        assessment.nutrition_macros = macros

    if not daily_kcal:
        assessment.nutrition_plan_status = 'UNAVAILABLE'
        assessment.fifteen_day_nutrition_plan = {
            'status': 'UNAVAILABLE',
            'reason': 'Height and weight are required to compute daily calorie and macro targets.',
            'disclaimer': NUTRITION_DISCLAIMER,
        }
        assessment.save(using=db_alias, update_fields=['nutrition_plan_status', 'fifteen_day_nutrition_plan', 'updated_at'])
        return assessment.fifteen_day_nutrition_plan

    all_items = _ensure_food_catalog(db_alias, assessment.organization)
    eligible = filter_foods_for_assessment(
        all_items,
        dietary_preference=assessment.dietary_preference,
        food_allergies=assessment.food_allergies,
        foods_to_avoid=assessment.foods_to_avoid,
    )
    if not eligible:
        assessment.nutrition_plan_status = 'REVIEW_REQUIRED'
        assessment.fifteen_day_nutrition_plan = {
            'status': 'REVIEW_REQUIRED',
            'reason': 'No catalog items match the selected dietary preference and allergy exclusions; nutritionist customization required.',
            'disclaimer': NUTRITION_DISCLAIMER,
        }
        assessment.save(using=db_alias, update_fields=['nutrition_plan_status', 'fifteen_day_nutrition_plan', 'updated_at'])
        return assessment.fifteen_day_nutrition_plan

    by_id = {str(it.id): it for it in eligible}
    ai_picks = (
        _suggest_slots_with_nvidia(eligible, daily_kcal=daily_kcal, dietary_preference=assessment.dietary_preference)
        if use_ai else None
    )

    # Bucket items roughly by meal suitability
    breakfast_pool = [i for i in eligible if i.category in (FoodCategory.GRAINS, FoodCategory.DAIRY, FoodCategory.PULSES_LEGUMES)] or eligible
    main_pool = [i for i in eligible if i.category in (FoodCategory.PULSES_LEGUMES, FoodCategory.MEAT_POULTRY, FoodCategory.DAIRY, FoodCategory.VEGETABLES, FoodCategory.GRAINS)] or eligible
    snack_pool = [i for i in eligible if i.category in (FoodCategory.NUTS_SEEDS, FoodCategory.FRUITS, FoodCategory.PULSES_LEGUMES)] or eligible

    slot_pools = {
        'BREAKFAST': breakfast_pool,
        'LUNCH': main_pool,
        'EVENING_SNACK': snack_pool,
        'DINNER': list(reversed(main_pool)),
    }

    days_payload: List[Dict[str, Any]] = []
    for day_num in range(1, 16):
        day_meals: List[Dict[str, Any]] = []
        day_kcal = 0
        day_p = day_c = day_f = 0.0
        for idx, (slot, slot_label, ratio) in enumerate(MEAL_SLOTS):
            pool = slot_pools[slot]
            chosen: Optional[FoodItem] = None
            if ai_picks and day_num in ai_picks and slot in ai_picks[day_num]:
                chosen = by_id.get(ai_picks[day_num][slot])
            if chosen is None:
                chosen = pool[(day_num + idx - 1) % len(pool)]

            scaled = _scale_item_for_slot(chosen, daily_kcal * ratio)
            day_kcal += scaled['calories']
            day_p += scaled['protein_g']
            day_c += scaled['carbs_g']
            day_f += scaled['fat_g']
            day_meals.append({
                'slot': slot,
                'slot_label': slot_label,
                'items': [scaled],
                'slot_totals': {
                    'calories': scaled['calories'],
                    'protein_g': scaled['protein_g'],
                    'carbs_g': scaled['carbs_g'],
                    'fat_g': scaled['fat_g'],
                },
            })

        days_payload.append({
            'day': day_num,
            'meals': day_meals,
            'day_totals': {
                'calories': day_kcal,
                'protein_g': round(day_p, 1),
                'carbs_g': round(day_c, 1),
                'fat_g': round(day_f, 1),
            },
        })

    review_reasons: List[str] = []
    if assessment.allergies_status == 'UNKNOWN':
        review_reasons.append('Food allergy status is unknown — confirm allergies before sharing.')
    if assessment.screening_outcome in ('DEFER_MEDICAL_CLEARANCE', 'STOPPED_SAFETY_CONCERNS'):
        review_reasons.append('Assessment has safety/medical clearance flags requiring qualified review.')
    if (assessment.health_screening or {}).get('pregnancy_or_postpartum'):
        review_reasons.append('Pregnancy/postpartum status requires qualified nutrition review.')

    next_status = 'REVIEW_REQUIRED' if review_reasons else 'DRAFT'
    plan_payload: Dict[str, Any] = {
        'plan_version': 'v1',
        'generated_at': timezone.now().isoformat(),
        'generation_source': 'nvidia_ai_assisted' if ai_picks else 'catalog_deterministic',
        'dietary_preference': assessment.dietary_preference or 'UNSPECIFIED',
        'allergies_status': assessment.allergies_status,
        'daily_target': {
            'calories': daily_kcal,
            'protein_g': macros.get('protein_g'),
            'carbs_g': macros.get('carbs_g'),
            'fat_g': macros.get('fat_g'),
            'fiber_g': macros.get('fiber_g'),
            'hydration_liters': macros.get('hydration_liters'),
        },
        'review_reasons': review_reasons,
        'days': days_payload,
        'disclaimer': NUTRITION_DISCLAIMER,
    }

    assessment.nutrition_plan_status = next_status
    assessment.fifteen_day_nutrition_plan = plan_payload
    assessment.save(
        using=db_alias,
        update_fields=[
            'daily_calorie_target',
            'nutrition_macros',
            'nutrition_plan_status',
            'fifteen_day_nutrition_plan',
            'updated_at',
        ],
    )
    return plan_payload


def review_nutrition_plan(
    assessment: MemberAssessment,
    *,
    reviewer_user,
    decision: str,
    review_notes: str = '',
    db_alias: str = 'default',
) -> MemberAssessment:
    """Qualified staff review gate: approves or requests changes on the 15-day plan."""
    if not assessment.fifteen_day_nutrition_plan or not (assessment.fifteen_day_nutrition_plan.get('days')):
        raise ValueError('Generate a 15-day nutrition plan draft before reviewing.')
    if decision not in ('APPROVED', 'NEEDS_CHANGES'):
        raise ValueError('Decision must be APPROVED or NEEDS_CHANGES.')

    with transaction.atomic(using=db_alias):
        assessment.nutrition_plan_status = decision
        assessment.nutrition_plan_reviewed_by = reviewer_user
        assessment.nutrition_plan_reviewed_at = timezone.now()
        assessment.nutrition_plan_review_notes = review_notes.strip()

        if decision == 'APPROVED':
            target = assessment.fifteen_day_nutrition_plan.get('daily_target') or {}
            assessment.diet_prescription = (
                f"Approved 15-day {assessment.dietary_preference or 'starter'} nutrition plan: "
                f"{target.get('calories', assessment.daily_calorie_target)} kcal/day "
                f"(P: {target.get('protein_g')}g, C: {target.get('carbs_g')}g, F: {target.get('fat_g')}g)."
            )
            if assessment.user_profile and assessment.user_profile.user_id and assessment.daily_calorie_target:
                macros = assessment.nutrition_macros or {}
                NutritionTarget.objects.using(db_alias).update_or_create(
                    organization=assessment.organization,
                    user=assessment.user_profile.user,
                    profile=assessment.user_profile,
                    is_active=True,
                    defaults={
                        'daily_calories': Decimal(str(assessment.daily_calorie_target)),
                        'protein_grams': Decimal(str(macros.get('protein_g') or 120)),
                        'carbs_grams': Decimal(str(macros.get('carbs_g') or 200)),
                        'fat_grams': Decimal(str(macros.get('fat_g') or 60)),
                        'water_ml': int(round(float(macros.get('hydration_liters') or 2.5) * 1000)),
                    },
                )

        assessment.save(
            using=db_alias,
            update_fields=[
                'nutrition_plan_status',
                'nutrition_plan_reviewed_by',
                'nutrition_plan_reviewed_at',
                'nutrition_plan_review_notes',
                'diet_prescription',
                'updated_at',
            ],
        )
    return assessment


def _ensure_day15_followup_task(assessment: MemberAssessment, *, actor_user, db_alias: str) -> Optional[SalesFollowupTask]:
    """Idempotently creates/reuses one Day-15 CRM SalesFollowupTask when opted in and linked to a Lead."""
    if not assessment.nutrition_followup_opt_in:
        return None
    if not assessment.lead_id and assessment.user_profile_id:
        converted_lead = Lead.objects.using(db_alias).filter(converted_user_profile_id=assessment.user_profile_id).first()
        if converted_lead:
            assessment.lead = converted_lead
            assessment.save(using=db_alias, update_fields=['lead', 'updated_at'])
    if not assessment.lead_id:
        return None

    ext_ref = f'assessment_nutrition_day15:{assessment.id}'
    existing = (
        SalesFollowupTask.objects.using(db_alias)
        .filter(lead_id=assessment.lead_id, external_reference=ext_ref)
        .first()
    )
    if existing:
        if assessment.nutrition_followup_task_id != existing.id:
            assessment.nutrition_followup_task_id = existing.id
            assessment.save(using=db_alias, update_fields=['nutrition_followup_task_id', 'updated_at'])
        return existing

    owner = (
        getattr(assessment.lead, 'assigned_sales_user', None)
        or assessment.conducted_by_trainer
        or actor_user
    )
    if not owner:
        return None

    due_at = (assessment.nutrition_onboarding_started_at or timezone.now()) + timedelta(days=15)
    task = SalesFollowupTask.objects.using(db_alias).create(
        lead=assessment.lead,
        assigned_to_user=owner,
        created_by_user=actor_user or owner,
        task_type='MEETING',
        priority='NORMAL',
        due_at=due_at,
        status='PENDING',
        outcome='Day-15 nutrition onboarding check-in & paid nutrition consultation offer.',
        external_reference=ext_ref,
    )
    assessment.nutrition_followup_task_id = task.id
    assessment.save(using=db_alias, update_fields=['nutrition_followup_task_id', 'updated_at'])
    return task


def transition_onboarding(
    assessment: MemberAssessment,
    *,
    actor_user,
    target_status: Optional[str] = None,
    checkin_note: str = '',
    checkin_day: Optional[int] = None,
    followup_opt_in: Optional[bool] = None,
    consultation_booked: Optional[bool] = None,
    paid_membership_id: Optional[str] = None,
    db_alias: str = 'default',
) -> MemberAssessment:
    """Manages 15-day onboarding lifecycle transitions, check-ins, and verified conversion links."""
    with transaction.atomic(using=db_alias):
        update_fields = ['updated_at']

        if followup_opt_in is not None:
            assessment.nutrition_followup_opt_in = bool(followup_opt_in)
            update_fields.append('nutrition_followup_opt_in')

        if target_status:
            next_st = target_status.strip().upper()
            cur_st = assessment.nutrition_onboarding_status or 'NOT_OFFERED'
            if next_st != cur_st:
                allowed = VALID_ONBOARDING_TRANSITIONS.get(cur_st, set())
                if next_st not in allowed:
                    raise ValueError(f'Cannot transition nutrition onboarding from {cur_st} to {next_st}.')
                if next_st == 'ACTIVE' and assessment.nutrition_plan_status != 'APPROVED':
                    raise ValueError('Approve the 15-day nutrition plan before activating the 15-day period.')
                assessment.nutrition_onboarding_status = next_st
                update_fields.append('nutrition_onboarding_status')

                if next_st == 'ACTIVE' and not assessment.nutrition_onboarding_started_at:
                    now = timezone.now()
                    assessment.nutrition_onboarding_started_at = now
                    assessment.nutrition_onboarding_end_date = timezone.localdate(now) + timedelta(days=15)
                    update_fields.extend(['nutrition_onboarding_started_at', 'nutrition_onboarding_end_date'])

        if checkin_note.strip():
            checkins = list(assessment.nutrition_onboarding_checkins or [])
            checkins.append({
                'day': checkin_day or min(15, len(checkins) + 1),
                'note': checkin_note.strip(),
                'logged_at': timezone.now().isoformat(),
                'logged_by': getattr(actor_user, 'email', '') if actor_user else '',
            })
            assessment.nutrition_onboarding_checkins = checkins
            update_fields.append('nutrition_onboarding_checkins')

        if consultation_booked is not None:
            assessment.nutrition_consultation_booked = bool(consultation_booked)
            update_fields.append('nutrition_consultation_booked')

        if paid_membership_id:
            mb = Membership.objects.using(db_alias).filter(
                id=paid_membership_id,
                organization=assessment.organization,
            ).first()
            if not mb:
                raise ValueError('Referenced paid membership does not exist in this organization.')
            assessment.nutrition_paid_membership = mb
            update_fields.append('nutrition_paid_membership')

        assessment.save(using=db_alias, update_fields=list(dict.fromkeys(update_fields)))

        if assessment.nutrition_onboarding_status in ('ACTIVE', 'COMPLETED'):
            _ensure_day15_followup_task(assessment, actor_user=actor_user, db_alias=db_alias)

    return assessment
