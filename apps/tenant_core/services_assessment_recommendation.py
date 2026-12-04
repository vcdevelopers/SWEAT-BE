"""
apps/tenant_core/services_assessment_recommendation.py — Assessment-Based Membership Recommendation Engine (R2-R5).

Six-stage deterministic pipeline:
1. Centralized package eligibility filter (org, branch, program, version, trial exclusion, entitlements, price, safety).
2. Shared entitlement & capacity resolution (services_assessment_entitlements).
3. Customer requirement profile normalization.
4. Transparent versioned weighted scoring (normalized when budget skipped).
5. Distinct, qualified recommendation categorization + customer-facing reasons & limitations.
6. Manual override preservation, snapshot hashing, and staleness detection.
"""

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

from django.db import transaction
from django.utils import timezone

from .models_assessment import MemberAssessment
from .models_catalog import Package
from .services_assessment_entitlements import resolve_package_version_entitlements

RECOMMENDATION_SCHEMA_VERSION = 1
RECOMMENDATION_SCORING_VERSION = 'v1'

BUDGET_THRESHOLDS_INR: Dict[str, float] = {
    'Starter / value plan': 6000.0,
    'Standard studio plan': 15000.0,
    'Premium / 1-on-1 coaching': 40000.0,
}

GOAL_PROGRAM_DELIVERY_PREF: Dict[str, set] = {
    'POSTURE_ALIGNMENT': {'INDIVIDUAL_SERVICE', 'PERSONAL_TRAINING', 'GROUP_CLASS', 'GROUP'},
    'MOBILITY_LONGEVITY': {'INDIVIDUAL_SERVICE', 'PERSONAL_TRAINING', 'GROUP_CLASS', 'GROUP'},
    'FAT_LOSS': {'GROUP_CLASS', 'GROUP', 'HYBRID', 'INDIVIDUAL_SERVICE', 'OPEN_ACCESS'},
    'ABDOMINAL_DEFINITION': {'GROUP_CLASS', 'GROUP', 'INDIVIDUAL_SERVICE', 'HYBRID'},
    'BODY_RECOMPOSITION': {'GROUP_CLASS', 'GROUP', 'INDIVIDUAL_SERVICE', 'OPEN_ACCESS'},
    'ENDURANCE': {'GROUP_CLASS', 'GROUP', 'HYBRID', 'OPEN_ACCESS'},
    'STRENGTH_CONDITIONING': {'INDIVIDUAL_SERVICE', 'PERSONAL_TRAINING', 'OPEN_ACCESS', 'OPEN_GYM', 'GROUP_CLASS'},
    'MUSCLE_BUILDING': {'INDIVIDUAL_SERVICE', 'PERSONAL_TRAINING', 'OPEN_ACCESS', 'OPEN_GYM'},
    'WEIGHT_GAIN': {'INDIVIDUAL_SERVICE', 'PERSONAL_TRAINING', 'OPEN_ACCESS', 'OPEN_GYM'},
    'HYPERTROPHY_GLUTES': {'INDIVIDUAL_SERVICE', 'PERSONAL_TRAINING', 'GROUP_CLASS'},
    'CUSTOM': {'GROUP_CLASS', 'INDIVIDUAL_SERVICE', 'OPEN_ACCESS', 'HYBRID'},
}


def check_package_eligibility(
    pkg: Package,
    *,
    organization,
    branch=None,
    screening_outcome: str = '',
    ver=None,
    db_alias: str = 'default',
    as_of=None,
) -> Tuple[bool, Optional[str], Optional[Any], Optional[Dict[str, Any]]]:
    """
    Centralized package eligibility check reused across automatic recommendations,
    assessment creation, manual package selection, and final approval.
    """
    now = as_of or timezone.now()
    if pkg is None:
        return False, 'Package does not exist.', None, None

    org_id = getattr(organization, 'id', organization)
    if org_id and getattr(pkg, 'organization_id', None) != org_id:
        return False, 'Package does not belong to this organization.', None, None

    if getattr(pkg, 'status', None) != 'ACTIVE':
        return False, f'Package "{pkg.name}" is not active.', None, None

    program = getattr(pkg, 'program', None)
    if program is None or getattr(program, 'status', None) != 'ACTIVE':
        return False, f'Program for "{pkg.name}" is not active.', None, None

    # Program branch availability (if configured on the program)
    branch_id = getattr(branch, 'id', None)
    if hasattr(program, 'branch_availabilities'):
        pba_qs = program.branch_availabilities.all()
        if hasattr(pba_qs, 'using'):
            pba_qs = pba_qs.using(db_alias)
        pba_rows = list(pba_qs)
        if pba_rows:
            if not branch_id:
                return False, f'Program "{program.name}" requires a specific branch.', None, None
            matched_pba = [
                r for r in pba_rows
                if getattr(r, 'branch_id', None) == branch_id
                and getattr(r, 'is_active', False)
                and (not getattr(r, 'effective_from', None) or r.effective_from <= now)
                and (not getattr(r, 'effective_to', None) or r.effective_to >= now)
            ]
            if not matched_pba:
                return False, f'Program "{program.name}" is not available at this branch.', None, None

    # Package branch availability (if configured on the package)
    if hasattr(pkg, 'branch_availabilities'):
        pkba_qs = pkg.branch_availabilities.all()
        if hasattr(pkba_qs, 'using'):
            pkba_qs = pkba_qs.using(db_alias)
        pkba_rows = list(pkba_qs)
        if pkba_rows:
            if not branch_id:
                return False, f'Package "{pkg.name}" requires a branch where it is enabled.', None, None
            matched_pkba = [
                r for r in pkba_rows
                if getattr(r, 'branch_id', None) == branch_id
                and getattr(r, 'status', None) == 'ENABLED'
                and (not getattr(r, 'available_from', None) or r.available_from <= now)
                and (not getattr(r, 'available_until', None) or r.available_until >= now)
            ]
            if not matched_pkba:
                return False, f'Package "{pkg.name}" is disabled or unavailable at this branch.', None, None

    # Applicable PackageVersion
    if ver is None:
        ver = pkg.get_active_version(as_of=now) if hasattr(pkg, 'get_active_version') else None
    if ver is None or getattr(ver, 'status', None) != 'ACTIVE':
        return False, f'Package "{pkg.name}" has no active published version.', None, None

    eff_from = getattr(ver, 'effective_from', None)
    eff_until = getattr(ver, 'effective_until', None)
    if eff_from and eff_from > now:
        return False, f'Package version for "{pkg.name}" is not yet effective.', None, None
    if eff_until and eff_until < now:
        return False, f'Package version for "{pkg.name}" has expired.', None, None

    if getattr(ver, 'is_trial', False) or getattr(ver, 'is_trial_package', False) or getattr(ver, 'only_for_trial', False):
        return False, f'Trial-only package "{pkg.name}" is excluded from paid membership recommendations.', None, None

    ent = resolve_package_version_entitlements(
        pkg,
        ver,
        organization_id=org_id,
        branch=branch,
        version_source='recommended_package_version',
        db_alias=db_alias,
        as_of=now,
    )
    if not ent.get('entitlements'):
        return False, f'Package "{pkg.name}" has no active entitlements configured.', None, None
    if ent.get('price') is None:
        return False, f'Package "{pkg.name}" has no active price for this branch or organization.', None, None

    # Safety restriction check (applied before scoring, independent of package type or price)
    outcome_upper = (screening_outcome or '').upper()
    if outcome_upper == 'STOPPED_SAFETY_CONCERNS':
        if not ent.get('has_coaching') and not ent.get('has_assessments'):
            return False, f'Package "{pkg.name}" requires 1-on-1 coaching or assessment clearance under current safety restrictions.', None, None
    elif outcome_upper == 'DEFER_MEDICAL_CLEARANCE':
        pkg_text = f"{pkg.name} {getattr(program, 'name', '')}".lower()
        is_uncoached_open = ent.get('has_open_access') and not ent.get('has_coaching') and not ent.get('has_classes')
        is_uncoached_high_intensity = ('bootcamp' in pkg_text or 'hiit' in pkg_text or 'conditioning' in pkg_text) and not ent.get('has_coaching')
        if is_uncoached_open or is_uncoached_high_intensity:
            return False, f'Package "{pkg.name}" is incompatible with current medical/safety restrictions.', None, None

    return True, None, ver, ent


def filter_eligible_packages(
    *,
    organization,
    branch=None,
    screening_outcome: str = '',
    db_alias: str = 'default',
    as_of=None,
) -> List[Tuple[Package, Any, Dict[str, Any]]]:
    """Returns only strictly eligible (Package, PackageVersion, EntitlementSummary) tuples."""
    if organization is None:
        return []
    pkgs = (
        Package.objects.using(db_alias)
        .filter(organization=organization, status='ACTIVE')
        .select_related('program', 'program__category', 'program__program_type')
        .prefetch_related(
            'branch_availabilities',
            'program__branch_availabilities',
            'versions__prices',
            'versions__entitlement_definitions',
        )
        .order_by('name', 'id')
    )
    eligible: List[Tuple[Package, Any, Dict[str, Any]]] = []
    for pkg in pkgs:
        ok, _reason, ver, ent = check_package_eligibility(
            pkg,
            organization=organization,
            branch=branch,
            screening_outcome=screening_outcome,
            db_alias=db_alias,
            as_of=as_of,
        )
        if ok and ver is not None and ent is not None:
            eligible.append((pkg, ver, ent))
    return eligible


def build_requirement_profile(
    *,
    target_goal: str = 'POSTURE_ALIGNMENT',
    preferred_training_style: str = 'PILATES',
    weekly_frequency_days: int = 3,
    target_timeline_months: int = 3,
    training_experience: str = 'BEGINNER',
    perceived_barrier: str = '',
    member_confidence_score: Optional[int] = None,
    readiness_stage: str = '',
    screening_outcome: str = 'CLEARED',
    capability_matrix: Optional[Dict[str, str]] = None,
    goal_discovery_answers: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    gd = dict(goal_discovery_answers or {})
    matrix = dict(capability_matrix or {})
    needs_support = (
        (screening_outcome or '').upper() in ('PROCEED_WITH_MODIFICATIONS', 'DEFER_MEDICAL_CLEARANCE')
        or (training_experience or '').upper() == 'BEGINNER'
        or any(str(v) in ('Developing', 'Needs Attention', 'Restricted') for v in matrix.values())
    )
    budget_comfort = str(gd.get('budget_comfort') or '').strip()
    has_explicit_budget = bool(budget_comfort and budget_comfort != 'Prefer to discuss')
    return {
        'primary_goal': (target_goal or 'POSTURE_ALIGNMENT').upper(),
        'preferred_training_style': (preferred_training_style or 'PILATES').upper(),
        'sessions_per_week': max(1, int(weekly_frequency_days or 3)),
        'target_timeline_months': max(1, int(target_timeline_months or 3)),
        'preferred_format': str(gd.get('preferred_format') or 'Studio').strip(),
        'training_experience': (training_experience or 'BEGINNER').upper(),
        'main_barrier': str(perceived_barrier or '').strip(),
        'confidence_score': member_confidence_score,
        'readiness_stage': (readiness_stage or '').upper(),
        'screening_outcome': (screening_outcome or 'CLEARED').upper(),
        'requires_coaching_support': needs_support,
        'budget_comfort': budget_comfort if has_explicit_budget else '',
        'has_explicit_budget': has_explicit_budget,
    }


def _profile_from_assessment(assessment: MemberAssessment) -> Dict[str, Any]:
    return build_requirement_profile(
        target_goal=getattr(assessment, 'target_goal', 'POSTURE_ALIGNMENT'),
        preferred_training_style=getattr(assessment, 'preferred_training_style', 'PILATES'),
        weekly_frequency_days=getattr(assessment, 'weekly_frequency_days', 3) or 3,
        target_timeline_months=getattr(assessment, 'target_timeline_months', 3) or 3,
        training_experience=getattr(assessment, 'training_experience', 'BEGINNER'),
        perceived_barrier=getattr(assessment, 'perceived_barrier', ''),
        member_confidence_score=getattr(assessment, 'member_confidence_score', None),
        readiness_stage=getattr(assessment, 'readiness_stage', ''),
        screening_outcome=getattr(assessment, 'screening_outcome', 'CLEARED'),
        capability_matrix=getattr(assessment, 'capability_matrix', None) or {},
        goal_discovery_answers=getattr(assessment, 'goal_discovery_answers', None) or {},
    )


def _estimate_package_capacity(ent: Dict[str, Any], profile: Dict[str, Any]) -> Dict[str, Any]:
    """Computes realistic weekly & journey coverage without equating UNLIMITED to 365 sessions."""
    total_days = max(1, int(ent.get('total_days') or ent.get('validity_days') or 30))
    weeks_covered = max(1.0, total_days / 7.0)
    weekly_need = profile['sessions_per_week']
    journey_need = int(round(weekly_need * 4.33 * profile['target_timeline_months']))
    access_type = ent.get('access_type', 'NONE')
    cap = ent.get('capacity_by_type') or {}

    if access_type == 'UNLIMITED':
        return {
            'access_type': 'UNLIMITED',
            'validity_days': total_days,
            'weekly_capacity': 'Unlimited within validity',
            'journey_coverage_weeks': round(weeks_covered, 1),
            'supports_weekly_frequency': True,
            'total_usable_sessions': None,
        }

    if access_type == 'CREDIT_WALLET':
        cw = ent.get('credit_wallet') or {}
        est_sessions = cw.get('estimated_sessions')
        if est_sessions is not None:
            weeks_at_freq = round(est_sessions / max(1, weekly_need), 1)
            return {
                'access_type': 'CREDIT_WALLET',
                'validity_days': total_days,
                'weekly_capacity': f'{est_sessions} estimated sessions from {int(cw.get("credits") or 0)} credits',
                'journey_coverage_weeks': weeks_at_freq,
                'supports_weekly_frequency': est_sessions >= weekly_need,
                'total_usable_sessions': est_sessions,
            }
        return {
            'access_type': 'CREDIT_WALLET',
            'validity_days': total_days,
            'weekly_capacity': f'{int(cw.get("credits") or 0)} booking credits (redemption depends on class)',
            'journey_coverage_weeks': None,
            'supports_weekly_frequency': True,
            'total_usable_sessions': None,
        }

    # FIXED_SESSIONS: keep PT separate from class/home/cross sessions
    group_or_home = sum(
        int((cap.get(et) or {}).get('units') or 0)
        for et in ('HOME_BRANCH_SESSION', 'CROSS_BRANCH_SESSION', 'CLASS_SESSION')
    )
    pt_units = int((cap.get('PERSONAL_TRAINING_SESSION') or {}).get('units') or 0)
    usable = group_or_home if group_or_home > 0 else pt_units
    weeks_at_freq = round(usable / max(1, weekly_need), 1) if usable > 0 else 0.0
    return {
        'access_type': 'FIXED_SESSIONS',
        'validity_days': total_days,
        'weekly_capacity': f'{usable} sessions across {total_days} days' if usable else f'Limited ({total_days} days)',
        'journey_coverage_weeks': weeks_at_freq,
        'supports_weekly_frequency': usable >= min(weekly_need * 2, journey_need),
        'total_usable_sessions': usable,
    }


def score_package_for_profile(
    pkg: Package,
    ver,
    ent: Dict[str, Any],
    profile: Dict[str, Any],
) -> Dict[str, Any]:
    """Transparent 7-factor weighted scoring model (normalizes missing budget)."""
    program = getattr(pkg, 'program', None)
    delivery_mode = (getattr(program, 'delivery_mode', '') or '').upper()
    prog_cat = (getattr(getattr(program, 'category', None), 'name', '') or '').lower()
    prog_type = (getattr(getattr(program, 'program_type', None), 'code', '') or '').lower()
    pkg_text = f"{pkg.name} {getattr(program, 'name', '')} {getattr(program, 'description', '') or ''}".lower()

    # 1. Goal & program alignment (max 25)
    goal = profile['primary_goal']
    preferred_modes = GOAL_PROGRAM_DELIVERY_PREF.get(goal, set())
    goal_score = 12.0
    if delivery_mode in preferred_modes:
        goal_score = 22.0
    if goal in ('POSTURE_ALIGNMENT', 'MOBILITY_LONGEVITY') and ('pilates' in pkg_text or 'mobility' in prog_cat or 'reformer' in pkg_text):
        goal_score = 25.0
    elif goal in ('MUSCLE_BUILDING', 'WEIGHT_GAIN', 'STRENGTH_CONDITIONING') and (ent.get('has_coaching') or ent.get('has_open_access') or 'strength' in pkg_text):
        goal_score = max(goal_score, 23.0)
    elif goal in ('FAT_LOSS', 'BODY_RECOMPOSITION', 'ENDURANCE') and (ent.get('has_classes') or 'bootcamp' in pkg_text or 'hiit' in pkg_text or 'conditioning' in pkg_text):
        goal_score = max(goal_score, 24.0)
    elif 'membership' in prog_type:
        goal_score = max(goal_score, 18.0)

    # 2. Training style compatibility (max 20)
    style = profile['preferred_training_style']
    style_score = 10.0
    if style == 'PILATES' and ('pilates' in pkg_text or 'reformer' in pkg_text or delivery_mode == 'GROUP_CLASS'):
        style_score = 20.0 if 'pilates' in pkg_text else 15.0
    elif style == 'STRENGTH' and (ent.get('has_coaching') or ent.get('has_open_access') or 'strength' in pkg_text):
        style_score = 20.0
    elif style in ('BOOTCAMP', 'HIIT_BOOTCAMP') and (ent.get('has_classes') or delivery_mode in ('GROUP_CLASS', 'GROUP')):
        style_score = 20.0 if ('bootcamp' in pkg_text or 'hiit' in pkg_text) else 16.0
    elif style in ('MIXED', 'HYBRID') and (ent.get('has_classes') and (ent.get('has_open_access') or ent.get('has_coaching'))):
        style_score = 20.0

    # 3. Session & access capacity fit (max 15)
    coverage = _estimate_package_capacity(ent, profile)
    journey_weeks = profile['target_timeline_months'] * 4.33
    if coverage['access_type'] == 'UNLIMITED':
        cap_score = 14.0 if coverage['validity_days'] >= 28 else 10.0
    elif coverage['total_usable_sessions'] is not None:
        cov_w = coverage['journey_coverage_weeks'] or 0.0
        ratio = min(1.5, cov_w / max(1.0, journey_weeks))
        cap_score = 15.0 if 0.7 <= ratio <= 1.25 else (12.0 if ratio >= 0.33 else 8.0)
    else:
        cap_score = 11.0  # CREDIT_WALLET without explicit per-booking rule

    # 4. Coaching & support compatibility (max 15)
    # Note: low confidence or safety flags never automatically force expensive PT-only packs
    if profile['requires_coaching_support']:
        if ent.get('has_coaching') and ent.get('has_classes'):
            support_score = 15.0
        elif ent.get('has_classes') or ent.get('has_coaching'):
            support_score = 13.0
        elif ent.get('has_assessments'):
            support_score = 10.0
        else:
            support_score = 6.0
    else:
        support_score = 14.0 if (ent.get('has_classes') or ent.get('has_open_access')) else 12.0

    # 5. Duration suitability (max 10)
    total_days = int(ent.get('total_days') or 30)
    target_days = profile['target_timeline_months'] * 30
    if 28 <= total_days <= max(90, target_days):
        dur_score = 10.0 if abs(total_days - min(target_days, 90)) <= 60 else 8.0
    else:
        dur_score = 7.0

    # 6. Training format compatibility (max 10) — never infer home/online/hybrid from unrelated fields
    fmt = profile['preferred_format'].lower()
    if fmt == 'studio':
        fmt_score = 10.0 if delivery_mode in ('GROUP_CLASS', 'GROUP', 'INDIVIDUAL_SERVICE', 'PERSONAL_TRAINING', 'OPEN_ACCESS', 'OPEN_GYM') else 7.0
    elif fmt == 'hybrid':
        fmt_score = 10.0 if delivery_mode == 'HYBRID' else 5.0
    elif fmt == 'travel-friendly':
        fmt_score = 10.0 if (ent.get('has_cross_branch') or delivery_mode == 'HYBRID') else 5.0
    elif fmt in ('home', 'online'):
        fmt_score = 10.0 if delivery_mode == 'HYBRID' else 4.0
    else:
        fmt_score = 7.0

    # 7. Explicit affordability preference (max 5)
    price_val = float((ent.get('price') or {}).get('total_price') or 0)
    if profile['has_explicit_budget']:
        max_budget = BUDGET_THRESHOLDS_INR.get(profile['budget_comfort'])
        if max_budget is not None:
            aff_score = 5.0 if price_val <= max_budget else (2.0 if price_val <= max_budget * 1.25 else 0.0)
        else:
            aff_score = 3.0
        raw_total = goal_score + style_score + cap_score + support_score + dur_score + fmt_score + aff_score
        normalized_score = round(raw_total, 2)
    else:
        aff_score = None
        raw_total = goal_score + style_score + cap_score + support_score + dur_score + fmt_score
        normalized_score = round((raw_total / 95.0) * 100.0, 2)

    return {
        'score': normalized_score,
        'breakdown': {
            'goal_program_alignment': round(goal_score, 2),
            'training_style_compatibility': round(style_score, 2),
            'session_access_capacity': round(cap_score, 2),
            'coaching_support_compatibility': round(support_score, 2),
            'duration_suitability': round(dur_score, 2),
            'training_format_compatibility': round(fmt_score, 2),
            'affordability_fit': aff_score,
        },
        'coverage': coverage,
    }


def _build_reasons_and_limitations(
    pkg: Package,
    ent: Dict[str, Any],
    scoring: Dict[str, Any],
    profile: Dict[str, Any],
) -> Tuple[List[str], List[str]]:
    cov = scoring['coverage']
    reasons: List[str] = [
        f"Supports your {profile['sessions_per_week']}-session weekly routine ({cov['weekly_capacity']})."
    ]
    if ent.get('has_classes') or ent.get('has_coaching'):
        reasons.append('Includes structured coached sessions aligned to your movement baseline.')
    if cov['validity_days']:
        reasons.append(f"Valid for {cov['validity_days']} days to establish consistent momentum.")

    limitations: List[str] = []
    if cov['access_type'] == 'FIXED_SESSIONS' and cov['journey_coverage_weeks'] is not None:
        journey_w = round(profile['target_timeline_months'] * 4.33, 1)
        if cov['journey_coverage_weeks'] < journey_w:
            limitations.append(
                f"Covers approximately {cov['journey_coverage_weeks']} weeks at {profile['sessions_per_week']}x/week (initial block of your {profile['target_timeline_months']}-month goal)."
            )
    if cov['access_type'] == 'CREDIT_WALLET' and (ent.get('credit_wallet') or {}).get('estimated_sessions') is None:
        limitations.append('Credit redemption per class varies by studio program; exact session count depends on bookings.')
    if not ent.get('has_coaching'):
        limitations.append('Does not include 1-on-1 personal training sessions.')
    if not ent.get('has_nutrition_service'):
        limitations.append('Paid nutrition coaching is not bundled into this membership.')
    return reasons, limitations


def _format_candidate(
    pkg: Package,
    ver,
    ent: Dict[str, Any],
    scoring: Dict[str, Any],
    profile: Dict[str, Any],
    category: str,
    rank: int,
) -> Dict[str, Any]:
    reasons, limitations = _build_reasons_and_limitations(pkg, ent, scoring, profile)
    price_info = ent.get('price') or {}
    return {
        'rank': rank,
        'category': category,
        'package_id': str(pkg.id),
        'package_version_id': str(ver.id),
        'name': ent.get('package_name') or pkg.name,
        'program_name': getattr(getattr(pkg, 'program', None), 'name', ''),
        'price': price_info.get('total_price', 0.0),
        'currency': price_info.get('currency', 'INR'),
        'price_source': price_info.get('price_source', 'organization_default'),
        'validity_days': scoring['coverage']['validity_days'],
        'duration_label': ent.get('duration_label', ''),
        'verified_benefits': ent.get('verified_benefits', []),
        'coverage_summary': scoring['coverage'],
        'reasons': reasons,
        'limitations': limitations,
        'staff_details': {
            'suitability_score': scoring['score'],
            'score_breakdown': scoring['breakdown'],
        },
    }


def _categorize_ranked_candidates(
    ranked: List[Tuple[Package, Any, Dict[str, Any], Dict[str, Any]]],
    profile: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Assigns distinct, qualified categories without forcing duplicates."""
    if not ranked:
        return []

    chosen: List[Dict[str, Any]] = []
    used_pkg_ids = set()

    # 1. Best Overall Fit
    p0, v0, e0, s0 = ranked[0]
    chosen.append(_format_candidate(p0, v0, e0, s0, profile, 'Best Overall Fit', 1))
    used_pkg_ids.add(str(p0.id))

    # 2. Flexible Start (shorter duration <= 45 days or lower price than top)
    top_price = float((e0.get('price') or {}).get('total_price') or 0)
    for p, v, e, s in ranked[1:]:
        if str(p.id) in used_pkg_ids:
            continue
        p_price = float((e.get('price') or {}).get('total_price') or 0)
        if int(e.get('total_days') or 999) <= 45 or (top_price > 0 and p_price < top_price):
            chosen.append(_format_candidate(p, v, e, s, profile, 'Flexible Start', len(chosen) + 1))
            used_pkg_ids.add(str(p.id))
            break

    # 3. Enhanced Coaching (includes PERSONAL_TRAINING_SESSION)
    for p, v, e, s in ranked[1:]:
        if str(p.id) in used_pkg_ids:
            continue
        if e.get('has_coaching'):
            chosen.append(_format_candidate(p, v, e, s, profile, 'Enhanced Coaching', len(chosen) + 1))
            used_pkg_ids.add(str(p.id))
            break

    # 4. Within Your Budget (only when budget_comfort is explicitly provided)
    if profile['has_explicit_budget']:
        max_b = BUDGET_THRESHOLDS_INR.get(profile['budget_comfort'])
        if max_b is not None:
            for p, v, e, s in ranked[1:]:
                if str(p.id) in used_pkg_ids:
                    continue
                p_price = float((e.get('price') or {}).get('total_price') or 0)
                if p_price <= max_b:
                    chosen.append(_format_candidate(p, v, e, s, profile, 'Within Your Budget', len(chosen) + 1))
                    used_pkg_ids.add(str(p.id))
                    break

    # 5. Best Value (highest score / price ratio among remaining)
    remaining = [(p, v, e, s) for p, v, e, s in ranked[1:] if str(p.id) not in used_pkg_ids]
    if remaining:
        remaining.sort(
            key=lambda row: (
                row[3]['score'] / max(1.0, float((row[2].get('price') or {}).get('total_price') or 1.0)),
                row[3]['score'],
            ),
            reverse=True,
        )
        pv, vv, ev, sv = remaining[0]
        chosen.append(_format_candidate(pv, vv, ev, sv, profile, 'Best Value', len(chosen) + 1))
        used_pkg_ids.add(str(pv.id))

    return chosen


def compute_recommendation_source_hash(
    profile: Dict[str, Any],
    eligible_items: List[Tuple[Package, Any, Dict[str, Any]]],
) -> str:
    payload = {
        'scoring_version': RECOMMENDATION_SCORING_VERSION,
        'profile': profile,
        'catalog': [
            {
                'package_id': str(p.id),
                'version_id': str(v.id),
                'price': e.get('price'),
                'entitlements': e.get('entitlements'),
            }
            for p, v, e in eligible_items
        ],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode('utf-8')).hexdigest()


def recommend_packages_for_inputs(
    *,
    organization,
    branch=None,
    profile: Dict[str, Any],
    db_alias: str = 'default',
) -> Dict[str, Any]:
    eligible = filter_eligible_packages(
        organization=organization,
        branch=branch,
        screening_outcome=profile.get('screening_outcome', ''),
        db_alias=db_alias,
    )
    source_hash = compute_recommendation_source_hash(profile, eligible)
    now_iso = timezone.now().isoformat()

    if not eligible:
        return {
            'schema_version': RECOMMENDATION_SCHEMA_VERSION,
            'scoring_version': RECOMMENDATION_SCORING_VERSION,
            'generated_at': now_iso,
            'source_hash': source_hash,
            'status': 'NO_MATCH',
            'recommended_package': None,
            'recommended_package_version': None,
            'recommended_program': None,
            'recommendation_reason': 'No suitable membership package is currently available for the selected requirements.',
            'recommendations': [],
            'alternatives': [],
        }

    ranked: List[Tuple[Package, Any, Dict[str, Any], Dict[str, Any]]] = []
    for pkg, ver, ent in eligible:
        scoring = score_package_for_profile(pkg, ver, ent, profile)
        ranked.append((pkg, ver, ent, scoring))

    ranked.sort(
        key=lambda row: (
            -row[3]['score'],
            float((row[2].get('price') or {}).get('total_price') or 0),
            str(row[1].id),
        )
    )

    categorized = _categorize_ranked_candidates(ranked, profile)
    top_pkg, top_ver, top_ent, _top_sc = ranked[0]
    top_card = categorized[0]
    reason = ' '.join(top_card['reasons'])

    return {
        'schema_version': RECOMMENDATION_SCHEMA_VERSION,
        'scoring_version': RECOMMENDATION_SCORING_VERSION,
        'generated_at': now_iso,
        'source_hash': source_hash,
        'status': 'MATCHED',
        'recommended_package': top_pkg,
        'recommended_package_version': top_ver,
        'recommended_program': getattr(top_pkg, 'program', None),
        'session_units': top_card['coverage_summary'].get('total_usable_sessions'),
        'price': top_card['price'],
        'recommendation_reason': reason,
        'recommendations': categorized,
        'alternatives': [
            {
                'id': c['package_id'],
                'package_version_id': c['package_version_id'],
                'category': c['category'],
                'name': c['name'],
                'sessions': c['coverage_summary'].get('total_usable_sessions'),
                'price': c['price'],
                'validity_days': c['validity_days'],
                'reasons': c['reasons'],
                'limitations': c['limitations'],
            }
            for c in categorized[1:]
        ],
    }


def recommend_packages_for_assessment(
    assessment: MemberAssessment,
    *,
    db_alias: str = 'default',
) -> Dict[str, Any]:
    profile = _profile_from_assessment(assessment)
    return recommend_packages_for_inputs(
        organization=assessment.organization,
        branch=getattr(assessment, 'branch', None),
        profile=profile,
        db_alias=db_alias,
    )


def is_recommendation_stale(
    assessment: MemberAssessment,
    *,
    db_alias: str = 'default',
) -> bool:
    snap = getattr(assessment, 'package_recommendation_snapshot', None) or {}
    if not snap or not snap.get('source_hash'):
        return True
    profile = _profile_from_assessment(assessment)
    eligible = filter_eligible_packages(
        organization=assessment.organization,
        branch=getattr(assessment, 'branch', None),
        screening_outcome=profile.get('screening_outcome', ''),
        db_alias=db_alias,
    )
    return snap.get('source_hash') != compute_recommendation_source_hash(profile, eligible)


def _snapshot_from_result(res: Dict[str, Any]) -> Dict[str, Any]:
    return {
        'schema_version': res['schema_version'],
        'scoring_version': res['scoring_version'],
        'generated_at': res['generated_at'],
        'source_hash': res['source_hash'],
        'status': res['status'],
        'recommendations': res['recommendations'],
    }


def select_assessment_package(
    assessment: MemberAssessment,
    *,
    actor_user,
    mode: str,
    package_id: Optional[str] = None,
    selection_reason: str = '',
    db_alias: str = 'default',
) -> MemberAssessment:
    """
    Sets AUTO, MANUAL, or NONE package selection on an assessment, validating eligibility
    and marking commitment_status='STALE' whenever the selected package/version changes.
    """
    mode = (mode or 'AUTO').upper()
    if mode not in ('AUTO', 'MANUAL', 'NONE'):
        raise ValueError('mode must be AUTO, MANUAL, or NONE.')

    prev_pkg_id = assessment.recommended_package_id
    prev_ver_id = assessment.recommended_package_version_id

    res = recommend_packages_for_assessment(assessment, db_alias=db_alias)
    snapshot = _snapshot_from_result(res)

    with transaction.atomic(using=db_alias):
        assessment.package_recommendation_snapshot = snapshot
        assessment.alternative_packages_payload = res.get('alternatives', [])

        if mode == 'NONE':
            assessment.package_recommendation_mode = 'NONE'
            assessment.recommended_package = None
            assessment.recommended_package_version = None
            assessment.recommended_program = None
            assessment.recommendation_reason = selection_reason.strip() or 'No package selected.'
            assessment.package_selected_by = actor_user
            assessment.package_selected_at = timezone.now()
            assessment.package_selection_reason = selection_reason.strip()
        elif mode == 'MANUAL':
            if not package_id:
                raise ValueError('package_id is required when mode is MANUAL.')
            pkg = (
                Package.objects.using(db_alias)
                .select_related('program')
                .filter(id=package_id, organization=assessment.organization)
                .first()
            )
            ok, err, ver, ent = check_package_eligibility(
                pkg,
                organization=assessment.organization,
                branch=getattr(assessment, 'branch', None),
                screening_outcome=getattr(assessment, 'screening_outcome', ''),
                db_alias=db_alias,
            )
            if not ok:
                raise ValueError(err or 'Selected package is not eligible.')
            assessment.package_recommendation_mode = 'MANUAL'
            assessment.recommended_package = pkg
            assessment.recommended_package_version = ver
            assessment.recommended_program = getattr(pkg, 'program', None)
            assessment.recommendation_reason = (
                selection_reason.strip()
                or f"Selected by coach: {ent.get('package_name') or pkg.name}."
            )
            assessment.package_selected_by = actor_user
            assessment.package_selected_at = timezone.now()
            assessment.package_selection_reason = selection_reason.strip()
        else:  # AUTO
            rec_pkg = res.get('recommended_package')
            assessment.package_recommendation_mode = 'AUTO' if rec_pkg else 'NONE'
            assessment.recommended_package = rec_pkg
            assessment.recommended_package_version = res.get('recommended_package_version')
            assessment.recommended_program = res.get('recommended_program')
            assessment.recommendation_reason = res.get('recommendation_reason')
            assessment.package_selected_by = None
            assessment.package_selected_at = None
            assessment.package_selection_reason = ''

        update_fields = [
            'package_recommendation_mode',
            'recommended_package',
            'recommended_package_version',
            'recommended_program',
            'recommendation_reason',
            'alternative_packages_payload',
            'package_selected_by',
            'package_selected_at',
            'package_selection_reason',
            'package_recommendation_snapshot',
            'updated_at',
        ]
        if (
            assessment.recommended_package_id != prev_pkg_id
            or assessment.recommended_package_version_id != prev_ver_id
        ) and getattr(assessment, 'commitment_status', 'NOT_GENERATED') in ('GENERATED', 'DRAFT', 'APPROVED'):
            assessment.commitment_status = 'STALE'
            update_fields.append('commitment_status')

        assessment.save(using=db_alias, update_fields=update_fields)
    return assessment
