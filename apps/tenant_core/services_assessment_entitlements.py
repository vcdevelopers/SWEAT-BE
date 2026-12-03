"""
apps/tenant_core/services_assessment_entitlements.py — Shared Package Entitlement,
Capacity & Pricing Resolver (used by both Recommendation Engine and Commitment Engine).
"""

import re
from typing import Any, Dict, List, Optional

from django.utils import timezone


def _clean_text(value: Any) -> str:
    if value is None:
        return ''
    return re.sub(r'\s+', ' ', str(value)).strip()


def _format_entitlement_benefit(ent) -> Dict[str, Any]:
    """Converts a PackageEntitlementDefinition into a verified, quantity-accurate benefit."""
    etype = getattr(ent, 'entitlement_type', 'OTHER')
    is_unlimited = bool(getattr(ent, 'is_unlimited', False))
    units_raw = getattr(ent, 'allocated_units', None)
    units_num = (
        int(units_raw)
        if units_raw is not None and float(units_raw).is_integer()
        else (float(units_raw) if units_raw is not None else None)
    )
    validity_days = getattr(ent, 'validity_days', None)
    cfg = getattr(ent, 'configuration', None) or {}
    suffix = f' (valid {validity_days} days)' if validity_days else ''

    if etype == 'HOME_BRANCH_SESSION':
        label = (
            f'Unlimited home studio sessions{suffix}'
            if is_unlimited
            else f'{units_num or 0} home studio sessions included{suffix}'
        )
    elif etype == 'CROSS_BRANCH_SESSION':
        label = (
            f'Unlimited cross-branch studio access{suffix}'
            if is_unlimited
            else f'{units_num or 0} cross-branch sessions included{suffix}'
        )
    elif etype == 'CLASS_SESSION':
        label = (
            f'Unlimited group classes{suffix}'
            if is_unlimited
            else f'{units_num or 0} group classes included{suffix}'
        )
    elif etype == 'PERSONAL_TRAINING_SESSION':
        label = (
            f'Unlimited personal training sessions{suffix}'
            if is_unlimited
            else f'{units_num or 0} personal training sessions included{suffix}'
        )
    elif etype == 'ASSESSMENT':
        label = (
            f'Unlimited fitness assessments{suffix}'
            if is_unlimited
            else f'{units_num or 1} fitness assessment included{suffix}'
        )
    elif etype == 'OPEN_ACCESS':
        label = (
            f'Unlimited gym floor access{suffix}'
            if is_unlimited
            else f'Gym floor access ({units_num or 0} visits){suffix}'
        )
    elif etype == 'CREDIT_WALLET':
        label = f'{units_num or 0} booking credits included{suffix}'
    else:
        custom_name = _clean_text(cfg.get('label') or cfg.get('name'))
        label = custom_name or f'Included studio service{suffix}'

    return {
        'entitlement_type': etype,
        'allocated_units': units_num,
        'is_unlimited': is_unlimited,
        'validity_days': validity_days,
        'configuration': cfg,
        'label': label,
    }


def resolve_active_price(
    ver,
    *,
    branch=None,
    db_alias: str = 'default',
    as_of=None,
) -> Optional[Dict[str, Any]]:
    """
    Resolves active PackagePrice deterministically: branch-specific price first,
    then organization-default (branch=None). Respects effective_from / effective_until.
    """
    if ver is None or not hasattr(ver, 'prices'):
        return None
    now = as_of or timezone.now()
    qs = ver.prices.all()
    if hasattr(qs, 'using'):
        qs = qs.using(db_alias)
    active_prices = list(qs.filter(status='ACTIVE'))

    valid_prices = []
    for p in active_prices:
        eff_from = getattr(p, 'effective_from', None)
        eff_until = getattr(p, 'effective_until', None)
        if eff_from and eff_from > now:
            continue
        if eff_until and eff_until < now:
            continue
        valid_prices.append(p)

    if not valid_prices:
        return None

    branch_id = getattr(branch, 'id', None)
    selected = None
    price_source = 'organization_default'

    if branch_id:
        branch_matches = [p for p in valid_prices if getattr(p, 'branch_id', None) == branch_id]
        if branch_matches:
            branch_matches.sort(
                key=lambda p: (getattr(p, 'effective_from', now), getattr(p, 'created_at', now)),
                reverse=True,
            )
            selected = branch_matches[0]
            price_source = 'branch'

    if selected is None:
        org_matches = [p for p in valid_prices if getattr(p, 'branch_id', None) is None]
        if not org_matches:
            return None
        org_matches.sort(
            key=lambda p: (getattr(p, 'effective_from', now), getattr(p, 'created_at', now)),
            reverse=True,
        )
        selected = org_matches[0]

    total_p = getattr(selected, 'total_price', None)
    if total_p is None:
        total_p = getattr(selected, 'base_price', 0)
    return {
        'price_id': str(getattr(selected, 'id', '')),
        'base_price': float(getattr(selected, 'base_price', total_p) or 0),
        'total_price': float(total_p or 0),
        'currency': getattr(selected, 'currency', 'INR') or 'INR',
        'price_source': price_source,
    }


def resolve_package_version_entitlements(
    pkg,
    ver,
    *,
    organization_id=None,
    branch=None,
    version_source: str = 'recommended_package_version',
    db_alias: str = 'default',
    as_of=None,
) -> Dict[str, Any]:
    """
    Shared entitlement, capacity, and pricing resolver for an exact Package + PackageVersion.
    Enforces cross-tenant safety and never invents unlimited or credit-redemption capacity.
    """
    if pkg is not None and organization_id is not None:
        if getattr(pkg, 'organization_id', None) and pkg.organization_id != organization_id:
            return {
                'package_id': None,
                'package_name': '',
                'package_version_id': None,
                'version_source': 'tenant_mismatch_blocked',
                'duration_label': '',
                'total_days': 0,
                'validity_days': 0,
                'entitlements': [],
                'verified_benefits': [],
                'perks_config': {},
                'access_type': 'NONE',
                'has_unlimited_access': False,
                'has_coaching': False,
                'has_classes': False,
                'has_assessments': False,
                'has_open_access': False,
                'has_cross_branch': False,
                'has_nutrition_service': False,
                'capacity_by_type': {},
                'credit_wallet': None,
                'price': None,
            }

    if pkg is None or ver is None:
        return {
            'package_id': str(pkg.id) if pkg else None,
            'package_name': getattr(pkg, 'name', '') if pkg else '',
            'package_version_id': None,
            'version_source': version_source,
            'duration_label': '',
            'total_days': 0,
            'validity_days': 0,
            'entitlements': [],
            'verified_benefits': [],
            'perks_config': {},
            'access_type': 'NONE',
            'has_unlimited_access': False,
            'has_coaching': False,
            'has_classes': False,
            'has_assessments': False,
            'has_open_access': False,
            'has_cross_branch': False,
            'has_nutrition_service': False,
            'capacity_by_type': {},
            'credit_wallet': None,
            'price': None,
        }

    ents_qs = ver.entitlement_definitions.all()
    if hasattr(ents_qs, 'using'):
        ents_qs = ents_qs.using(db_alias)
    active_ents = list(ents_qs.filter(status='ACTIVE').order_by('entitlement_type'))

    entitlement_items = [_format_entitlement_benefit(e) for e in active_ents]
    verified_benefits = [item['label'] for item in entitlement_items]

    capacity_by_type: Dict[str, Dict[str, Any]] = {}
    for item in entitlement_items:
        et = item['entitlement_type']
        prev = capacity_by_type.get(et)
        if prev is None:
            capacity_by_type[et] = {
                'units': item['allocated_units'] or 0,
                'is_unlimited': item['is_unlimited'],
                'validity_days': item['validity_days'],
                'configuration': item.get('configuration') or {},
            }
        else:
            prev['is_unlimited'] = prev['is_unlimited'] or item['is_unlimited']
            if item['allocated_units'] is not None:
                prev['units'] = (prev['units'] or 0) + item['allocated_units']

    perks = dict(getattr(ver, 'perks_config', None) or {})
    guest_passes = perks.get('guest_passes')
    if isinstance(guest_passes, int) and guest_passes > 0:
        verified_benefits.append(f'{guest_passes} guest pass{"es" if guest_passes != 1 else ""} included')

    assessment_credits = perks.get('assessment_credits')
    has_assessment_ent = 'ASSESSMENT' in capacity_by_type
    if not has_assessment_ent and isinstance(assessment_credits, int) and assessment_credits > 0:
        verified_benefits.append(
            f'{assessment_credits} fitness assessment{"s" if assessment_credits != 1 else ""} included'
        )
        has_assessment_ent = True

    program = getattr(pkg, 'program', None)
    credit_wallet = None
    if 'CREDIT_WALLET' in capacity_by_type:
        cw_entry = capacity_by_type['CREDIT_WALLET']
        wallet_units = float(cw_entry.get('units') or 0)
        cw_cfg = cw_entry.get('configuration') or {}
        explicit_rule = (
            cw_cfg.get('credits_per_session')
            or cw_cfg.get('credits_per_booking')
            or cw_cfg.get('redemption_credits_per_session')
            or perks.get('credits_per_session')
        )
        if explicit_rule is None and cw_cfg.get('redemption_verified') and program:
            explicit_rule = getattr(program, 'credits', None)
        per_booking = float(explicit_rule) if explicit_rule and float(explicit_rule) > 0 else None
        est_sessions = int(wallet_units // per_booking) if per_booking else None
        credit_wallet = {
            'credits': wallet_units,
            'credits_per_booking': per_booking,
            'estimated_sessions': est_sessions,
            'has_verified_redemption_rule': per_booking is not None,
        }

    etypes = set(capacity_by_type.keys())
    access_etypes = {'OPEN_ACCESS', 'HOME_BRANCH_SESSION', 'CROSS_BRANCH_SESSION', 'CLASS_SESSION'}
    has_unlimited_access = any(
        capacity_by_type[et]['is_unlimited'] for et in etypes & access_etypes
    )
    if has_unlimited_access:
        access_type = 'UNLIMITED'
    elif credit_wallet is not None and not (etypes & (access_etypes | {'PERSONAL_TRAINING_SESSION'})):
        access_type = 'CREDIT_WALLET'
    elif etypes & (access_etypes | {'PERSONAL_TRAINING_SESSION'}):
        access_type = 'FIXED_SESSIONS'
    else:
        access_type = 'NONE'

    total_days = int(getattr(ver, 'total_days', None) or 0)
    validity_days = int(getattr(ver, 'validity_days', None) or total_days or 0)
    duration_val = getattr(ver, 'duration_value', None)
    duration_unit = (getattr(ver, 'duration_unit', '') or '').lower()
    duration_label = f'{duration_val} {duration_unit}(s)' if duration_val and duration_unit else ''

    price_info = resolve_active_price(ver, branch=branch, db_alias=db_alias, as_of=as_of)

    return {
        'package_id': str(pkg.id),
        'package_name': getattr(ver, 'name_snapshot', None) or pkg.name,
        'package_version_id': str(ver.id),
        'version_source': version_source,
        'duration_label': duration_label,
        'total_days': total_days,
        'validity_days': validity_days,
        'entitlements': entitlement_items,
        'verified_benefits': verified_benefits,
        'perks_config': perks,
        'access_type': access_type,
        'has_unlimited_access': has_unlimited_access,
        'has_coaching': 'PERSONAL_TRAINING_SESSION' in etypes,
        'has_classes': bool(etypes & {'CLASS_SESSION', 'HOME_BRANCH_SESSION', 'CROSS_BRANCH_SESSION'}),
        'has_assessments': has_assessment_ent,
        'has_open_access': 'OPEN_ACCESS' in etypes,
        'has_cross_branch': 'CROSS_BRANCH_SESSION' in etypes,
        'has_nutrition_service': bool(perks.get('include_nutrition_coaching')),
        'capacity_by_type': capacity_by_type,
        'credit_wallet': credit_wallet,
        'price': price_info,
    }


def resolve_package_entitlements(
    assessment,
    *,
    db_alias: str = 'default',
) -> Dict[str, Any]:
    """
    Resolves verified membership benefits for an assessment using recommended_package_version
    as authoritative (with explicit active-version fallback when version is unset).
    """
    pkg = getattr(assessment, 'recommended_package', None)
    ver = getattr(assessment, 'recommended_package_version', None)
    version_source = 'none'

    if ver is not None:
        pkg = pkg or getattr(ver, 'package', None)
        version_source = 'recommended_package_version'
    elif pkg is not None:
        ver = pkg.get_active_version() if hasattr(pkg, 'get_active_version') else None
        if ver is not None:
            version_source = 'active_version_fallback'

    return resolve_package_version_entitlements(
        pkg,
        ver,
        organization_id=getattr(assessment, 'organization_id', None),
        branch=getattr(assessment, 'branch', None),
        version_source=version_source,
        db_alias=db_alias,
    )
