"""
Centralized, Dynamic RBAC Sensitive-Field & Phone Number Privacy Utilities.

Enforces server-side visibility of sensitive fields (starting with phone numbers)
using the Tenant RBAC Permission Matrix (RolePermissionSetItem) rather than
hardcoded role names.

Rules:
  - Platform Super Admin (is_superuser or platform SUPER_ADMIN): Allowed.
  - Self-access (user viewing their own profile when target_user_id matches): Allowed.
  - All tenant roles (including ORG_ADMIN, BRANCH_MANAGER, SALES_REP, FRONT_DESK,
    TRAINER, custom roles): Evaluated dynamically against live Tenant DB
    RolePermissionSetItem(granted=True) for 'core.privacy.view_phone_number'.
  - Fail-closed: Missing request, unauthenticated user, or lookup errors mask data.
"""

import logging
import re
from typing import Any, Dict, Optional, Set

logger = logging.getLogger(__name__)

PERM_VIEW_PHONE_NUMBER = 'core.privacy.view_phone_number'
PERM_VIEW_EMAIL = 'core.privacy.view_email'

# Extensible sensitive-field registry: map logical sensitive field keys to
# canonical Permission Matrix codes. New sensitive fields (e.g. email, address)
# can be added here without rebuilding authorization logic.
SENSITIVE_FIELD_PERMISSIONS: Dict[str, str] = {
    'phone_number': PERM_VIEW_PHONE_NUMBER,
    'email': PERM_VIEW_EMAIL,
}

SENSITIVE_PERMISSION_CODES: frozenset = frozenset(SENSITIVE_FIELD_PERMISSIONS.values())

MASKED_PHONE_PLACEHOLDER = 'Phone number hidden'
_PHONE_FIELD_KEYWORDS = ('phone', 'mobile', 'whatsapp', 'contact_num', 'tel')


def get_user_role_codes(request, user=None) -> Set[str]:
    """Return active role codes for a tenant user (retained for existing callers)."""
    if not user:
        if not request or not hasattr(request, 'user') or not getattr(request.user, 'is_authenticated', False):
            return set()
        user = request.user
    role_codes = getattr(user, '_role_codes', None)
    if role_codes is not None:
        return set(role_codes)
    try:
        from .models_rbac import RoleAssignment

        alias = _resolve_db_alias(request, user)
        role_codes = set(
            RoleAssignment.objects.using(alias)
            .filter(user=user, is_active=True)
            .values_list('role__code', flat=True)
        )
    except Exception as exc:
        logger.warning('get_user_role_codes failed for user=%s: %s', getattr(user, 'id', None), exc)
        role_codes = set()
    return role_codes


# Roles permitted to accept/record CASH payments. Cash is admin-only (hard block)
# per business decision 2026-12-15 — sales reps / trainers must hand cash to an admin.
CASH_ACCEPT_ROLE_CODES: frozenset = frozenset({'ORG_ADMIN', 'SUPER_ADMIN', 'TENANT_ADMIN'})
# Only these roles may give a complimentary (free) membership (a priced pack discounted to zero).
COMP_ACCEPT_ROLE_CODES: frozenset = frozenset({'ORG_ADMIN', 'SUPER_ADMIN', 'TENANT_ADMIN'})


# Human-friendly labels for staff roles, shown on payment cards etc.
ROLE_DISPLAY_LABELS: Dict[str, str] = {
    'SUPER_ADMIN': 'Super Admin',
    'TENANT_ADMIN': 'Admin',
    'ORG_ADMIN': 'Admin',
    'FINANCE_ADMIN': 'Finance',
    'BRANCH_MANAGER': 'Branch Manager',
    'SALES_MANAGER': 'Sales Manager',
    'SALES_REP': 'Sales',
    'FRONT_DESK': 'Front Desk',
    'HYBRID_TRAINERS': 'Trainer',
    'TRAINER': 'Trainer',
}
# Priority order when a user holds several roles (highest authority first).
_ROLE_PRIORITY = [
    'SUPER_ADMIN', 'TENANT_ADMIN', 'ORG_ADMIN', 'FINANCE_ADMIN',
    'BRANCH_MANAGER', 'SALES_MANAGER', 'SALES_REP', 'FRONT_DESK',
    'HYBRID_TRAINERS', 'TRAINER',
]


def primary_role_label(role_codes) -> str:
    """Pick the highest-authority role and return its human label."""
    codes = set(role_codes or [])
    for code in _ROLE_PRIORITY:
        if code in codes:
            return ROLE_DISPLAY_LABELS[code]
    # Fall back to any remaining code, title-cased
    for code in codes:
        return ROLE_DISPLAY_LABELS.get(code, str(code).replace('_', ' ').title())
    return ''


def actor_display_name(actor) -> str:
    """Best available human name for a staff user."""
    if actor is None:
        return ''
    name = (getattr(actor, 'display_name', None)
            or f"{getattr(actor, 'first_name', '') or ''} {getattr(actor, 'last_name', '') or ''}".strip()
            or getattr(actor, 'email', '') or '')
    return name


def build_recorded_by_metadata(actor, alias=None) -> Dict[str, str]:
    """Return metadata identifying who recorded a payment (name + role).

    Safe/no-op ({}) when actor is missing. Used to stamp payment_transactions
    so the UI can show the real person instead of a generic 'Staff'.
    """
    if actor is None:
        return {}
    md: Dict[str, str] = {
        'recorded_by_id': str(getattr(actor, 'id', '') or ''),
        'recorded_by_name': actor_display_name(actor),
        'recorded_by_email': getattr(actor, 'email', '') or '',
    }
    try:
        from .models_rbac import RoleAssignment
        a = alias or getattr(actor, '_db_alias', None) or 'default'
        codes = list(
            RoleAssignment.objects.using(a)
            .filter(user=actor, is_active=True)
            .values_list('role__code', flat=True)
        )
        label = primary_role_label(codes)
        if label:
            md['recorded_by_role'] = label
    except Exception as exc:  # never block a payment over a label lookup
        logger.warning('build_recorded_by_metadata role lookup failed for actor=%s: %s',
                       getattr(actor, 'id', None), exc)
    return md


def is_cash_payment(provider=None, payment_method=None) -> bool:
    """True when either provider or method denotes a cash payment."""
    return str(provider or '').strip().upper() == 'CASH' or str(payment_method or '').strip().upper() == 'CASH'


def assert_can_accept_cash(request, provider=None, payment_method=None, user=None) -> None:
    """Hard-block: only org admins (or platform super admins) may record CASH.

    No-op for non-cash payments. Raises DRF PermissionDenied otherwise.
    """
    if not is_cash_payment(provider, payment_method):
        return
    actor = user or getattr(request, 'user', None)
    if getattr(actor, 'is_superuser', False):
        return
    roles = get_user_role_codes(request, user=actor)
    if roles & CASH_ACCEPT_ROLE_CODES:
        return
    from rest_framework.exceptions import PermissionDenied
    logger.warning(
        'Cash payment blocked for non-admin user=%s roles=%s',
        getattr(actor, 'id', None), sorted(roles),
    )
    raise PermissionDenied(
        'Cash payments can only be recorded by an admin. Please ask an admin to record this cash payment.'
    )


def assert_can_give_complimentary(user, subtotal, total, request=None, db_alias=None) -> None:
    """Hard-block: only admins may give a complimentary (free) membership.

    A "complimentary" order is a priced pack (subtotal > 0) whose total has been discounted
    all the way to zero. No-op for normal paid orders, and for genuinely free (zero-price)
    packages. Raises DRF PermissionDenied for non-admin staff.
    """
    from decimal import Decimal
    try:
        sub = Decimal(str(subtotal or 0))
        tot = Decimal(str(total or 0))
    except Exception:
        return
    if sub <= 0 or tot > 0:
        return  # normal paid order, or a genuinely free (0-price) package — not a comp
    if user is None:
        return  # system / member-app context (staff flows always pass the actor)
    if getattr(user, 'is_superuser', False):
        return
    roles = set()
    try:
        if request is not None:
            roles = get_user_role_codes(request, user=user)
    except Exception:
        roles = set()
    if not roles:
        try:
            from .models_rbac import RoleAssignment
            a = db_alias or _resolve_db_alias(request=request, user=user)
            roles = set(
                RoleAssignment.objects.using(a)
                .filter(user=user, is_active=True)
                .values_list('role__code', flat=True)
            )
        except Exception:
            roles = set()
    if roles & COMP_ACCEPT_ROLE_CODES:
        return
    from rest_framework.exceptions import PermissionDenied
    logger.warning(
        'Complimentary (free) order blocked for non-admin user=%s roles=%s',
        getattr(user, 'id', None), sorted(roles),
    )
    raise PermissionDenied(
        'Complimentary (free) memberships can only be given by an admin. Please ask an admin to approve this.'
    )


def _resolve_db_alias(request=None, user=None, db_alias: Optional[str] = None) -> str:
    if db_alias:
        return db_alias
    if user is not None:
        user_alias = getattr(user, '_db_alias', None)
        if user_alias:
            return user_alias
    if request is not None:
        req_alias = getattr(request, '_tenant_db_alias', None)
        if req_alias:
            return req_alias
    try:
        from config.routers import get_tenant_db_alias

        router_alias = get_tenant_db_alias()
        if router_alias:
            return router_alias
    except Exception as exc:
        logger.debug('_resolve_db_alias router fallback failed: %s', exc)
    if user is not None and getattr(user, '_state', None) and getattr(user._state, 'db', None):
        return user._state.db
    return 'default'


def is_platform_super_admin(user) -> bool:
    """
    True ONLY for platform-level Super Admins / Django superusers.
    Tenant roles (including ORG_ADMIN) are NOT bypassed here so their permissions
    remain dynamically configurable in the Permission Matrix.
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if getattr(user, 'is_superuser', False):
        return True
    auth_type = getattr(user, '_auth_type', None)
    if auth_type == 'platform':
        role_codes = {str(r).upper() for r in (getattr(user, '_role_codes', None) or set())}
        if role_codes & {'SUPER_ADMIN', 'PLATFORM_SUPERADMIN'}:
            return True
    return False


def can_view_sensitive_field(
    request,
    field_key: str,
    target_user_id: Optional[Any] = None,
    user=None,
    db_alias: Optional[str] = None,
) -> bool:
    """
    Dynamically evaluate whether the requesting user is authorized to view a
    sensitive field (e.g. 'phone_number') based on live Tenant RBAC grants.
    Fails closed on any missing context or error.
    """
    resolved_user = user or (getattr(request, 'user', None) if request is not None else None)
    if not resolved_user or not getattr(resolved_user, 'is_authenticated', False):
        return False

    if is_platform_super_admin(resolved_user):
        return True

    # Users viewing their own personal profile may see their own phone number.
    if target_user_id is not None:
        req_uid = getattr(resolved_user, 'id', None)
        if req_uid is not None and str(target_user_id) == str(req_uid):
            return True

    perm_code = SENSITIVE_FIELD_PERMISSIONS.get(field_key)
    if not perm_code:
        return False

    user_id = getattr(resolved_user, 'id', None)
    if not user_id:
        return False

    alias = _resolve_db_alias(request, resolved_user, db_alias=db_alias)
    cache_key = (str(user_id), alias, perm_code)

    if request is not None:
        cache = getattr(request, '_sensitive_field_perm_cache', None)
        if cache is None:
            cache = {}
            setattr(request, '_sensitive_field_perm_cache', cache)
        if cache_key in cache:
            return cache[cache_key]

    allowed = _evaluate_sensitive_permission_in_db(user_id=user_id, perm_code=perm_code, db_alias=alias)

    if request is not None and hasattr(request, '_sensitive_field_perm_cache'):
        request._sensitive_field_perm_cache[cache_key] = allowed

    return allowed


def _evaluate_sensitive_permission_in_db(user_id: Any, perm_code: str, db_alias: str) -> bool:
    """Query live Tenant DB RoleAssignments and RolePermissionSetItems."""
    try:
        from django.db.models import Q
        from .models_rbac import Permission, RoleAssignment, RolePermissionSetItem

        active_assignments = list(
            RoleAssignment.objects.using(db_alias)
            .filter(user_id=user_id, is_active=True, role__is_active=True)
            .select_related('role')
        )
        if not active_assignments:
            return False

        role_ids = [ra.role_id for ra in active_assignments]

        # Authoritative check against live Permission Matrix entries.
        perm_exists = Permission.objects.using(db_alias).filter(
            Q(permission_code__iexact=perm_code) | Q(code__iexact=perm_code),
            is_active=True,
        ).exists()

        if perm_exists:
            return RolePermissionSetItem.objects.using(db_alias).filter(
                permission_set__role_id__in=role_ids,
                permission_set__is_active=True,
                granted=True,
            ).filter(
                Q(permission__permission_code__iexact=perm_code)
                | Q(permission__code__iexact=perm_code)
            ).exists()

        # Transition safety ONLY before the new permission catalog row has been
        # synced into an existing tenant DB: allow ORG_ADMIN until catalog sync runs.
        role_codes = {(ra.role.code or '').upper() for ra in active_assignments if ra.role}
        return bool(role_codes & {'ORG_ADMIN', 'TENANT_ADMIN', 'TENANT_OWNER'})
    except Exception as exc:
        logger.warning(
            'Sensitive permission check failed (fail-closed) user=%s perm=%s db=%s: %s',
            user_id,
            perm_code,
            db_alias,
            exc,
        )
        return False


def can_view_phone_number(
    request,
    target_user_id: Optional[Any] = None,
    user=None,
    db_alias: Optional[str] = None,
) -> bool:
    """Return True if the requester holds permission to view full phone numbers."""
    return can_view_sensitive_field(
        request=request,
        field_key='phone_number',
        target_user_id=target_user_id,
        user=user,
        db_alias=db_alias,
    )


def is_masked_phone(value: Optional[str]) -> bool:
    """Detect whether a phone string is already masked so updates never overwrite real data."""
    if not value:
        return False
    val = str(value).strip()
    if not val:
        return False
    return (
        '***' in val
        or 'XXXXX' in val.upper()
        or val.lower() == MASKED_PHONE_PLACEHOLDER.lower()
    )


def is_masked_email(value):
    """Detect whether an email string is already masked so updates never overwrite real data."""
    if not value:
        return False
    val = str(value).strip()
    if not val:
        return False
    return ('***' in val) or ('•' in val) or (val.lower() == 'email hidden')


def mask_phone_number(raw_phone: Optional[str]) -> str:
    """
    Format a phone number using the standard privacy mask: ******7890.
    Falls back to 'Phone number hidden' if fewer than 4 digits are present.
    Idempotent if called on an already-masked value.
    """
    if not raw_phone:
        return ''
    raw_str = str(raw_phone).strip()
    if not raw_str:
        return ''
    if is_masked_phone(raw_str):
        return raw_str
    clean_digits = re.sub(r'[^\d]', '', raw_str)
    if len(clean_digits) >= 4:
        return f'******{clean_digits[-4:]}'
    return MASKED_PHONE_PLACEHOLDER


def mask_phone_if_restricted(
    request,
    raw_phone: Optional[str],
    target_user_id: Optional[Any] = None,
    user=None,
    db_alias: Optional[str] = None,
) -> str:
    """
    Return the full phone number if the requesting user holds dynamic RBAC
    permission 'core.privacy.view_phone_number'; otherwise return ******7890.
    """
    if not raw_phone:
        return ''
    raw_str = str(raw_phone).strip()
    if not raw_str:
        return ''
    if can_view_phone_number(
        request=request,
        target_user_id=target_user_id,
        user=user,
        db_alias=db_alias,
    ):
        return raw_str
    return mask_phone_number(raw_str)


MASKED_EMAIL_PLACEHOLDER = 'Email hidden'


def mask_email_address(raw_email: Optional[str]) -> str:
    """Partially mask an email, e.g. john.doe@gmail.com -> j***@g***.com."""
    val = str(raw_email or '').strip()
    if not val:
        return ''
    if '@' not in val:
        return MASKED_EMAIL_PLACEHOLDER
    local, _, domain = val.partition('@')
    local_masked = (local[0] + '***') if local else '***'
    if '.' in domain:
        dname, _, dtld = domain.rpartition('.')
        domain_masked = ((dname[0] if dname else '') + '***.' + dtld)
    else:
        domain_masked = (domain[0] if domain else '') + '***'
    return local_masked + '@' + domain_masked


def can_view_email(request, target_user_id=None, user=None, db_alias=None) -> bool:
    return can_view_sensitive_field(request, 'email', target_user_id=target_user_id, user=user, db_alias=db_alias)


def mask_email_if_restricted(request, raw_email, target_user_id=None, user=None, db_alias=None) -> str:
    """Full email if the user holds 'core.privacy.view_email'; otherwise partially masked."""
    if not raw_email:
        return ''
    raw_str = str(raw_email).strip()
    if not raw_str:
        return ''
    if can_view_email(request=request, target_user_id=target_user_id, user=user, db_alias=db_alias):
        return raw_str
    return mask_email_address(raw_str)


def mask_communication_identifier(request, channel: Optional[str], value: Optional[str]) -> str:
    """Mask phone-based communication identifiers (WhatsApp/SMS/Voice) while leaving emails intact."""
    if not value:
        return ''
    val_str = str(value).strip()
    if not val_str:
        return ''
    ch = (channel or '').upper()
    if ch == 'EMAIL' or ('@' in val_str and not re.fullmatch(r'[\d\s+\-()]+', val_str)):
        return val_str
    return mask_phone_if_restricted(request, val_str)


def _is_phone_field_name(key: Any) -> bool:
    key_lower = str(key or '').lower()
    return any(tok in key_lower for tok in _PHONE_FIELD_KEYWORDS)


def sanitize_meta_field_data(request, field_data: Any) -> Any:
    """
    Scrub phone values inside Meta Lead Ads field_data JSON when caller lacks
    phone visibility permission. Supports both list[{name, values}] and dict forms.
    """
    if not field_data or can_view_phone_number(request):
        return field_data

    if isinstance(field_data, list):
        sanitized = []
        for entry in field_data:
            if isinstance(entry, dict) and _is_phone_field_name(entry.get('name')):
                copied = dict(entry)
                vals = copied.get('values')
                if isinstance(vals, list):
                    copied['values'] = [mask_phone_number(v) for v in vals]
                elif vals is not None:
                    copied['values'] = mask_phone_number(vals)
                if 'value' in copied and copied['value'] is not None:
                    copied['value'] = mask_phone_number(copied['value'])
                sanitized.append(copied)
            else:
                sanitized.append(entry)
        return sanitized

    if isinstance(field_data, dict):
        sanitized_dict = {}
        for k, v in field_data.items():
            if _is_phone_field_name(k):
                if isinstance(v, list):
                    sanitized_dict[k] = [mask_phone_number(item) for item in v]
                else:
                    sanitized_dict[k] = mask_phone_number(v)
            else:
                sanitized_dict[k] = v
        return sanitized_dict

    return field_data
