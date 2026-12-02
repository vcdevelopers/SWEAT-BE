"""
apps/tenant_core/services_assessment_timeline.py — the transformation timeline, as a range.

Supports three estimation strategies:
  1. `static_energy_balance` (Level 1): calorie-linked 7,700 kcal/kg approximation using
     the member's TDEE and daily calorie target from services_assessment_metrics.
  2. `dynamic_weight_model` (Level 2): interface hook reserved for future validated
     NIH/Hall dynamic body-weight modeling.
  3. `observed_progress` (Level 3): reassessment recalibration from comparable historical
     measurements with explicit direction, plateau, and regression handling.

Plus `weight_percentage_fallback` / `capability_progression` when metabolic inputs or
measurable targets are absent.
"""

import math
from typing import Any, Dict, List, Optional

CALCULATION_VERSION = 'v3'


def _round_half_up(value: float) -> int:
    """Deterministic half-up rounding (e.g. 192.5 -> 193)."""
    return int(math.floor(float(value) + 0.5))

# Illustrative planning scenario bounds around the central static estimate.
# These are studio planning scenario multipliers, NOT a validated statistical confidence interval.
PLANNING_SCENARIO_BOUNDS: Dict[str, float] = {
    'low_multiplier': 0.85,   # -15% optimistic adherence scenario
    'high_multiplier': 1.25,  # +25% conservative adherence / adaptation scenario
}

ENERGY_EQUIVALENT_KCAL_PER_KG = 7700.0

# Conservative and optimistic rates of change, per week, for non-deficit strategies / fallbacks.
RATE_ASSUMPTIONS: Dict[str, Dict[str, Any]] = {
    'FAT_LOSS': {
        'metric': 'body weight',
        'slow_pct_per_week': 0.25,   # % of body weight
        'fast_pct_per_week': 0.75,
        'note': 'Fallback weight-percentage rate used when height/TDEE are not yet recorded.',
    },
    'WEIGHT_GAIN': {
        'metric': 'lean body weight',
        'slow_pct_per_week': 0.15,
        'fast_pct_per_week': 0.35,
        'note': 'Reviewed weight-gain strategy; does not use the 7,700 kcal/kg fat-loss approximation.',
    },
    'RECOMPOSITION': {
        'metric': 'body recomposition',
        'slow_pct_per_week': 0.20,
        'fast_pct_per_week': 0.55,
        'note': 'Assumes lean-mass preservation, protein adequacy, and consistent training.',
    },
    'WAIST': {
        'metric': 'waist circumference',
        'slow_cm_per_week': 0.15,
        'fast_cm_per_week': 0.40,
        'note': 'Waist change lags weight change and is the steadier signal.',
    },
    'BODY_FAT': {
        'metric': 'body fat percentage',
        'slow_pct_pts_per_week': 0.25,
        'fast_pct_pts_per_week': 0.55,
        'note': 'Estimated body-fat change requires consistent nutrition and training.',
    },
    'STRENGTH': {
        'metric': 'strength and conditioning',
        'slow_weeks_per_level': 10,
        'fast_weeks_per_level': 6,
        'note': 'Time to move one capability level with progressive overload.',
    },
    'REPS': {
        'metric': 'repetitions',
        'slow_per_week': 1.0,
        'fast_per_week': 2.5,
        'note': 'Assumes progressive overload across planned weekly sessions.',
    },
    'DURATION_SEC': {
        'metric': 'hold duration',
        'slow_per_week': 5.0,
        'fast_per_week': 12.0,
        'note': 'Assumes progressive isometric/endurance exposure each week.',
    },
    'DISTANCE_KM': {
        'metric': 'endurance distance',
        'slow_per_week': 0.30,
        'fast_per_week': 0.80,
        'note': 'Assumes gradual aerobic volume progression without overtraining.',
    },
}

MIN_VIABLE_FREQUENCY = 2
WEIGHT_LOSS_GOALS = {'FAT_LOSS'}
WEIGHT_GAIN_GOALS = {'WEIGHT_GAIN', 'MUSCLE_BUILDING', 'HYPERTROPHY_GLUTES'}
RECOMP_GOALS = {'ABDOMINAL_DEFINITION', 'BODY_RECOMPOSITION'}


def build_dynamic_checkpoints(total_days: Optional[int]) -> List[Dict[str, Any]]:
    """
    Divides planning_duration_days into up to three chronological intervals:
      checkpoint_1 = round(D / 3)
      checkpoint_2 = round(D * 2 / 3)
      checkpoint_3 = D
    Handles very short durations (< 3 days) without duplicate day offsets.
    """
    if not total_days or total_days <= 0:
        return []
    d = int(total_days)
    if d == 1:
        return [{'id': 'checkpoint_1', 'order': 1, 'offset_days': 1, 'label': 'Day 1'}]
    if d == 2:
        return [
            {'id': 'checkpoint_1', 'order': 1, 'offset_days': 1, 'label': 'Day 1'},
            {'id': 'checkpoint_2', 'order': 2, 'offset_days': 2, 'label': 'Day 2'},
        ]
    d1 = max(1, _round_half_up(d / 3.0))
    d2 = max(d1 + 1, _round_half_up(d * 2.0 / 3.0))
    if d2 >= d:
        d2 = d - 1
        d1 = min(d1, d2 - 1) if d2 > 1 else 1
    d3 = max(d2 + 1, d)
    return [
        {'id': 'checkpoint_1', 'order': 1, 'offset_days': d1, 'label': f'Day {d1}'},
        {'id': 'checkpoint_2', 'order': 2, 'offset_days': d2, 'label': f'Day {d2}'},
        {'id': 'checkpoint_3', 'order': 3, 'offset_days': d3, 'label': f'Day {d3}'},
    ]


def _attendance_factor(frequency_days: int, min_factor: float = 0.4) -> float:
    return min(1.0, max(min_factor, (frequency_days or 3) / 3.0))


def _finalize_from_days(
    result: Dict[str, Any],
    *,
    planning_days: int,
    days_low: int,
    days_high: int,
    estimation_method: str,
) -> Dict[str, Any]:
    p_days = max(1, int(planning_days))
    d_low = max(1, min(p_days, int(days_low)))
    d_high = max(p_days, int(days_high))
    w_low = max(1, _round_half_up(d_low / 7.0))
    w_high = max(w_low + 1, _round_half_up(d_high / 7.0))
    result.update({
        'status': result.get('status') or 'ESTIMATED',
        'estimation_method': estimation_method,
        'planning_duration_days': p_days,
        'days_low': d_low,
        'days_high': d_high,
        'weeks_low': w_low,
        'weeks_high': w_high,
        'estimated_days_display': f'Approximately {p_days} days',
        'illustrative_range_display': f'{d_low}–{d_high} days',
        'milestones': build_dynamic_checkpoints(p_days),
    })
    return result


def _finalize_from_weeks(
    result: Dict[str, Any],
    weeks_low: int,
    weeks_high: int,
    *,
    estimation_method: str,
) -> Dict[str, Any]:
    w_low = max(1, int(weeks_low))
    w_high = max(w_low + 1, int(weeks_high))
    d_low = w_low * 7
    d_high = w_high * 7
    p_days = int(round((d_low + d_high) / 2.0))
    result.update({
        'status': result.get('status') or 'ESTIMATED',
        'estimation_method': estimation_method,
        'planning_duration_days': p_days,
        'days_low': d_low,
        'days_high': d_high,
        'weeks_low': w_low,
        'weeks_high': w_high,
        'estimated_days_display': f'{d_low}–{d_high} days',
        'illustrative_range_display': f'{d_low}–{d_high} days',
        'milestones': build_dynamic_checkpoints(p_days),
    })
    return result


def _run_dynamic_weight_model(**_kwargs: Any) -> Optional[Dict[str, Any]]:
    """
    Level 2 hook reserved for future validated NIH/Hall dynamic body-weight model integration.
    Returns None until a validated dynamic model is enabled.
    """
    return None


def _weeks_for_weight_goal(
    current_kg: float, target_kg: float, frequency_days: int, *, rate_key: str = 'FAT_LOSS',
) -> Optional[Dict[str, Any]]:
    is_gain = rate_key == 'WEIGHT_GAIN'
    delta = (target_kg - current_kg) if is_gain else (current_kg - target_kg)
    if delta <= 0:
        return None

    rates = RATE_ASSUMPTIONS[rate_key]
    factor = _attendance_factor(frequency_days)
    slow_kg = current_kg * (rates['slow_pct_per_week'] / 100.0) * factor
    fast_kg = current_kg * (rates['fast_pct_per_week'] / 100.0) * factor

    if slow_kg <= 0 or fast_kg <= 0:
        return None

    return {
        'metric': rates['metric'],
        'change_required': round(delta, 1),
        'unit': 'kg',
        'weeks_low': max(1, int(round(delta / fast_kg))),
        'weeks_high': max(2, int(round(delta / slow_kg))),
        'assumptions': [
            f"{rates['slow_pct_per_week']}-{rates['fast_pct_per_week']}% of body weight per week.",
            f"Scaled for {frequency_days or 3} session(s) a week against a 3-a-week plan.",
            rates['note'],
        ],
    }


def _weeks_for_custom_metric(
    target_metric: str,
    baseline_value: float,
    target_value: float,
    target_unit: str,
    frequency_days: int,
) -> Optional[Dict[str, Any]]:
    delta = abs(target_value - baseline_value)
    if delta <= 0:
        return None

    factor = _attendance_factor(frequency_days)
    metric_norm = (target_metric or '').strip().lower()

    if metric_norm == 'waist_cm':
        rates = RATE_ASSUMPTIONS['WAIST']
        slow, fast = rates['slow_cm_per_week'] * factor, rates['fast_cm_per_week'] * factor
        unit = target_unit or 'cm'
    elif metric_norm == 'body_fat_pct':
        rates = RATE_ASSUMPTIONS['BODY_FAT']
        slow, fast = rates['slow_pct_pts_per_week'] * factor, rates['fast_pct_pts_per_week'] * factor
        unit = target_unit or '%'
    elif metric_norm == 'reps':
        rates = RATE_ASSUMPTIONS['REPS']
        slow, fast = rates['slow_per_week'] * factor, rates['fast_per_week'] * factor
        unit = target_unit or 'reps'
    elif metric_norm == 'duration_sec':
        rates = RATE_ASSUMPTIONS['DURATION_SEC']
        slow, fast = rates['slow_per_week'] * factor, rates['fast_per_week'] * factor
        unit = target_unit or 'sec'
    elif metric_norm == 'distance_km':
        rates = RATE_ASSUMPTIONS['DISTANCE_KM']
        slow, fast = rates['slow_per_week'] * factor, rates['fast_per_week'] * factor
        unit = target_unit or 'km'
    else:
        slow = max(0.05, delta * 0.05) * factor
        fast = max(0.10, delta * 0.12) * factor
        rates = {'metric': target_metric or 'measurable target', 'note': 'Estimated from member-defined target gap and weekly attendance.'}
        unit = target_unit or 'units'

    if slow <= 0 or fast <= 0:
        return None

    return {
        'metric': rates['metric'],
        'change_required': round(delta, 1),
        'unit': unit,
        'weeks_low': max(1, int(round(delta / fast))),
        'weeks_high': max(2, int(round(delta / slow))),
        'assumptions': [
            f"Target change of {round(delta, 1)} {unit} scaled for {frequency_days or 3} session(s) a week.",
            rates['note'],
        ],
    }


def estimate_timeline(
    *,
    goal: str,
    current_weight_kg: Optional[float] = None,
    target_weight_kg: Optional[float] = None,
    current_waist_cm: Optional[float] = None,
    tdee_kcal: Optional[int] = None,
    daily_calorie_target: Optional[int] = None,
    target_metric: str = '',
    baseline_value: Optional[float] = None,
    target_value: Optional[float] = None,
    target_unit: str = '',
    weekly_frequency_days: int = 3,
    committed_weeks: Optional[int] = None,
    screening_outcome: Optional[str] = None,
    health_screening: Optional[Dict[str, Any]] = None,
    age_years: Optional[int] = None,
    observed: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Returns a personalized day/week planning estimate, illustrative scenario bounds,
    assumptions, limitations, and up to three dynamic checkpoints.
    """
    goal_norm = str(goal or 'POSTURE_ALIGNMENT').upper()
    result: Dict[str, Any] = {
        'status': 'ESTIMATED',
        'is_estimate': True,
        'basis': 'planned',
        'estimation_method': None,
        'goal': goal_norm,
        'goal_metric': target_metric or ('weight_kg' if target_weight_kg else ''),
        'planning_duration_days': None,
        'days_low': None,
        'days_high': None,
        'weeks_low': None,
        'weeks_high': None,
        'estimated_days_display': None,
        'illustrative_range_display': None,
        'committed_weeks': committed_weeks,
        'assumptions': [],
        'missing_inputs': [],
        'limitations': [],
        'warnings': [],
        'milestones': [],
        'calculation_version': CALCULATION_VERSION,
        'disclosure': (
            'An estimated planning duration, not a promise of a result by a date. '
            'It is recalculated at reassessment from observed progress.'
        ),
    }

    # --- Safety & eligibility guardrails (never treat 1200 kcal floor as universal safety) -
    if screening_outcome in ('DEFER_MEDICAL_CLEARANCE', 'STOPPED_SAFETY_CONCERNS'):
        result['status'] = 'REVIEW_REQUIRED'
        result['limitations'].append(
            'Assessment is deferred or stopped pending medical clearance; timeline is indicative only.'
        )
    if health_screening and health_screening.get('pregnancy_or_postpartum'):
        result['status'] = 'REVIEW_REQUIRED'
        result['limitations'].append(
            'Pregnancy/postpartum status requires qualified clinical review before applying calorie-deficit targets.'
        )
    if age_years is not None and age_years < 18:
        result['status'] = 'REVIEW_REQUIRED'
        result['limitations'].append(
            'Adult energy-balance formulas do not apply under age 18; qualified review is required.'
        )

    if (weekly_frequency_days or 0) < MIN_VIABLE_FREQUENCY:
        result['warnings'].append(
            f'At {weekly_frequency_days} session(s) a week the rate assumptions do not hold; '
            'treat any range as indicative only.'
        )

    # --- Level 3: Observed progress calibration (direction-checked) ----------------------
    if observed:
        weeks_elapsed = float(observed.get('weeks_elapsed') or 0)
        measurement_count = int(observed.get('measurement_count') or 2)
        raw_change = observed.get('weight_change_kg')  # previous - current (positive = lost)
        remaining = observed.get('remaining_kg')
        is_gain_goal = goal_norm in WEIGHT_GAIN_GOALS
        directional_progress = (
            (-float(raw_change) if is_gain_goal else float(raw_change))
            if raw_change is not None else None
        )
        if weeks_elapsed >= 2 and measurement_count >= 2 and directional_progress is not None and remaining and float(remaining) > 0:
            if directional_progress <= 0:
                if abs(directional_progress) < 0.1:
                    result['limitations'].append('Weight plateau observed since the previous assessment; keeping planned estimate until trend resumes.')
                else:
                    result['limitations'].append('Observed weight moved opposite to the goal target; review nutrition and adherence before recalibrating.')
            else:
                actual_rate_week = directional_progress / weeks_elapsed
                actual_rate_day = directional_progress / (weeks_elapsed * 7.0)
                if actual_rate_day > 0:
                    central_days = max(1, _round_half_up(float(remaining) / actual_rate_day))
                    result.update({
                        'basis': 'observed',
                        'observed_rate_per_week': round(actual_rate_week, 3),
                        'assumptions': [
                            f'Based on {directional_progress:.1f}kg progress over {weeks_elapsed:.0f} weeks '
                            f'({actual_rate_week:.2f}kg/week), not on a generic rate.',
                            'Scenario bounds (-20% to +30%) reflect short-sample variability.',
                        ],
                    })
                    attended = observed.get('sessions_attended')
                    planned = observed.get('sessions_planned')
                    if attended is not None and planned:
                        adherence = round(100.0 * float(attended) / float(planned))
                        result['attendance_pct'] = adherence
                        if adherence < 70:
                            result['warnings'].append(
                                f'Attendance is {adherence}% of plan. The range assumes it returns to plan.'
                            )
                    return _finalize_from_days(
                        result,
                        planning_days=central_days,
                        days_low=_round_half_up(central_days * 0.80),
                        days_high=_round_half_up(central_days * 1.30),
                        estimation_method='observed_progress',
                    )
        else:
            result['warnings'].append(
                'Not enough observed change yet to recalculate; showing the planned estimate.'
            )

    # --- Level 2: Dynamic body-weight model hook (reserved for future NIH integration) ----
    dynamic_out = _run_dynamic_weight_model(
        goal=goal_norm,
        current_weight_kg=current_weight_kg,
        target_weight_kg=target_weight_kg,
        tdee_kcal=tdee_kcal,
        daily_calorie_target=daily_calorie_target,
    )
    if dynamic_out:
        return dynamic_out

    # --- Level 1: Calorie-linked static energy-balance strategy (FAT_LOSS) ----------------
    if current_weight_kg and target_weight_kg:
        cur_w = float(current_weight_kg)
        tgt_w = float(target_weight_kg)

        if goal_norm in WEIGHT_LOSS_GOALS:
            if tgt_w >= cur_w:
                result['status'] = 'ALREADY_ACHIEVED'
                result['driver'] = 'strength and conditioning'
                result['limitations'].append('Target weight is already reached relative to current weight.')
                return result

            weight_delta_kg = cur_w - tgt_w
            if tdee_kcal is not None and daily_calorie_target is not None:
                planned_deficit = int(tdee_kcal) - int(daily_calorie_target)
                if planned_deficit <= 0:
                    result['status'] = 'REVIEW_REQUIRED'
                    result['limitations'].append(
                        'Planned daily energy deficit is zero or negative under current calorie targets; '
                        'qualified coach/nutritionist review is required.'
                    )
                    return result

                central_days = max(1, _round_half_up((weight_delta_kg * ENERGY_EQUIVALENT_KCAL_PER_KG) / planned_deficit))
                d_low = max(1, _round_half_up(central_days * PLANNING_SCENARIO_BOUNDS['low_multiplier']))
                d_high = max(central_days, _round_half_up(central_days * PLANNING_SCENARIO_BOUNDS['high_multiplier']))
                result.update({
                    'goal_metric': 'weight_kg',
                    'driver': 'energy balance',
                    'change_required': round(weight_delta_kg, 1),
                    'unit': 'kg',
                    'planned_deficit_kcal': planned_deficit,
                    'assumptions': [
                        f'Static energy-balance approximation (7,700 kcal/kg) using {planned_deficit} kcal/day planned deficit '
                        f'(TDEE {tdee_kcal} kcal − target {daily_calorie_target} kcal).',
                        'Activity level is already accounted for inside TDEE (not double-counted).',
                        'Scenario bounds (-15% / +25%) are illustrative planning scenarios, not a statistical confidence interval.',
                    ],
                })
                result['limitations'].append(
                    'Static approximation: a fixed planned deficit can produce similar initial estimates for members with the same weight delta, and does not model metabolic adaptation.'
                )
                return _finalize_from_days(
                    result,
                    planning_days=central_days,
                    days_low=d_low,
                    days_high=d_high,
                    estimation_method='static_energy_balance',
                )

            # Fallback when height/TDEE is not provided
            weight_band = _weeks_for_weight_goal(cur_w, tgt_w, weekly_frequency_days, rate_key='FAT_LOSS')
            if weight_band:
                result.update({
                    'goal_metric': 'weight_kg',
                    'driver': weight_band['metric'],
                    'change_required': weight_band['change_required'],
                    'unit': weight_band['unit'],
                    'assumptions': weight_band['assumptions'],
                })
                result['limitations'].append('Height/TDEE not provided; showing weight-percentage fallback instead of calorie-linked estimation.')
                return _finalize_from_weeks(
                    result, weight_band['weeks_low'], weight_band['weeks_high'],
                    estimation_method='weight_percentage_fallback',
                )

        elif goal_norm in WEIGHT_GAIN_GOALS:
            # Separate reviewed strategy — never uses the 7,700 kcal/kg fat-loss formula
            weight_band = _weeks_for_weight_goal(cur_w, tgt_w, weekly_frequency_days, rate_key='WEIGHT_GAIN')
            if weight_band:
                result.update({
                    'goal_metric': 'weight_kg',
                    'driver': weight_band['metric'],
                    'change_required': weight_band['change_required'],
                    'unit': weight_band['unit'],
                    'assumptions': weight_band['assumptions'],
                })
                return _finalize_from_weeks(
                    result, weight_band['weeks_low'], weight_band['weeks_high'],
                    estimation_method='weight_gain_progression',
                )
            result['status'] = 'ALREADY_ACHIEVED'
            result['driver'] = 'strength and conditioning'
            result['limitations'].append('Target weight is already reached relative to current weight.')
            return result

        else:
            rate_key = 'RECOMPOSITION' if goal_norm in RECOMP_GOALS else 'FAT_LOSS'
            weight_band = _weeks_for_weight_goal(cur_w, tgt_w, weekly_frequency_days, rate_key=rate_key)
            if weight_band:
                result.update({
                    'goal_metric': 'weight_kg',
                    'driver': weight_band['metric'],
                    'change_required': weight_band['change_required'],
                    'unit': weight_band['unit'],
                    'assumptions': weight_band['assumptions'],
                })
                return _finalize_from_weeks(
                    result, weight_band['weeks_low'], weight_band['weeks_high'],
                    estimation_method='weight_percentage_fallback',
                )

    # --- Custom / proxy measurable target -------------------------------------------------
    effective_baseline = baseline_value
    if effective_baseline is None and (target_metric or '').lower() == 'waist_cm' and current_waist_cm:
        effective_baseline = float(current_waist_cm)
    elif effective_baseline is None and (target_metric or '').lower() == 'weight_kg' and current_weight_kg:
        effective_baseline = float(current_weight_kg)

    if target_metric and effective_baseline is not None and target_value is not None:
        if float(effective_baseline) == float(target_value):
            result['status'] = 'ALREADY_ACHIEVED'
            result['limitations'].append('Target value matches the baseline measurement.')
            return result
        band = _weeks_for_custom_metric(
            target_metric, float(effective_baseline), float(target_value), target_unit, weekly_frequency_days,
        )
        if band:
            result.update({
                'goal_metric': target_metric,
                'driver': band['metric'],
                'change_required': band['change_required'],
                'unit': band['unit'],
                'assumptions': band['assumptions'],
            })
            return _finalize_from_weeks(
                result, band['weeks_low'], band['weeks_high'],
                estimation_method='custom_metric_progression',
            )

    # --- Appearance / recomposition goals without measurable proxy ------------------------
    if goal_norm in RECOMP_GOALS:
        if not current_weight_kg and not current_waist_cm:
            result['status'] = 'INSUFFICIENT_DATA'
            result['missing_inputs'] = ['measured_weight_kg or waist_circumference_cm', 'measurable proxy target']
            result['limitations'].append(
                'Enter current weight/waist in Vitals and a measurable proxy target (e.g. target weight or waist cm) to estimate days.'
            )
            return result
        result['status'] = 'REVIEW_REQUIRED'
        result['missing_inputs'] = ['measurable proxy target (target weight, waist cm, or body fat %)']
        result['limitations'].append(
            'Visible definition goals require a coach-selected measurable proxy (target weight, waist cm, or body fat %) for a personalized day range.'
        )

    # Fallback to capability-progression assumption.
    rates = RATE_ASSUMPTIONS['STRENGTH']
    factor = _attendance_factor(weekly_frequency_days, min_factor=0.5)
    result.update({
        'driver': rates['metric'],
        'assumptions': [
            f"{rates['fast_weeks_per_level']}-{rates['slow_weeks_per_level']} weeks to move one "
            'capability level.',
            f'Scaled for {weekly_frequency_days or 3} session(s) a week.',
            rates['note'],
        ],
    })
    return _finalize_from_weeks(
        result,
        int(round(rates['fast_weeks_per_level'] / factor)),
        int(round(rates['slow_weeks_per_level'] / factor)),
        estimation_method='capability_progression',
    )


def timeline_for_assessment(assessment, previous=None) -> Dict[str, Any]:
    """Builds the estimate for one assessment, using TDEE/target and prior trend when available."""
    observed: Optional[Dict[str, Any]] = None

    if previous is not None and previous.measured_weight_kg and assessment.measured_weight_kg:
        created_now = getattr(assessment, 'created_at', None)
        created_then = getattr(previous, 'created_at', None)
        if created_now and created_then:
            weeks = max(0.0, (created_now - created_then).days / 7.0)
            change = float(previous.measured_weight_kg) - float(assessment.measured_weight_kg)
            target = getattr(assessment, 'target_weight_kg', None)
            remaining = (
                abs(float(assessment.measured_weight_kg) - float(target))
                if target else None
            )
            observed = {
                'weeks_elapsed': weeks,
                'weight_change_kg': change,
                'remaining_kg': remaining,
                'measurement_count': 2,
            }

    return estimate_timeline(
        goal=assessment.target_goal,
        current_weight_kg=float(assessment.measured_weight_kg) if assessment.measured_weight_kg else None,
        target_weight_kg=float(getattr(assessment, 'target_weight_kg', 0) or 0) or None,
        current_waist_cm=(
            float(assessment.waist_circumference_cm)
            if getattr(assessment, 'waist_circumference_cm', None)
            else None
        ),
        tdee_kcal=getattr(assessment, 'tdee_kcal', None),
        daily_calorie_target=getattr(assessment, 'daily_calorie_target', None),
        target_metric=getattr(assessment, 'target_metric', '') or '',
        baseline_value=(
            float(assessment.baseline_value)
            if getattr(assessment, 'baseline_value', None) is not None
            else None
        ),
        target_value=(
            float(assessment.target_value)
            if getattr(assessment, 'target_value', None) is not None
            else None
        ),
        target_unit=getattr(assessment, 'target_unit', '') or '',
        weekly_frequency_days=assessment.weekly_frequency_days or 3,
        committed_weeks=assessment.target_timeline_weeks,
        screening_outcome=getattr(assessment, 'screening_outcome', None),
        health_screening=getattr(assessment, 'health_screening', None) or {},
        age_years=getattr(assessment, 'member_age_years', None),
        observed=observed,
    )
