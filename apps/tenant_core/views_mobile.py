"""
apps/tenant_core/views_mobile.py — Dedicated Mobile Consumer / Member API Layer for SWEAT

Provides secure, member-scoped REST API endpoints tailored for the SWEAT Mobile App:
1. Authentication & Profile:
   - POST /api/v1/mobile/auth/register/
   - POST /api/v1/mobile/auth/login/
   - GET  /api/v1/mobile/auth/me/
   - PATCH /api/v1/mobile/auth/me/
2. Studio Catalog & Schedule:
   - GET  /api/v1/mobile/branches/
   - GET  /api/v1/mobile/classes/
   - GET  /api/v1/mobile/trainers/
   - GET  /api/v1/mobile/schedule/
3. Bookings & Free Trial:
   - POST /api/v1/mobile/bookings/claim-free-trial/
   - POST /api/v1/mobile/bookings/book/
   - GET  /api/v1/mobile/bookings/my-bookings/
   - POST /api/v1/mobile/bookings/<id>/cancel/
   - GET  /api/v1/mobile/bookings/<id>/qr-pass/
4. Memberships, Packs & Credits:
   - GET  /api/v1/mobile/packages/
   - GET  /api/v1/mobile/my-credits/
   - POST /api/v1/mobile/coupons/validate/
   - POST /api/v1/mobile/checkout/create-order/
   - POST /api/v1/mobile/checkout/verify/
5. Onboarding & Health:
   - GET  /api/v1/mobile/onboarding/survey/
   - POST /api/v1/mobile/onboarding/submit/
"""

import sys
import re
import hmac
import hashlib
import base64
import json
import uuid
import logging
from decimal import Decimal
from datetime import date, datetime, timedelta

from django.conf import settings
from django.db import transaction, models
from django.utils import timezone
from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser

from config.routers import set_tenant_db_alias, get_tenant_db_alias
from apps.master.models_tenant import Tenant
from apps.master.services_auth_directory import sync_tenant_user_identity
from apps.authentication.views import _build_tenant_token, _register_and_resolve_tenant

from .models_org import Organization, Branch
from .models_users import TenantUser
from .models_rbac import Role, RoleAssignment
from .models_workforce import UserProfile, TrainerProfile
from .models_classes import ClassTemplate, ClassOccurrence, ClassPrice, PackageClassAccessRule, ClassCategory
from .models_bookings import Booking, BookingCancellation
from .models_catalog import Package, PackageVersion, PackagePrice, PackageEntitlementDefinition
from .models_memberships import Membership, MembershipEntitlement
from .models_commerce import Order, OrderItem, PaymentTransaction
from .models_discounts import DiscountCode, DiscountRedemption
from .models_crm import IntakeForm, IntakeQuestion, IntakeSubmission, TrialBooking, Lead, LeadSource, LeadConversion
from .services_bookings import BookingWaitlistAttendanceService, ParqRequiredValidationError
from .services_memberships import MembershipLifecycleService
from .permissions import RequireActiveTenantAndOrg, TenantRBACPermission
from .services_discounts import DiscountCouponEngineService
from .services_crm import CRMLeadService
from .views_members import format_program_package_name

logger = logging.getLogger(__name__)


def _primary_entitlements(entitlements):
    """For the session/credit headline: de-duplicate rows to one per type (migration
    created duplicates) and return the member's PRIMARY allowance only -- credit wallet
    for credit/Elite members, else home sessions -- EXCLUDING cross-branch/passport,
    which is shown separately. Mirrors what the CRM/web displays (it never sums rows)."""
    PASSPORT = {'CROSS_BRANCH', 'CROSS_BRANCH_SESSION'}
    CREDIT = {'CREDIT_WALLET'}
    by_type = {}
    for e in entitlements:
        k = getattr(e, 'entitlement_type', None)
        cur = by_type.get(k)
        if cur is None or float(getattr(e, 'consumed_units', 0) or 0) > float(getattr(cur, 'consumed_units', 0) or 0):
            by_type[k] = e
    credit = [v for k, v in by_type.items() if k in CREDIT]
    if credit:
        return credit
    return [v for k, v in by_type.items() if k not in PASSPORT and k not in CREDIT]


def _int_if_whole(v):
    v = round(float(v or 0), 2)
    return int(v) if v == int(v) else v


# --- Over-allocated mega-pack restriction (Bootcamp) --------------------------------------
# Business rule: when staff sell a Bootcamp membership with an unusually large base-session
# allowance (over-allocated at the counter), the member must NOT be able to prolong it --
# Extend (while active) and post-expiry Reactivation are blocked, and once it expires the pack
# is hidden from the app entirely. The threshold is measured on BASE/home sessions ONLY:
# passport (cross-branch) is a cap WITHIN the base, not additive (a 144 + 29-passport pack
# still counts as 144). Program list and threshold are overridable via settings.
MEGAPACK_EXTENSION_BLOCK_MSG = (
    "Validity extension is not available for this package. You may activate your next available package or purchase a new package to continue your Sweat journey."
)


def _is_megapack_restricted(program, home_allocated_units):
    """True for an over-allocated pack on a restricted program (default: Bootcamp, strictly >144 base)."""
    from django.conf import settings as _dj
    if not program:
        return False
    thr = int(getattr(_dj, 'MEGAPACK_SESSION_THRESHOLD', 144) or 144)
    tokens = [str(t).upper() for t in getattr(_dj, 'MEGAPACK_RESTRICTED_PROGRAMS', ['BOOTCAMP'])]
    pname = (getattr(program, 'name', '') or '').upper()
    pcode = (getattr(program, 'code', '') or '').upper()
    if not any(tok in pname or tok in pcode for tok in tokens):
        return False
    try:
        home = float(home_allocated_units or 0)
    except (TypeError, ValueError):
        home = 0.0
    return home > thr


_APP_TRIAL_DISABLED_CACHE = {}


def _app_trial_disabled_program_ids(alias, organization_id=None):
    """Program ids whose FREE TRIAL is hidden/blocked in the MEMBER APP ONLY. CRM / front-desk can
    still book a trial for these programs (class trial_capacity is left unchanged). Matched by program
    name (case-insensitive); overridable via settings.APP_TRIAL_DISABLED_PROGRAMS. Default: Recovery.
    Cached per db-alias for 60s."""
    import time as _t
    from django.conf import settings as _dj
    names = getattr(_dj, 'APP_TRIAL_DISABLED_PROGRAMS', ['SWEAT RECOVERY'])
    if not names:
        return set()
    hit = _APP_TRIAL_DISABLED_CACHE.get(alias)
    if hit and _t.monotonic() - hit[0] < 60:
        return set(hit[1])
    from .models_catalog import Program as _P
    from django.db.models import Q as _Q
    q = _Q()
    for nm in names:
        q |= _Q(name__iexact=str(nm).strip())
    pids = set(_P.objects.using(alias).filter(q).values_list('id', flat=True))
    _APP_TRIAL_DISABLED_CACHE[alias] = (_t.monotonic(), frozenset(pids))
    return pids


def _membership_is_megapack_restricted(membership, alias):
    """Resolve the restriction for a Membership (queries its entitlements, de-duped by type
    like _primary_entitlements so migration duplicates are not double-counted)."""
    if not membership:
        return False
    program = membership.program or (membership.package.program if getattr(membership, 'package', None) else None)
    if not program:
        return False
    from .models_memberships import MembershipEntitlement
    ents = list(MembershipEntitlement.objects.using(alias).filter(membership=membership))
    primary = _primary_entitlements(ents)
    home = sum(float(getattr(e, 'allocated_units', 0) or 0) for e in primary)
    return _is_megapack_restricted(program, home)


def _passport_summary(entitlements):
    """Passport (cross-branch) allowance of one membership: allocated / used / remaining.
    Migration duplicates are collapsed to one row (the most-consumed), like _primary_entitlements."""
    rows = [e for e in entitlements
            if getattr(e, 'entitlement_type', None) in ('CROSS_BRANCH', 'CROSS_BRANCH_SESSION')
            and getattr(e, 'status', 'ACTIVE') != 'INACTIVE']
    if not rows:
        return {'enabled': False, 'is_unlimited': False, 'allocated': 0, 'used': 0, 'remaining': 0}
    e = max(rows, key=lambda r: float(r.consumed_units or 0))
    if e.is_unlimited:
        return {'enabled': True, 'is_unlimited': True, 'allocated': 'Unlimited', 'used': _int_if_whole(e.consumed_units), 'remaining': 'Unlimited'}
    alloc = float(e.allocated_units or 0)
    used = float(e.consumed_units or 0)
    return {'enabled': True, 'is_unlimited': False, 'allocated': _int_if_whole(alloc), 'used': _int_if_whole(used), 'remaining': _int_if_whole(max(0.0, alloc - used))}


def _resolve_package_price_totals(price_obj):
    """Return (base_ex_tax, tax_pct, tax_amount, total_price, prices_include_tax) as Decimals."""
    from decimal import Decimal

    tax_pct = (
        Decimal(str(price_obj.tax_percent))
        if getattr(price_obj, 'tax_percent', None) is not None
        else Decimal('18.00')
    )
    raw_base = Decimal(str(getattr(price_obj, 'base_price', '0.00') or '0.00'))
    prices_include_tax = bool(getattr(price_obj, 'prices_include_tax', False))
    if prices_include_tax:
        total_price = raw_base.quantize(Decimal('0.01'))
        if tax_pct > Decimal('0.00'):
            tax_amount = (total_price * (tax_pct / (Decimal('100.00') + tax_pct))).quantize(Decimal('0.01'))
            base_ex = (total_price - tax_amount).quantize(Decimal('0.01'))
        else:
            tax_amount = Decimal('0.00')
            base_ex = total_price
    else:
        base_ex = raw_base.quantize(Decimal('0.01'))
        tax_amount = (base_ex * (tax_pct / Decimal('100.00'))).quantize(Decimal('0.01'))
        total_price = (base_ex + tax_amount).quantize(Decimal('0.01'))
    return base_ex, tax_pct, tax_amount, total_price, prices_include_tax


def _resolve_or_create_checkout_parq(
    request_data: dict,
    user,
    profile,
    org=None,
    branch=None,
    fallback_form=None,
    db_alias: str = 'default',
) -> tuple:
    """
    Resolves or creates an IntakeSubmission during checkout/renew/upgrade flows.
    Returns (parq_submission_id: Optional[str], parq_decision: str).
    Only acts when explicitly requested or when existing submissions exist for REUSE.
    """
    from .models_crm import IntakeForm, IntakeSubmission, IntakeAnswer
    from .services_storage import save_compressed_signature

    raw_decision = request_data.get('parq_decision')
    submission_id = request_data.get('existing_submission_id') or request_data.get('parq_submission_id')
    answers = request_data.get('answers')
    sig_data = request_data.get('signature_data')

    if not raw_decision and not submission_id and not answers and not sig_data:
        return None, ''

    parq_decision = str(raw_decision or 'REUSE').upper().strip()

    if parq_decision == 'REUSE':
        if submission_id:
            sub = IntakeSubmission.objects.using(db_alias).filter(id=submission_id, user_profile=profile).first()
            if sub:
                return str(sub.id), 'REUSE'
        prior_sub = IntakeSubmission.objects.using(db_alias).filter(
            user_profile=profile, status='COMPLETED'
        ).order_by('-submitted_at').first()
        if prior_sub:
            return str(prior_sub.id), 'REUSE'
        return None, 'REUSE'

    if parq_decision in ['EDIT', 'NEW'] or (answers or sig_data):
        form = fallback_form
        if not form and org:
            form = IntakeForm.objects.using(db_alias).filter(
                organization=org, status='ACTIVE', form_type__in=['PAR_Q', 'PARQ']
            ).order_by('-version_number').first()
        if not form:
            form = IntakeForm.objects.using(db_alias).filter(
                status='ACTIVE', form_type__in=['PAR_Q', 'PARQ']
            ).order_by('-version_number').first()

        if form and (answers or sig_data):
            stored_sig = save_compressed_signature(sig_data, tenant_slug=db_alias) if sig_data else ''
            now = timezone.now()
            new_sub = IntakeSubmission.objects.using(db_alias).create(
                intake_form=form,
                user_profile=profile,
                submitted_by_user=user,
                agreement_accepted=True,
                agreement_accepted_at=now,
                signature_data=stored_sig,
                signature_date=now if sig_data else None,
                signer_identity=f"{getattr(user, 'first_name', '')} {getattr(user, 'last_name', '')}".strip() or user.email,
                metadata={
                    'channel': 'MEMBER_PORTAL',
                    'is_cleared': True,
                    'is_edit': (parq_decision == 'EDIT'),
                    'submission_type': 'REVISION' if parq_decision == 'EDIT' else 'NEW_ASSESSMENT',
                    'parq_decision': parq_decision,
                    'signed_at': now.isoformat(),
                },
                status='COMPLETED',
                submitted_at=now,
            )
            # Store answers if provided
            if isinstance(answers, list):
                for ans_item in answers:
                    if isinstance(ans_item, dict):
                        q_id = ans_item.get('question_id')
                        q_val = ans_item.get('value', ans_item.get('answer'))
                        q_obj = form.questions.using(db_alias).filter(id=q_id).first() if q_id else None
                        if q_obj:
                            ans_rec = IntakeAnswer(submission=new_sub, question=q_obj)
                            if isinstance(q_val, bool):
                                ans_rec.boolean_value = q_val
                            elif isinstance(q_val, (int, float)):
                                ans_rec.numeric_value = q_val
                            else:
                                ans_rec.text_value = str(q_val) if q_val is not None else ''
                            ans_rec.save(using=db_alias)
            return str(new_sub.id), parq_decision

    return None, parq_decision


def _attach_parq_submission_to_membership(membership, profile, order, parq_sub_id, db_alias: str = 'default'):
    """Atomically links an IntakeSubmission to membership and marks PAR-Q completed."""
    if not parq_sub_id or not membership:
        return
    from .models_crm import IntakeSubmission
    sub = IntakeSubmission.objects.using(db_alias).filter(id=parq_sub_id, user_profile=profile).first()
    if not sub:
        sub = IntakeSubmission.objects.using(db_alias).filter(id=parq_sub_id).first()
    if sub:
        update_sub_fields = []
        if not sub.order_id and order:
            sub.order = order
            update_sub_fields.append('order')
        if not sub.membership_id:
            sub.membership = membership
            update_sub_fields.append('membership')
        if not sub.user_profile_id and profile:
            sub.user_profile = profile
            update_sub_fields.append('user_profile')
        if update_sub_fields:
            sub.save(using=db_alias, update_fields=update_sub_fields)

        membership.parq_status = 'COMPLETED'
        membership.parq_submission = sub
        membership.parq_completed_at = sub.submitted_at or timezone.now()
        membership.save(using=db_alias, update_fields=['parq_status', 'parq_submission', 'parq_completed_at'])


def _evaluate_reward_points_redemption(points_to_redeem, net_before_points, profile, org, db_alias: str = 'default'):
    """
    Validates and calculates reward coin discount.
    Returns (points_redeemed: Decimal, reward_discount: Decimal, calc_metadata: dict).
    """
    from decimal import Decimal
    from rest_framework.exceptions import ValidationError
    from .services_rewards import ReferralRewardService

    if not points_to_redeem:
        return Decimal('0.00'), Decimal('0.00'), {}

    try:
        requested_pts = Decimal(str(points_to_redeem))
    except Exception:
        raise ValidationError({'detail': 'Invalid points_to_redeem value. Must be a numeric amount.'})

    if requested_pts <= Decimal('0.00'):
        return Decimal('0.00'), Decimal('0.00'), {}

    calc = ReferralRewardService.calculate_max_redeemable_points(
        order_amount=net_before_points,
        user_profile=profile,
        organization=org,
        db_alias=db_alias,
    )

    if not calc.get('is_enabled', True):
        raise ValidationError({
            'detail': 'Reward coins are not available right now. Please continue without coins.',
            'code': 'REWARDS_DISABLED',
        })

    if requested_pts > calc['max_redeemable_points']:
        raise ValidationError({
            'detail': f"Maximum {calc['max_redemption_percent']}% of the order amount can be paid with coins. "
                      f"Max allowed coins: {calc['max_redeemable_points']}. Requested: {requested_pts}."
        })

    if requested_pts > calc['available_points']:
        raise ValidationError({
            'detail': f"Insufficient coins. Available: {calc['available_points']}, Requested: {requested_pts}."
        })

    points_redeemed = requested_pts
    reward_discount = min(
        (requested_pts * calc['point_value_rupees']).quantize(Decimal('0.01')),
        calc['max_discount_allowed']
    )
    return points_redeemed, reward_discount, calc


def _push_qr_to_studio_terminals(
    pass_id: str,
    display_name: str,
    qr_token: str,
    branch=None,
    category_code: str = '',
    db_alias: str = None,
):
    """Delegate QR push to the shared tenant access-control helper."""
    from .services_access_control import push_qr_to_studio_terminals

    push_qr_to_studio_terminals(
        pass_id=pass_id,
        display_name=display_name,
        qr_token=qr_token,
        branch=branch,
        category_code=category_code,
        db_alias=db_alias,
    )


def _resolve_mobile_tenant_and_db(request):
    """
    Resolves the tenant and registers/returns the active tenant DB alias.
    Defaults to 'sweat' if not explicitly provided via X-Tenant-Slug header or params.
    Fails closed (returns None, None) if an explicit tenant slug is supplied but does not exist or is inactive.
    """
    explicit_slug = (
        (request.headers.get('X-Tenant-Slug') if hasattr(request, 'headers') else None)
        or request.META.get('HTTP_X_TENANT_SLUG')
        or (getattr(request, 'query_params', None) or getattr(request, 'GET', {})).get('tenant')
        or (request.data.get('tenant_slug') if hasattr(request, 'data') and isinstance(request.data, dict) else None)
    )

    if explicit_slug:
        clean_slug = str(explicit_slug).strip().lower()
        if clean_slug in ('sweat-demo', 'sweat_demo', 'sweat-staging', 'sweat-dev'):
            clean_slug = 'sweat'
        tenant = Tenant.objects.using('default').filter(slug=clean_slug, status='ACTIVE').first()
        if not tenant:
            logger.warning("Rejecting invalid or inactive explicit mobile tenant slug: '%s'", clean_slug)
            return None, None
    else:
        tenant = None
        if getattr(request, 'user', None) and request.user.is_authenticated:
            org = getattr(request.user, 'organization', None)
            if org and hasattr(org, 'tenant') and getattr(org.tenant, 'status', None) == 'ACTIVE':
                tenant = org.tenant
        if not tenant:
            tenant = Tenant.objects.using('default').filter(slug='sweat', status='ACTIVE').first()
        if not tenant and 'test' in sys.argv:
            tenant = Tenant.objects.using('default').filter(status='ACTIVE').first()

    if not tenant:
        return None, None

    active_alias = get_tenant_db_alias()
    if active_alias and tenant:
        return active_alias, tenant

    # Check authenticated user's state db
    if getattr(request, 'user', None) and request.user.is_authenticated:
        user_db = getattr(getattr(request.user, '_state', None), 'db', None)
        if user_db:
            set_tenant_db_alias(user_db)
            return user_db, tenant

    alias = _register_and_resolve_tenant(tenant)
    set_tenant_db_alias(alias)
    return alias, tenant


def _get_or_create_user_profile(user, alias, branch=None):
    """Ensure a UserProfile exists for the given user in the tenant database."""
    profile = UserProfile.objects.using(alias).filter(user=user).first()
    if not profile:
        profile = UserProfile.objects.using(alias).create(
            user=user,
            member_number=None,
            first_name_snapshot=user.first_name,
            last_name_snapshot=user.last_name,
            preferred_branch=branch or user.home_branch,
            member_status='ACTIVE',
            member_type='TRIAL',
            acquisition_source='MOBILE_APP',
        )

    # SELF-HEAL user_type: a user with an ACTIVE membership must be MEMBER (never stuck as LEAD).
    # Some membership-creation paths (CRM / legacy sync) do not flip user_type, which left genuine
    # members seeing the trial flow and unable to book in the app. Promote here so it cannot recur.
    # Promote-only (LEAD/other -> MEMBER); never demotes.
    try:
        if getattr(user, 'user_type', None) != 'MEMBER':
            from .models_memberships import Membership
            if Membership.objects.using(alias).filter(user_profile=profile, status='ACTIVE').exists():
                user.user_type = 'MEMBER'
                user.save(using=alias, update_fields=['user_type'])
    except Exception:
        pass
    return profile


# ============================================================================
# 1. Mobile Authentication & Profile Views
# ============================================================================

class MobileRegisterView(APIView):
    """
    POST /api/v1/mobile/auth/register/
    Registers a new member with Name, Email, Phone, Password, and Studio Branch.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        data = request.data
        email = (data.get('email') or '').strip().lower()
        password = data.get('password')
        first_name = (data.get('first_name') or '').strip()
        last_name = (data.get('last_name') or '').strip()
        phone = (data.get('phone') or '').strip()
        branch_id = data.get('branch_id')

        # If email is missing but phone is supplied, generate internal email
        if not email and phone:
            clean_digits = re.sub(r'\D', '', phone)[-10:]
            email = f"user_{clean_digits}@sweat.internal"

        if not email or not first_name:
            return Response(
                {'detail': 'First name and either email or phone number are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Ensure a secure password exists even if omitted from simple lead registration
        if not password or len(password) < 8:
            password = f"Sweat@{uuid.uuid4().hex[:8]}" 

        alias, tenant = _resolve_mobile_tenant_and_db(request)
        if not alias or not tenant:
            return Response(
                {'detail': 'Organization not found or inactive. Please specify a valid organization.', 'code': 'TENANT_NOT_FOUND'},
                status=status.HTTP_404_NOT_FOUND,
            )

        with transaction.atomic(using=alias):
            # 1. Check duplicate user by email or phone
            dup_q = models.Q(email__iexact=email)
            if phone:
                dup_q = dup_q | models.Q(phone=phone)
            if TenantUser.objects.using(alias).filter(dup_q).exists():
                return Response(
                    {'detail': 'An account with this email address or phone number already exists.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # 2. Resolve organization and branch
            org = Organization.objects.using(alias).filter(status='ACTIVE').first()
            if not org:
                return Response({'detail': 'Studio organization configuration not found.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

            branch = None
            if branch_id:
                branch = Branch.objects.using(alias).filter(id=branch_id, status='ACTIVE').first()
            if not branch:
                branch = Branch.objects.using(alias).filter(status='ACTIVE').first()

            # 3. Create TenantUser
            base_username = email.split('@')[0]
            username = base_username
            idx = 1
            while TenantUser.objects.using(alias).filter(username__iexact=username).exists():
                username = f"{base_username}_{idx}"
                idx += 1

            user = TenantUser(
                organization=org,
                username=username,
                email=email,
                phone=phone,
                first_name=first_name,
                last_name=last_name,
                display_name=f"{first_name} {last_name}".strip(),
                home_branch=branch,
                # FIX [MOBILE-USER-TYPE]: Create mobile registrants as LEAD, not MEMBER.
                # user_type='MEMBER' was set before any program purchase, which made every
                # mobile sign-up immediately a full member. The CRM Lead created below
                # (source=MOBILE_APP) is the correct representation. user_type is promoted
                # to 'MEMBER' only by LeadConversionService.execute_conversion() after payment.
                user_type='LEAD',
                status='ACTIVE',
                is_login_allowed=True,
            )
            user.set_password(password)
            user.save(using=alias)

            # 4. Assign LEAD Role (FIX [MOBILE-ROLE]: was incorrectly assigning MEMBER role
            # before any program purchase. MEMBER role is granted by LeadConversionService
            # after payment. Mobile sign-ups are leads until they buy a program.)
            lead_role = Role.objects.using(alias).filter(code='LEAD').first()
            if lead_role:
                RoleAssignment.objects.using(alias).get_or_create(
                    user=user,
                    role=lead_role,
                    defaults={'branch': branch, 'is_active': True},
                )

            # 5. Create UserProfile
            profile = _get_or_create_user_profile(user, alias, branch=branch)

            # 6. Synchronize directory identity in master database
            try:
                sync_tenant_user_identity(user, tenant_id=tenant.id, db=alias)
            except Exception as e:
                logger.warning("Could not sync directory identity for %s: %s", email, e)

            # 6b. Automatically create or link CRM Lead record with source 'MOBILE_APP'
            try:
                lead_source, _ = LeadSource.objects.using(alias).get_or_create(
                    organization=org,
                    code='MOBILE_APP',
                    defaults={'name': 'Mobile App', 'source_type': 'MOBILE_APP', 'status': 'ACTIVE'}
                )

                from .services_crm import leads_matching_contact
                lead = leads_matching_contact(Lead.objects.using(alias), phone, email).order_by('-created_at').first()

                # Extract all lead form fields from intake
                extra_lead_data = {}
                if data.get('gender'):
                    extra_lead_data['gender'] = data.get('gender')
                if data.get('date_of_birth') or data.get('birthday'):
                    extra_lead_data['date_of_birth'] = data.get('date_of_birth') or data.get('birthday')
                if data.get('fitness_goal') or data.get('goal'):
                    extra_lead_data['fitness_goal'] = data.get('fitness_goal') or data.get('goal')
                if data.get('area') or data.get('location'):
                    extra_lead_data['area'] = data.get('area') or data.get('location')
                if data.get('country'):
                    extra_lead_data['country'] = data.get('country')
                if data.get('interested_program_id') or data.get('program_id'):
                    from .models_catalog import Program
                    p_id = data.get('interested_program_id') or data.get('program_id')
                    prog_obj = Program.objects.using(alias).filter(id=p_id).first()
                    if prog_obj:
                        extra_lead_data['interested_program'] = prog_obj

                if not lead:
                    CRMLeadService.create_lead(
                        organization=org,
                        first_name=first_name,
                        last_name=last_name or '',
                        phone=phone or '',
                        email=email,
                        branch=branch,
                        lead_source=lead_source,
                        assigned_sales_user=None,
                        actor_user=None,
                        extra_fields=extra_lead_data,
                        db_alias=alias,
                    )
                else:
                    lead.latest_touch_source = 'MOBILE_APP'
                    lead.save(using=alias, update_fields=['latest_touch_source'])
            except Exception as crm_err:
                logger.warning("Could not auto-create CRM lead for mobile user %s: %s", email, crm_err)

            # 7. Generate JWT access & refresh tokens
            tokens = _build_tenant_token(user, tenant, alias)

        return Response({
            'access': str(tokens.access_token),
            'refresh': str(tokens),
            'user': {
                'id': str(user.id),
                'email': user.email,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'phone': user.phone or '',
                'role': 'member',
                'role_code': 'MEMBER',
                'member_number': profile.member_number or '',
                'home_branch': {
                    'id': str(branch.id) if branch else None,
                    'name': branch.name if branch else 'SWEAT Studio',
                } if branch else None,
            },
            'message': 'Account created successfully! Welcome to SWEAT.',
        }, status=status.HTTP_201_CREATED)


class MobileLoginView(APIView):
    """
    POST /api/v1/mobile/auth/login/
    Member login with Email or Phone and Password.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        data = request.data
        identifier = (data.get('email') or data.get('identifier') or data.get('phone') or '').strip().lower()
        password = data.get('password')

        if not identifier or not password:
            return Response(
                {'detail': 'Email or phone number and password are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        alias, tenant = _resolve_mobile_tenant_and_db(request)
        if not alias or not tenant:
            return Response(
                {
                    'detail': 'Organization not found or inactive. Please specify a valid organization.',
                    'code': 'TENANT_NOT_FOUND',
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # Lookup user by email, username, or phone (prioritize active login-allowed account)
        user = (
            TenantUser.objects.using(alias)
            .filter(
                models.Q(email__iexact=identifier)
                | models.Q(username__iexact=identifier)
                | models.Q(phone=identifier)
            )
            .order_by(
                models.Case(
                    models.When(status='ACTIVE', is_login_allowed=True, then=0),
                    default=1,
                ),
                models.F('last_login_at').desc(nulls_last=True),
                '-created_at',
            )
            .select_related('home_branch')
            .first()
        )

        if not user or not user.check_password(password):
            return Response(
                {'detail': 'Invalid email/phone or password.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if user.status != 'ACTIVE' or not user.is_login_allowed:
            return Response(
                {'detail': 'Your account is currently inactive. Please contact SWEAT support.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Ensure UserProfile exists
        profile = _get_or_create_user_profile(user, alias)

        # Update last login
        user.last_login_at = timezone.now()
        user.save(using=alias, update_fields=['last_login_at'])

        # Generate tokens
        tokens = _build_tenant_token(user, tenant, alias)

        return Response({
            'access': str(tokens.access_token),
            'refresh': str(tokens),
            'user': {
                'id': str(user.id),
                'email': user.email,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'phone': user.phone or '',
                'role': 'member',
                'role_code': 'MEMBER',
                'member_number': profile.member_number or '',
                'avatar_url': user.avatar_url or '',
                'home_branch': {
                    'id': str(user.home_branch.id) if user.home_branch else None,
                    'name': user.home_branch.name if user.home_branch else 'SWEAT Studio',
                } if user.home_branch else None,
            },
        }, status=status.HTTP_200_OK)




def _process_social_login(request, email, first_name, last_name, avatar_url, provider, phone='', branch_id=None):
    """
    Common handler for verified social login payloads (Google / Facebook).
    Creates or looks up the TenantUser, associates UserProfile,
    automatically creates/links a Lead in CRM (status: NEW_LEAD),
    and returns standard JWT access/refresh tokens.
    """
    alias, tenant = _resolve_mobile_tenant_and_db(request)
    if not alias or not tenant:
        return Response(
            {
                'detail': 'Organization not found or inactive. Please specify a valid organization.',
                'code': 'TENANT_NOT_FOUND',
            },
            status=status.HTTP_404_NOT_FOUND,
        )

    with transaction.atomic(using=alias):
        # 1. Lookup existing user by email
        user = TenantUser.objects.using(alias).filter(email__iexact=email).first()
        is_new_user = False

        org = Organization.objects.using(alias).filter(status='ACTIVE').first()
        if not org:
            return Response(
                {'detail': 'Studio organization configuration not found.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        branch = None
        if branch_id and isinstance(branch_id, str):
            try:
                uuid.UUID(str(branch_id).strip())
                branch = Branch.objects.using(alias).filter(id=branch_id, status='ACTIVE').first()
            except (ValueError, TypeError):
                branch = None
        if not branch:
            branch = Branch.objects.using(alias).filter(status='ACTIVE').first()

        clean_phone = (phone or '').strip()

        if not user:
            is_new_user = True
            base_username = email.split('@')[0] if '@' in email else f"{provider.lower()}_user"
            username = base_username
            idx = 1
            while TenantUser.objects.using(alias).filter(username__iexact=username).exists():
                username = f"{base_username}_{idx}"
                idx += 1

            user = TenantUser(
                organization=org,
                username=username,
                email=email,
                phone=clean_phone,
                first_name=first_name,
                last_name=last_name or '',
                display_name=f"{first_name} {last_name}".strip(),
                avatar_url=avatar_url or '',
                home_branch=branch,
                user_type='MEMBER',
                status='ACTIVE',
                is_login_allowed=True,
            )
            user.set_password(str(uuid.uuid4()))
            user.save(using=alias)

            # Assign MEMBER Role
            member_role = Role.objects.using(alias).filter(code='MEMBER').first()
            if not member_role:
                member_role = Role.objects.using(alias).create(
                    organization=org,
                    code='MEMBER',
                    name='Studio Member',
                    scope='BRANCH',
                    is_system=True,
                    is_active=True,
                )

            RoleAssignment.objects.using(alias).create(
                user=user,
                role=member_role,
                branch=branch,
                is_active=True,
            )

            try:
                sync_tenant_user_identity(user, tenant_id=tenant.id, db=alias)
            except Exception as e:
                logger.warning("Could not sync directory identity for %s: %s", email, e)
        else:
            # Update user profile details if blank
            updated_user_fields = []
            if avatar_url and not user.avatar_url:
                user.avatar_url = avatar_url
                updated_user_fields.append('avatar_url')
            if first_name and not user.first_name:
                user.first_name = first_name
                updated_user_fields.append('first_name')
            if last_name and not user.last_name:
                user.last_name = last_name
                updated_user_fields.append('last_name')
            if clean_phone and not user.phone:
                user.phone = clean_phone
                updated_user_fields.append('phone')
            if updated_user_fields:
                user.save(using=alias, update_fields=updated_user_fields)

        # 2. Ensure UserProfile exists (member_type='TRIAL' until package purchase)
        profile = _get_or_create_user_profile(user, alias, branch=branch)

        # 3. Automatically create or link CRM Lead record in CRM & Sales -> Leads
        try:
            source_code = 'GOOGLE' if provider.upper() == 'GOOGLE' else ('META' if provider.upper() == 'FACEBOOK' else 'MOBILE_APP')
            lead_source = LeadSource.objects.using(alias).filter(organization=org, code=source_code).first()
            if not lead_source:
                lead_source, _ = LeadSource.objects.using(alias).get_or_create(
                    organization=org,
                    code='MOBILE_APP',
                    defaults={'name': 'Mobile App', 'source_type': 'MOBILE_APP', 'status': 'ACTIVE'}
                )

            lead = Lead.objects.using(alias).filter(
                models.Q(email_normalized__iexact=email) |
                (models.Q(phone_normalized=user.phone) if user.phone else models.Q(pk=None))
            ).first()

            lead_phone = clean_phone or user.phone or ''

            if not lead:
                extra_lead = {
                    'first_touch_source': f"{provider.title()} Sign-In (App)",
                    'latest_touch_source': f"MOBILE_{provider.upper()}",
                    'campaign_reference': f"{provider.title()} Mobile OAuth",
                }
                lead = CRMLeadService.create_lead(
                    organization=org,
                    first_name=first_name,
                    last_name=last_name or '',
                    phone=lead_phone,
                    email=email,
                    branch=branch or user.home_branch,
                    lead_source=lead_source,
                    assigned_sales_user=None,  # Runs Round-Robin auto-assignment
                    actor_user=None,
                    extra_fields=extra_lead,
                    db_alias=alias,
                )
            else:
                lead.latest_touch_source = f"MOBILE_{provider.upper()}"
                update_fields = ['latest_touch_source']
                if not lead.branch and (branch or user.home_branch):
                    lead.branch = branch or user.home_branch
                    update_fields.append('branch')
                if lead_phone and not lead.phone_normalized:
                    lead.phone_normalized = lead_phone
                    update_fields.append('phone_normalized')
                lead.save(using=alias, update_fields=update_fields)
        except Exception as crm_err:
            logger.warning("Could not auto-create CRM lead for %s %s: %s", provider, email, crm_err)

        user.last_login_at = timezone.now()
        user.save(using=alias, update_fields=['last_login_at'])

        # 4. Generate JWT tokens
        tokens = _build_tenant_token(user, tenant, alias)

        home_branch_info = {
            'id': str(user.home_branch.id),
            'name': user.home_branch.name,
        } if user.home_branch else None

        # Check if user has an active membership and whether trial is already used
        has_active_membership = Membership.objects.using(alias).filter(
            user_profile=profile, status='ACTIVE', end_date__gte=timezone.now().date()
        ).exists()
        # One-free-trial-total (app): the member may book a single trial across ALL programs,
        # so once any trial has been used, no further trial is offered in any program.
        from .services_bookings import trialed_program_ids, trial_enabled_program_ids
        _trialed_pids = trialed_program_ids(alias, user_profile=profile, email=email, phone=user.phone)
        _trial_programs = trial_enabled_program_ids(alias, user.organization_id) - _app_trial_disabled_program_ids(alias)
        from .services_bookings import member_program_ids
        can_book_any_trial = (not _trialed_pids) and bool(_trial_programs - member_program_ids(alias, profile))

        return Response({
            'access': str(tokens.access_token),
            'refresh': str(tokens),
            'user': {
                'id': str(user.id),
                'email': user.email,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'phone': user.phone or '',
                'role': 'member' if has_active_membership else 'lead',
                'role_code': 'MEMBER' if has_active_membership else 'LEAD',
                'user_type': 'MEMBER' if has_active_membership else 'LEAD',
                'is_member': has_active_membership,
                'member_number': profile.member_number or '',
                'avatar_url': user.avatar_url or '',
                'home_branch': home_branch_info,
            },
            'is_new_user': is_new_user,
            'is_member': has_active_membership,
            'can_book_trial': can_book_any_trial,
            'redirect_destination': 'MEMBER_PORTAL' if has_active_membership else 'TRIAL_ONBOARDING',
            'message': f'Logged in successfully via {provider.title()}.',
        }, status=status.HTTP_200_OK if not is_new_user else status.HTTP_201_CREATED)


class MobileGoogleAuthView(APIView):
    """
    POST /api/v1/mobile/auth/google/
    Authenticate or Register mobile user via Google OAuth ID token.
    Automatically captures new users as CRM Leads (NEW_LEAD, MOBILE_APP).
    """
    permission_classes = [AllowAny]

    def post(self, request):
        data = request.data or {}
        token = data.get('id_token') or data.get('token') or data.get('access_token')
        if not token:
            return Response(
                {'detail': 'Google id_token is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        google_user_info = None

        # 1. Try google-auth verification
        try:
            from google.oauth2 import id_token as google_id_token
            from google.auth.transport import requests as google_requests
            client_id = getattr(settings, 'GOOGLE_OAUTH_CLIENT_ID', None)
            google_user_info = google_id_token.verify_oauth2_token(
                token,
                google_requests.Request(),
                audience=client_id if client_id else None
            )
        except Exception as e_verify:
            logger.info("google_id_token verification exception (%s), trying Google tokeninfo endpoint...", e_verify)
            # Fallback to Google tokeninfo API endpoint
            try:
                import requests as http_req
                resp = http_req.get(
                    'https://oauth2.googleapis.com/tokeninfo',
                    params={'id_token': token},
                    timeout=10
                )
                if resp.status_code == 200:
                    google_user_info = resp.json()
            except Exception as e_net:
                logger.warning("Google tokeninfo fallback failed: %s", e_net)

        if not google_user_info or not google_user_info.get('email'):
            return Response(
                {'detail': 'Invalid or expired Google token.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        email = google_user_info.get('email').strip().lower()
        first_name = (google_user_info.get('given_name') or google_user_info.get('name') or email.split('@')[0]).strip()
        last_name = (google_user_info.get('family_name') or '').strip()
        picture = google_user_info.get('picture') or ''

        phone = data.get('phone') or data.get('contactNumber') or ''
        branch_id = data.get('branch_id') or data.get('branch') or None

        return _process_social_login(
            request=request,
            email=email,
            first_name=first_name,
            last_name=last_name,
            avatar_url=picture,
            provider='GOOGLE',
            phone=phone,
            branch_id=branch_id,
        )


class MobileFacebookAuthView(APIView):
    """
    POST /api/v1/mobile/auth/facebook/
    Authenticate or Register mobile user via Facebook Graph API access token.
    Automatically captures new users as CRM Leads (NEW_LEAD, MOBILE_APP).
    """
    permission_classes = [AllowAny]

    def post(self, request):
        data = request.data or {}
        access_token = data.get('access_token') or data.get('token')
        if not access_token:
            return Response(
                {'detail': 'Facebook access_token is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        fb_user_info = None
        try:
            import requests as http_req
            fb_resp = http_req.get(
                'https://graph.facebook.com/me',
                params={
                    'fields': 'id,name,first_name,last_name,email,picture.type(large)',
                    'access_token': access_token,
                },
                timeout=10
            )
            if fb_resp.status_code == 200:
                fb_user_info = fb_resp.json()
            else:
                logger.warning("Facebook Graph API returned %s: %s", fb_resp.status_code, fb_resp.text)
        except Exception as e:
            logger.warning("Facebook Graph API request failed: %s", e)

        if not fb_user_info or not fb_user_info.get('id'):
            return Response(
                {'detail': 'Invalid or expired Facebook access token.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        fb_id = fb_user_info['id']
        email = (fb_user_info.get('email') or f"fb_{fb_id}@facebook.user").strip().lower()
        first_name = (fb_user_info.get('first_name') or fb_user_info.get('name') or 'Facebook User').strip()
        last_name = (fb_user_info.get('last_name') or '').strip()
        picture = ''
        if isinstance(fb_user_info.get('picture'), dict):
            picture = fb_user_info['picture'].get('data', {}).get('url', '')

        phone = data.get('phone') or data.get('contactNumber') or ''
        branch_id = data.get('branch_id') or data.get('branch') or None

        return _process_social_login(
            request=request,
            email=email,
            first_name=first_name,
            last_name=last_name,
            avatar_url=picture,
            provider='FACEBOOK',
            phone=phone,
            branch_id=branch_id,
        )


class MobileMeView(APIView):
    """
    GET, PATCH /api/v1/mobile/auth/me/
    Fetch and update authenticated member profile, home branch, and active credits.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        # Resolve active membership and session units
        _me_now = timezone.now().date()  # running-first-fix
        active_membership = (
            Membership.objects.using(alias)
            .filter(user_profile=profile, status='ACTIVE', end_date__gte=_me_now)
            .filter(models.Q(start_date__lte=_me_now) | models.Q(start_date__isnull=True))
            .select_related('package', 'package_version', 'purchase_branch', 'home_branch')
            .order_by('end_date', '-created_at')
            .first()
        ) or (
            Membership.objects.using(alias)
            .filter(user_profile=profile, status='ACTIVE', end_date__gte=_me_now)
            .select_related('package', 'package__program', 'program', 'package_version', 'purchase_branch', 'home_branch')
            .order_by('start_date', '-created_at')
            .first()
        ) or (
            Membership.objects.using(alias)
            .filter(user_profile=profile, status='FROZEN', end_date__gte=_me_now)
            .select_related('package', 'package__program', 'program', 'package_version', 'purchase_branch', 'home_branch')
            .order_by('end_date', '-created_at')
            .first()
        )

        from .services_bookings import BookingWaitlistAttendanceService

        membership_data = None
        if active_membership:
            entitlements = _primary_entitlements(active_membership.entitlements.using(alias).filter(status__in=['ACTIVE', 'FROZEN']))
            total_allocated = sum(e.allocated_units for e in entitlements)
            total_consumed = sum(e.consumed_units for e in entitlements)
            total_remaining = max(Decimal('0'), total_allocated - total_consumed)
            days_left = max(0, (active_membership.end_date - timezone.now().date()).days)

            _prog = active_membership.program or (active_membership.package.program if active_membership.package else None)
            _prog_name = _prog.name if _prog else ''
            _pkg_name = active_membership.package.name if active_membership.package else ''
            _disp_name = format_program_package_name(_prog_name, _pkg_name)
            _act_is_credit = any(getattr(e, 'entitlement_type', '') == 'CREDIT_WALLET' for e in entitlements)
            _act_perks = BookingWaitlistAttendanceService.get_membership_effective_perks(active_membership, db_alias=alias)
            _act_guest = BookingWaitlistAttendanceService.get_member_guest_pass_summary(active_membership, db_alias=alias)

            membership_data = {
                'membership_id': str(active_membership.id),
                'package_name': _disp_name,
                'raw_package_name': _pkg_name,
                'program_name': _prog_name,
                'display_package_name': _disp_name,
                'status': active_membership.status,
                'is_frozen': active_membership.status == 'FROZEN',
                'is_credit_based': _act_is_credit,
                'allocated_sessions': float(round(total_allocated, 2)),
                'consumed_sessions': float(round(total_consumed, 2)),
                'remaining_sessions': float(round(total_remaining, 2)),
                'start_date': active_membership.start_date.isoformat() if active_membership.start_date else None,
                'end_date': active_membership.end_date.isoformat() if active_membership.end_date else None,
                'days_remaining': days_left,
                'near_expiry': days_left <= 7 or total_remaining <= Decimal('2.0'),
                'perks': _act_perks,
                'guest_passes': _act_guest,
            }

        # All currently-running memberships (so the app can show EVERY active pack, not just the primary)
        active_memberships_list = []
        for _m in (Membership.objects.using(alias)
                   .filter(user_profile=profile, status__in=['ACTIVE', 'FROZEN'], end_date__gte=_me_now)
                   .filter(models.Q(start_date__lte=_me_now) | models.Q(start_date__isnull=True))
                   .select_related('package', 'package__program', 'program', 'package_version', 'home_branch')
                   .order_by('end_date', '-created_at')):
            _ents = _primary_entitlements(_m.entitlements.using(alias).filter(status__in=['ACTIVE', 'FROZEN']))
            _alloc = sum(e.allocated_units for e in _ents)
            _cons = sum(e.consumed_units for e in _ents)
            _rem = max(Decimal('0'), _alloc - _cons)
            _dl = max(0, (_m.end_date - timezone.now().date()).days) if _m.end_date else 0
            _p = _m.program or (_m.package.program if _m.package else None)
            _p_name = _p.name if _p else ''
            _pk_name = _m.package.name if _m.package else ''
            _d_name = format_program_package_name(_p_name, _pk_name)
            _m_is_credit = any(getattr(e, 'entitlement_type', '') == 'CREDIT_WALLET' for e in _ents)
            _m_perks = BookingWaitlistAttendanceService.get_membership_effective_perks(_m, db_alias=alias)
            _m_guest = BookingWaitlistAttendanceService.get_member_guest_pass_summary(_m, db_alias=alias)
            active_memberships_list.append({
                'membership_id': str(_m.id),
                'package_name': _d_name,
                'raw_package_name': _pk_name,
                'program_name': _p_name,
                'display_package_name': _d_name,
                'status': _m.status,
                'is_frozen': _m.status == 'FROZEN',
                'is_credit_based': _m_is_credit,
                'allocated_sessions': float(round(_alloc, 2)),
                'consumed_sessions': float(round(_cons, 2)),
                'remaining_sessions': float(round(_rem, 2)),
                'start_date': _m.start_date.isoformat() if _m.start_date else None,
                'end_date': _m.end_date.isoformat() if _m.end_date else None,
                'days_remaining': _dl,
                'near_expiry': _dl <= 7 or _rem <= Decimal('2.0'),
                'home_branch': _m.home_branch.name if _m.home_branch else None,
                'perks': _m_perks,
                'guest_passes': _m_guest,
            })

        # Upcoming (future-dated) packs: a member may hold a pre-purchased pack that starts
        # later. These are NOT bookable yet (excluded from active_memberships above), but the app
        # should still SHOW them as upcoming. Returned as a separate display-only array.
        future_memberships_list = []
        for _fm in (Membership.objects.using(alias)
                    .filter(user_profile=profile, status='ACTIVE', start_date__gt=_me_now)
                    .select_related('package', 'package__program', 'program', 'home_branch')
                    .order_by('start_date', '-created_at')):
            _fents = _primary_entitlements(_fm.entitlements.using(alias).filter(status__in=['ACTIVE', 'FROZEN']))
            _falloc = sum(e.allocated_units for e in _fents)
            _fcons = sum(e.consumed_units for e in _fents)
            _frem = max(Decimal('0'), _falloc - _fcons)
            _fp = _fm.program or (_fm.package.program if _fm.package else None)
            _fp_name = _fp.name if _fp else ''
            _fpk_name = _fm.package.name if _fm.package else ''
            _fd_name = format_program_package_name(_fp_name, _fpk_name)
            _starts_in = max(0, (_fm.start_date - timezone.now().date()).days) if _fm.start_date else 0
            future_memberships_list.append({
                'membership_id': str(_fm.id),
                'package_name': _fd_name,
                'raw_package_name': _fpk_name,
                'program_name': _fp_name,
                'display_package_name': _fd_name,
                'status': 'UPCOMING',
                'is_bookable': False,
                'allocated_sessions': float(_falloc),
                'consumed_sessions': float(_fcons),
                'remaining_sessions': float(_frem),
                'start_date': _fm.start_date.isoformat() if _fm.start_date else None,
                'end_date': _fm.end_date.isoformat() if _fm.end_date else None,
                'starts_in_days': _starts_in,
                'home_branch': _fm.home_branch.name if _fm.home_branch else None,
            })

        # Per-program trials: "redeemed" only once every trial-enabled program has been tried
        # (so the app keeps offering a free trial while an un-tried program remains).
        from .services_bookings import trialed_program_ids, trial_enabled_program_ids, member_program_ids
        _trialed_pids = trialed_program_ids(alias, user_profile=profile, email=user.email, phone=user.phone)
        _trial_programs = trial_enabled_program_ids(alias, user.organization_id) - _app_trial_disabled_program_ids(alias)
        # A free trial is "redeemed"/unavailable once every trial-enabled program is either already
        # tried OR covered by a membership the person holds (an Elite/credit-wallet pack covers all
        # programs). Without subtracting member_program_ids, an Elite member was wrongly offered a
        # trial instead of booking a session. Mirrors MobileLoginView's can_book_any_trial.
        # One-free-trial-total (app): "redeemed" once any trial has been used, or every
        # trial-enabled program is already covered by a membership the person holds.
        has_trial = bool(_trialed_pids) or not bool(_trial_programs - member_program_ids(alias, profile))
        # Per-program trial status so the app can show which programs still have a free trial.
        from .services_bookings import trial_block_reasons
        from .models_catalog import Program as _Program
        _blocked = trial_block_reasons(alias, user_profile=profile, email=user.email, phone=user.phone)
        _used_any_trial = any(r == 'TRIAL_ALREADY_USED' for r in _blocked.values())
        trial_programs = [
            {'program_id': str(pg.id), 'program_name': pg.name,
             'trial_available': (pg.id not in _blocked) and not _used_any_trial,
             'reason': _blocked.get(pg.id) or ('TRIAL_ALREADY_USED' if _used_any_trial else None)}
            for pg in _Program.objects.using(alias).filter(id__in=_trial_programs).order_by('name')
        ]

        if active_memberships_list:
            total_remaining_credits = round(sum(float(m.get('remaining_sessions', 0.0) or 0.0) for m in active_memberships_list), 2)
        else:
            total_remaining_credits = round(float(membership_data.get('remaining_sessions', 0.0)), 2) if membership_data else 0.0

        guest_passes_summary = {
            'enabled': any((m.get('guest_passes') or {}).get('enabled') for m in active_memberships_list),
            'limit': sum((m.get('guest_passes') or {}).get('limit', 0) for m in active_memberships_list),
            'used': sum((m.get('guest_passes') or {}).get('used', 0) for m in active_memberships_list),
            'remaining': sum((m.get('guest_passes') or {}).get('remaining', 0) for m in active_memberships_list),
        }
        active_branch = (
            (active_membership.home_branch or active_membership.purchase_branch)
            if active_membership else None
        )
        resolved_branch = active_branch or getattr(profile, 'preferred_branch', None) or getattr(user, 'home_branch', None)

        # Passport (cross-branch) sessions aggregated across ALL active memberships. Passport
        # can live on a different pack than the one in `active_membership` (the newest), so it
        # must be summed across every active pack rather than read from a single membership.
        #
        # Elite / credit-wallet memberships grant all-branch access by design: the universal
        # credit wallet spends at any branch, so it IS the member's cross-branch capability. The
        # app gates cross-branch booking on passport_sessions > 0, so an Elite member's remaining
        # credits are counted here too — otherwise an Elite member (who can book anywhere) would
        # be wrongly told to buy a passport at a non-home branch.
        from .models_memberships import MembershipEntitlement as _MEnt
        _today_me = timezone.now().date()
        _passport_remaining = Decimal('0')
        _passport_unlimited = False
        for _pe in _MEnt.objects.using(alias).filter(
            membership__user_profile=profile,
            membership__status='ACTIVE',
            membership__end_date__gte=_today_me,
            status='ACTIVE',
            entitlement_type__in=['CROSS_BRANCH', 'CROSS_BRANCH_SESSION', 'CREDIT_WALLET'],
        ):
            if getattr(_pe, 'is_unlimited', False):
                _passport_unlimited = True
            else:
                _passport_remaining += (_pe.remaining_units or Decimal('0'))
        # Keep it numeric and > 0 for unlimited so the app's `passport_sessions > 0` gate passes.
        passport_sessions = 999999 if _passport_unlimited else float(_passport_remaining)
        active_packs_count = Membership.objects.using(alias).filter(
            user_profile=profile, status='ACTIVE', end_date__gte=_today_me
        ).count()

        return Response({
            'user': {
                'id': str(user.id),
                'email': user.email,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'phone': user.phone,
                'role': getattr(user, 'user_type', 'MEMBER').lower(),
                'role_code': getattr(user, 'user_type', 'MEMBER').upper(),
                'user_type': getattr(user, 'user_type', 'MEMBER').upper(),
                'avatar_url': user.avatar_url or '',
                'date_of_birth': user.date_of_birth.isoformat() if user.date_of_birth else None,
                'gender': user.gender or '',
                'home_branch': {
                    'id': str(resolved_branch.id) if resolved_branch else None,
                    'name': resolved_branch.name if resolved_branch else 'SWEAT Studio',
                } if resolved_branch else None,
            },
            'profile': {
                'member_number': profile.member_number,
                'member_status': profile.member_status,
                'member_type': profile.member_type,
                'joining_date': profile.joining_date.isoformat() if profile.joining_date else None,
                'preferred_branch': {
                    'id': str(resolved_branch.id) if resolved_branch else None,
                    'name': resolved_branch.name if resolved_branch else 'SWEAT Studio',
                } if resolved_branch else None,
            },
            'credits': total_remaining_credits,
            'credits_available': total_remaining_credits,
            'active_membership': membership_data,
            'active_memberships': active_memberships_list,
            'future_memberships': future_memberships_list,
            'passport_sessions': passport_sessions,
            'guest_passes': guest_passes_summary,
            'active_packs_count': active_packs_count,
            'free_trial_redeemed': has_trial,
            'trial_programs': trial_programs,
        })

    def patch(self, request):
        user = request.user
        alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)
        data = request.data

        # Update user fields
        if 'first_name' in data:
            user.first_name = data['first_name'].strip()
            profile.first_name_snapshot = user.first_name
        if 'last_name' in data:
            user.last_name = data['last_name'].strip()
            profile.last_name_snapshot = user.last_name
        if 'phone' in data:
            user.phone = data['phone'].strip()
        if 'avatar_url' in data:
            user.avatar_url = data['avatar_url']
        if 'gender' in data:
            user.gender = data['gender']
            profile.gender = data['gender']
        if 'date_of_birth' in data and data['date_of_birth']:
            try:
                user.date_of_birth = datetime.strptime(data['date_of_birth'], '%Y-%m-%d').date()
                profile.date_of_birth = user.date_of_birth
            except ValueError:
                pass

        if 'branch_id' in data:
            branch = Branch.objects.using(alias).filter(id=data['branch_id'], status='ACTIVE').first()
            if branch:
                user.home_branch = branch
                profile.preferred_branch = branch

        user.display_name = f"{user.first_name} {user.last_name}".strip()
        user.save(using=alias)
        profile.save(using=alias)

        hb_data = {
            'id': str(user.home_branch.id) if user.home_branch else (str(profile.preferred_branch.id) if profile.preferred_branch else None),
            'name': user.home_branch.name if user.home_branch else (profile.preferred_branch.name if profile.preferred_branch else 'SWEAT Studio'),
        } if (user.home_branch or profile.preferred_branch) else None

        return Response({
            'detail': 'Profile updated successfully.',
            'id': str(user.id),
            'email': user.email,
            'first_name': user.first_name,
            'last_name': user.last_name,
            'phone': user.phone,
            'avatar_url': user.avatar_url or '',
            'membership_number': profile.member_number,
            'home_branch': hb_data,
            'user': {
                'id': str(user.id),
                'email': user.email,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'phone': user.phone,
                'avatar_url': user.avatar_url or '',
                'home_branch': hb_data,
            },
            'profile': {
                'member_number': profile.member_number,
                'member_status': profile.member_status,
                'member_type': profile.member_type,
                'preferred_branch': hb_data,
            },
        })


# ============================================================================
# 2. Studio Branches, Classes, Trainers & Daily Schedule Views
# ============================================================================

import math

def _calculate_haversine_distance_km(lat1, lon1, lat2, lon2):
    """
    Calculate the great circle distance in kilometers between two points
    on the earth (specified in decimal degrees) using Haversine formula.
    """
    try:
        r = 6371.0  # Earth's radius in kilometers
        phi1 = math.radians(float(lat1))
        phi2 = math.radians(float(lat2))
        delta_phi = math.radians(float(lat2) - float(lat1))
        delta_lambda = math.radians(float(lon2) - float(lon1))

        a = (
            math.sin(delta_phi / 2.0) ** 2
            + math.cos(phi1) * math.cos(phi2) * (math.sin(delta_lambda / 2.0) ** 2)
        )
        c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
        return r * c
    except (ValueError, TypeError):
        return None


def _serialize_branch_dict(b, user_lat=None, user_lng=None):
    """Serialize a branch record with full GPS coordinates, operating hours, and optional distance."""
    b_lat = float(b.latitude) if b.latitude is not None else None
    b_lng = float(b.longitude) if b.longitude is not None else None

    dist_km = None
    dist_m = None
    if user_lat is not None and user_lng is not None and b_lat is not None and b_lng is not None:
        calculated_km = _calculate_haversine_distance_km(user_lat, user_lng, b_lat, b_lng)
        if calculated_km is not None:
            dist_km = round(calculated_km, 2)
            dist_m = int(round(calculated_km * 1000))

    addr = getattr(b, 'address', '') or ''
    addr_l1 = getattr(b, 'address_line_1', '') or getattr(b, 'address_line1', '') or ''
    addr_l2 = getattr(b, 'address_line_2', '') or getattr(b, 'address_line2', '') or ''
    full_address = addr or (f"{addr_l1}, {addr_l2}".strip(', ') if addr_l1 or addr_l2 else '')

    open_time = getattr(b, 'business_open_time', None) or '06:00'
    close_time = getattr(b, 'business_close_time', None) or '22:00'
    if hasattr(b, 'opening_time') and b.opening_time:
        open_time = b.opening_time.strftime('%H:%M')
    if hasattr(b, 'closing_time') and b.closing_time:
        close_time = b.closing_time.strftime('%H:%M')

    loc_name = ''
    loc_code = ''
    if hasattr(b, 'location') and b.location:
        raw_loc = getattr(b.location, 'name', '') or ''
        loc_name = raw_loc.title() if raw_loc else ''
        loc_code = getattr(b.location, 'code', '') or ''

    return {
        'id': str(b.id),
        'name': b.name,
        'code': b.code,
        'location_name': loc_name,
        'location_code': loc_code,
        'address': full_address,
        'address_line1': addr_l1,
        'address_line2': addr_l2,
        'city': getattr(b, 'address_city', None) or getattr(b, 'city', None) or (getattr(b.location, 'city', None) if hasattr(b, 'location') and b.location else 'Mumbai'),
        'postal_code': getattr(b, 'address_postal_code', '') or getattr(b, 'postal_code', '') or (getattr(b.location, 'postal_code', '') if hasattr(b, 'location') and b.location else ''),
        'latitude': b_lat,
        'longitude': b_lng,
        'distance_km': dist_km,
        'distance_meters': dist_m,
        'is_nearest': False,
        'geofence_radius_meters': getattr(b, 'geofence_radius_meters', 200) or 200,
        'geofence_enforcement': getattr(b, 'geofence_enforcement', 'STRICT') or 'STRICT',
        'is_passport_eligible': getattr(b, 'is_passport_eligible', False),
        'phone': getattr(b, 'phone', '') or '',
        'email': getattr(b, 'email', '') or '',
        'opening_time': open_time,
        'closing_time': close_time,
    }


def _get_active_bookable_branches(request, alias):
    """
    Returns active, bookable studio branches scoped to the active organization.
    Filters out dormant/seed branches belonging to inactive or unrelated organizations.
    """
    branches_qs = Branch.objects.using(alias).filter(status='ACTIVE')
    active_org = None
    if request.user and request.user.is_authenticated:
        active_org = getattr(request.user, 'organization', None)
        if not active_org:
            from .models_workforce import UserProfile
            prof = UserProfile.objects.using(alias).filter(user=request.user).first()
            if prof and prof.organization:
                active_org = prof.organization
            elif prof and prof.preferred_branch and prof.preferred_branch.organization:
                active_org = prof.preferred_branch.organization

    if not active_org:
        from .models_classes import ClassOccurrence
        active_org_ids = list(
            ClassOccurrence.objects.using(alias)
            .values_list('branch__organization_id', flat=True)
            .distinct()
        )
        active_org_ids = [oid for oid in active_org_ids if oid]
        if active_org_ids:
            branches_qs = branches_qs.filter(organization_id__in=active_org_ids)
    else:
        branches_qs = branches_qs.filter(organization=active_org)

    return branches_qs.select_related('location').order_by('name')


class MobileBranchesView(APIView):
    """
    GET /api/v1/mobile/branches/
    Lists all active studio branches with GPS coordinates (latitude, longitude, geofence radius).
    Optional query parameters:
      - lat, lng (or latitude, longitude): Calculates distance and sorts branches nearest-first!
    """
    permission_classes = [AllowAny]

    def get(self, request):
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            return Response([], status=status.HTTP_200_OK)

        raw_lat = request.query_params.get('lat') or request.query_params.get('latitude')
        raw_lng = request.query_params.get('lng') or request.query_params.get('lon') or request.query_params.get('longitude')

        user_lat = None
        user_lng = None
        if raw_lat and raw_lng:
            try:
                user_lat = float(raw_lat)
                user_lng = float(raw_lng)
            except (ValueError, TypeError):
                user_lat = None
                user_lng = None

        branches = _get_active_bookable_branches(request, alias)
        results = [
            _serialize_branch_dict(b, user_lat=user_lat, user_lng=user_lng)
            for b in branches
        ]

        if user_lat is not None and user_lng is not None:
            results.sort(key=lambda x: (x['distance_km'] is None, x['distance_km'] if x['distance_km'] is not None else float('inf')))
            if results and results[0]['distance_km'] is not None:
                results[0]['is_nearest'] = True

        return Response(results)


class MobileNearestBranchView(APIView):
    """
    GET /api/v1/mobile/branches/nearest/
    Fetches the single nearest studio branch to the member's current GPS location.
    Required query parameters:
      - lat, lng (or latitude, longitude)
    """
    permission_classes = [AllowAny]

    def get(self, request):
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            return Response({'detail': 'Studio service unavailable.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        raw_lat = request.query_params.get('lat') or request.query_params.get('latitude')
        raw_lng = request.query_params.get('lng') or request.query_params.get('lon') or request.query_params.get('longitude')

        if not raw_lat or not raw_lng:
            return Response(
                {'detail': 'Current GPS coordinates (lat, lng) are required to determine nearest branch.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            user_lat = float(raw_lat)
            user_lng = float(raw_lng)
        except (ValueError, TypeError):
            return Response(
                {'detail': 'Invalid latitude or longitude coordinates provided.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        branches = _get_active_bookable_branches(request, alias)
        results = [
            _serialize_branch_dict(b, user_lat=user_lat, user_lng=user_lng)
            for b in branches
        ]

        results.sort(key=lambda x: (x['distance_km'] is None, x['distance_km'] if x['distance_km'] is not None else float('inf')))

        if not results or results[0]['distance_km'] is None:
            return Response({'detail': 'No active branches found with GPS coordinates.'}, status=status.HTTP_404_NOT_FOUND)

        nearest = results[0]
        nearest['is_nearest'] = True

        return Response({
            'nearest_branch': nearest,
            'member_location': {
                'latitude': user_lat,
                'longitude': user_lng,
            },
            'all_branches_by_distance': results,
        }, status=status.HTTP_200_OK)


class MobileClassesView(APIView):
    """
    GET /api/v1/mobile/classes/
    Lists class catalog with intensity, duration, description, and requirements.
    """
    permission_classes = [AllowAny]

    def get(self, request):
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            return Response([], status=status.HTTP_200_OK)

        classes = (
            ClassTemplate.objects.using(alias)
            .filter(status='ACTIVE')
            .select_related('category')
            .order_by('name')
        )
        results = []
        for c in classes:
            results.append({
                'id': str(c.id),
                'name': c.name,
                'code': c.code,
                'category': c.category.name if c.category else 'Reformer Pilates',
                'description': c.description or '',
                'duration_minutes': c.default_duration_minutes,
                'intensity_level': c.intensity_level if hasattr(c, 'intensity_level') and c.intensity_level else 'Intermediate',
                'default_capacity': c.default_capacity,
                'what_to_bring': 'Grip socks, water bottle, workout towel.',
                'allow_trial': c.allow_trial if hasattr(c, 'allow_trial') else True,
            })
        return Response(results)


class MobileTrainersView(APIView):
    """
    GET /api/v1/mobile/trainers/
    Lists active trainer profiles with bios, photos, and specialties.
    """
    permission_classes = [AllowAny]

    def get(self, request):
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            return Response([], status=status.HTTP_200_OK)

        trainers = (
            TrainerProfile.objects.using(alias)
            .filter(trainer_status='ACTIVE')
            .select_related('employee_profile__user_profile__user')
            .prefetch_related('specialty_assignments__specialty')
            .order_by('employee_profile__user_profile__user__first_name')
        )
        results = []
        for t in trainers:
            emp = getattr(t, 'employee_profile', None)
            user_prof = emp.user_profile if emp else None
            user = user_prof.user if user_prof else None
            specialties = [
                sa.specialty.name
                for sa in t.specialty_assignments.all()
                if sa.specialty and sa.is_active
            ]
            results.append({
                'id': str(t.id),
                'name': f"{user.first_name} {user.last_name}".strip() if user else 'SWEAT Coach',
                'full_name': f"{user.first_name} {user.last_name}".strip() if user else 'SWEAT Coach',
                'title': emp.designation if emp and emp.designation else 'Master Reformer Instructor',
                'designation': emp.designation if emp and emp.designation else 'Master Reformer Instructor',
                'bio': t.bio or 'Certified Pilates Reformer & Athletic Conditioning specialist.',
                'avatar_url': user.avatar_url if user and user.avatar_url else '',
                'specialties': specialties or ['Reformer Pilates', 'Core Stability', 'Postural Alignment'],
                'years_of_experience': float(t.experience_years) if t.experience_years else 5.0,
                'experience_years': float(t.experience_years) if t.experience_years else 5.0,
            })
        return Response(results)


class MobileScheduleView(APIView):
    """
    GET /api/v1/mobile/schedule/
    Filterable daily schedule with live reformer bed capacity, waitlists, and user booking indicators.
    Query params:
      - branch_id: (optional UUID)
      - date: YYYY-MM-DD (defaults to today)
      - category_id: (optional UUID)
    """
    permission_classes = [AllowAny]

    def get(self, request):
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            return Response([], status=status.HTTP_200_OK)

        user = request.user if (hasattr(request, 'user') and request.user.is_authenticated) else None
        user_profile = None
        user_home_branch = None
        active_mems = []
        purchased_programs = []
        purchased_program_ids = set()
        active_mem = None
        is_credit_based_user = False
        user_credit_ent = None
        user_passport_ent = None
        user_home_ent = None
        user_booking_map = {}
        included_class_ids = None
        member_home_branch_ids = set()
        member_has_passport = False
        member_has_passport_entitlement = False

        if user:
            user_profile = _get_or_create_user_profile(user, alias)
            if not user_profile and getattr(user, 'email', None):
                user_profile = UserProfile.objects.using(alias).filter(user__email__iexact=user.email).first()
            if user_profile:
                # Retrieve all active memberships of the member to identify purchased program packages
                active_mems = list(
                    Membership.objects.using(alias)
                    .filter(user_profile=user_profile, status='ACTIVE', end_date__gte=timezone.now().date())
                    .filter(models.Q(start_date__lte=timezone.now().date()) | models.Q(start_date__isnull=True))
                    .select_related('program', 'package', 'package_version', 'home_branch', 'purchase_branch')
                    .order_by('-created_at')
                )
                active_pkg_branch = (
                    (active_mems[0].home_branch or active_mems[0].purchase_branch)
                    if active_mems else None
                )
                user_home_branch = (
                    active_pkg_branch
                    or getattr(user_profile, 'preferred_branch', None)
                    or getattr(user, 'home_branch', None)
                )

                for m in active_mems:
                    prog = m.program or (m.package.program if m.package else None)
                    if prog and str(prog.id) not in purchased_program_ids:
                        purchased_program_ids.add(str(prog.id))
                        _p_name = prog.name if prog else ''
                        _pk_name = m.package.name if m.package else ''
                        purchased_programs.append({
                            'id': str(prog.id),
                            'name': prog.name,
                            'package_id': str(m.package.id) if m.package else '',
                            'package_name': _pk_name,
                            'display_package_name': format_program_package_name(_p_name, _pk_name),
                            'membership_id': str(m.id),
                        })

                from .services_bookings import BookingWaitlistAttendanceService
                any_credit_user = any(
                    BookingWaitlistAttendanceService.get_membership_credit_entitlement(m, db_alias=alias)[0]
                    for m in active_mems
                )
                # Preload PackageClassAccessRule per package version cleanly (no N+1)
                _pkg_version_ids = {m.package_version_id for m in active_mems if m.package_version_id}
                included_class_ids_by_ver = {}
                if _pkg_version_ids:
                    for _r in PackageClassAccessRule.objects.using(alias).filter(
                        package_version_id__in=_pkg_version_ids, access_type='INCLUDED'
                    ):
                        if _r.class_template_id:
                            included_class_ids_by_ver.setdefault(str(_r.package_version_id), set()).add(str(_r.class_template_id))

                # Primary active membership for default display metadata
                active_mem = active_mems[0] if active_mems else None
                if active_mem:
                    mem_ents = list(active_mem.entitlements.using(alias).filter(status='ACTIVE'))
                    for e in mem_ents:
                        if e.entitlement_type == 'CREDIT_WALLET':
                            user_credit_ent = e
                        elif e.entitlement_type in ('CROSS_BRANCH_SESSION', 'CROSS_BRANCH'):
                            user_passport_ent = e
                        elif e.entitlement_type == 'HOME_BRANCH_SESSION':
                            user_home_ent = e
                    if not user_home_ent:
                        user_home_ent = next((e for e in mem_ents if e.entitlement_type not in ('CROSS_BRANCH_SESSION', 'CROSS_BRANCH', 'CREDIT_WALLET')), None)

                    is_credit_based_user = any_credit_user

                    if not is_credit_based_user and active_mem.package_version_id:
                        included_class_ids = included_class_ids_by_ver.get(str(active_mem.package_version_id))

        # Branch restriction is the ONLY access gate in this system (no package->class rules exist).
        # Eligibility must consider ALL the member's active packs, not just the primary one.
        member_home_branch_ids = {str(m.home_branch_id) for m in active_mems if m.home_branch_id}
        for _m in active_mems:
            for _e in _m.entitlements.using(alias).filter(status='ACTIVE', entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH']):
                member_has_passport_entitlement = True
                if _e.is_unlimited or (_e.remaining_units or 0) > 0:
                    member_has_passport = True
            if member_has_passport:
                break

        branch_id_param = request.query_params.get('branch_id')
        category_id = request.query_params.get('category_id')
        selected_program_id = request.query_params.get('program_id')

        # Determine effective branch:
        # 1. If explicitly requested as 'all', view all branches.
        # 2. If explicitly requested with a branch UUID, view that specific branch.
        # 3. Default: View member's registered home branch if available, else 'all'.
        if branch_id_param is not None and str(branch_id_param).strip() != '':
            if str(branch_id_param).strip().lower() == 'all':
                effective_branch_id = 'all'
            else:
                effective_branch_id = str(branch_id_param).strip()
        else:
            if user_home_branch:
                effective_branch_id = str(user_home_branch.id)
            else:
                effective_branch_id = 'all'

        # Resolve authoritative studio timezone (default 'Asia/Kolkata')
        tz_name = 'Asia/Kolkata'
        if effective_branch_id and effective_branch_id != 'all':
            try:
                branch_obj = Branch.objects.using(alias).filter(id=effective_branch_id).first()
                if branch_obj and branch_obj.timezone:
                    tz_name = branch_obj.timezone
            except Exception:
                pass
        elif user_home_branch and getattr(user_home_branch, 'timezone', None):
            tz_name = user_home_branch.timezone

        try:
            import zoneinfo
            local_tz = zoneinfo.ZoneInfo(tz_name)
        except Exception:
            import pytz
            local_tz = pytz.timezone(tz_name)

        now = timezone.now()
        local_now = now.astimezone(local_tz)

        # Resolve effective booking policy & member's advance-booking window / upcoming limit
        from .services_booking_policy import BookingPolicyService
        from .services_bookings import BookingWaitlistAttendanceService
        from .models_bookings import Booking as _BookingModel, AttendancePolicySet as _APSModel, MemberAttendanceState as _MASModel

        policy_branch = branch_obj if (effective_branch_id and effective_branch_id != 'all' and 'branch_obj' in locals() and branch_obj) else user_home_branch
        schedule_org = (
            getattr(policy_branch, 'organization', None)
            or (active_mems[0].organization if active_mems else None)
            or getattr(user, 'organization', None)
        )
        effective_bp = BookingPolicyService.get_effective_policy(schedule_org, branch=policy_branch, db_alias=alias) if schedule_org else {}
        schedule_max_upcoming = int(effective_bp.get('max_upcoming_bookings') or 7)
        restricted_max_adv = int(effective_bp.get('restricted_max_advance_bookings') or 1)

        if active_mems:
            schedule_adv_days_max = max(
                BookingWaitlistAttendanceService.get_effective_advance_booking_days(
                    schedule_org, branch=policy_branch, membership=m, db_alias=alias, effective_bp=effective_bp
                )
                for m in active_mems
            )
        else:
            schedule_adv_days_max = BookingWaitlistAttendanceService.get_effective_advance_booking_days(
                schedule_org, branch=policy_branch, membership=None, db_alias=alias, effective_bp=effective_bp
            )

        member_upcoming_count = 0
        member_booking_mode = 'NORMAL'
        if user_profile:
            member_upcoming_count = (
                _BookingModel.objects.using(alias)
                .filter(
                    user_profile=user_profile,
                    status__in=['CONFIRMED', 'RESERVED', 'BOOKED'],
                    occurrence__start_at__gt=now,
                )
                .exclude(is_guest_pass=True)
                .count()
            )
            if schedule_org:
                aps_obj = _APSModel.objects.using(alias).filter(organization=schedule_org, status='ACTIVE').first()
                if aps_obj:
                    mas_obj = _MASModel.objects.using(alias).filter(
                        user_profile=user_profile,
                        attendance_policy_set=aps_obj,
                    ).first()
                    if mas_obj and mas_obj.booking_mode == 'SINGLE_BOOKING':
                        cooling_days = int(effective_bp.get('no_show_cooling_off_days') or getattr(aps_obj, 'restriction_duration_days', 7) or 7)
                        if not (mas_obj.restriction_started_at and now > (mas_obj.restriction_started_at + timedelta(days=cooling_days))):
                            member_booking_mode = 'SINGLE_BOOKING'
                            restricted_max_adv = int(mas_obj.current_max_advance_bookings or restricted_max_adv)

        date_str = request.query_params.get('date')
        if date_str:
            try:
                target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                target_date = local_now.date()
        else:
            target_date = local_now.date()

        # Compute authoritative studio-local calendar day window converted to UTC
        from datetime import time as dt_time, timezone as dt_timezone
        day_start_local = datetime.combine(target_date, dt_time.min).replace(tzinfo=local_tz)
        day_end_local = datetime.combine(target_date, dt_time.max).replace(tzinfo=local_tz)
        day_start_utc = day_start_local.astimezone(dt_timezone.utc)
        day_end_utc = day_end_local.astimezone(dt_timezone.utc)

        # Query occurrences whose authoritative start_at falls within the studio-local calendar date
        qs = (
            ClassOccurrence.objects.using(alias)
            .filter(
                models.Q(start_at__gte=day_start_utc, start_at__lte=day_end_utc)
                | (models.Q(start_at__isnull=True) & models.Q(occurrence_date=target_date)),
                status__in=['OPEN', 'SCHEDULED', 'IN_PROGRESS', 'CONFIRMED', 'PUBLISHED', 'ACTIVE']
            )
            .exclude(status__in=['CANCELLED', 'DEACTIVATED'])
            .select_related('class_template__category', 'branch')
            .prefetch_related(
                'trainer_assignments__trainer_profile__employee_profile__user_profile__user',
                'trainer_assignments__trainer_profile__specialty_assignments__specialty',
            )
            .order_by('start_at')
        )

        # Filter by branch (robust to 'all')
        if effective_branch_id and effective_branch_id != 'all':
            qs = qs.filter(branch_id=effective_branch_id)

        # Filter by category/format (accepts UUID, code, or name, robust to 'all')
        category_param = request.query_params.get('category') or category_id
        _explicit_category = bool(category_param and str(category_param).lower() != 'all')
        if category_param and str(category_param).lower() != 'all':
            import uuid
            try:
                cat_uuid = uuid.UUID(str(category_param))
                qs = qs.filter(class_template__category_id=cat_uuid)
            except (ValueError, AttributeError):
                cat_term = str(category_param).strip()
                cat_base = cat_term.split(' - ')[0].strip()
                cat_q = (
                    models.Q(class_template__category__name__iexact=category_param)
                    | models.Q(class_template__category__name__icontains=category_param)
                    | models.Q(class_template__category__code__iexact=category_param)
                    | models.Q(class_template__category__code__icontains=category_param)
                    | models.Q(class_template__category__name__iexact=cat_base)
                    | models.Q(class_template__category__name__icontains=cat_base)
                )
                cat_lower = cat_term.lower()
                if 'pilates' in cat_lower:
                    cat_q = cat_q | models.Q(class_template__category__code='PILATES')
                elif 'bootcamp' in cat_lower:
                    cat_q = cat_q | models.Q(class_template__category__code='BOOTCAMP')
                qs = qs.filter(cat_q)

        # Filter schedule occurrences by member's purchased program package(s), unless holding an Elite credit wallet
        if selected_program_id and str(selected_program_id).lower() != 'all':
            qs = qs.filter(class_template__program_id=selected_program_id)
        elif purchased_program_ids and not is_credit_based_user and not _explicit_category:
            # An explicitly chosen category (e.g. a Bootcamp member opening Recovery or Pilates to
            # book a free trial) is shown as asked; per-class can_book / can_book_trial_for_me
            # tell the app whether it is bookable from the pack or as a trial.
            # Credit/Elite members (CREDIT_WALLET) spend a universal credit and can book ANY class in
            # any category, so they are NEVER category-restricted — they see every category & class.
            # For non-credit members, restrict to their purchased program's CATEGORY code.
            # Map the member's purchased program(s) to their class CATEGORY code (PILATES/BOOTCAMP).
            # Migration created duplicate program AND category IDs, so a membership's exact
            # program_id often has no scheduled classes; matching by the stable category code
            # (from the program name) shows the correct classes. Unknown names -> no restriction
            # so the schedule is never empty.
            member_cat_codes = set()
            for _pp in purchased_programs:
                _nm = (_pp.get('name') or '').lower()
                if 'pilates' in _nm:
                    member_cat_codes.add('PILATES')
                elif 'bootcamp' in _nm:
                    member_cat_codes.add('BOOTCAMP')
            if member_cat_codes:
                qs = qs.filter(class_template__category__code__in=member_cat_codes)
            selected_program_id = 'all'

        if user_profile:
            user_bookings = Booking.objects.using(alias).filter(
                user_profile=user_profile,
                occurrence__in=qs,
                status__in=['CONFIRMED', 'RESERVED', 'WAITLISTED']
            )
            for b in user_bookings:
                user_booking_map[str(b.occurrence_id)] = {
                    'booking_id': str(b.id),
                    'status': b.status,
                    'waitlist_position': b.waitlist_position,
                }

        # Check if caller requested trial slots only
        # Per-program trial status of the caller (same rules as trials/book/).
        _my_trial_blocks = {}
        if user_profile is not None or user is not None:
            try:
                from .services_bookings import trial_block_reasons
                _my_trial_blocks = trial_block_reasons(
                    alias, user_profile=user_profile,
                    email=getattr(user, 'email', None), phone=getattr(user, 'phone', None))
            except Exception:
                logger.warning('trial_block_reasons failed in schedule', exc_info=True)
                _my_trial_blocks = {}
        # One-free-trial-total (app): once any trial has been used, every program's trial is off.
        _used_any_trial = any(r == 'TRIAL_ALREADY_USED' for r in _my_trial_blocks.values())
        # Programs whose trial is disabled in the app only (CRM can still book). e.g. Recovery.
        _app_trial_disabled = _app_trial_disabled_program_ids(alias)
        is_trial_filter = (
            'trials/available-slots' in request.path
            or request.query_params.get('for_trial', '').lower() in ('true', '1', 'yes')
            or request.query_params.get('trial_only', '').lower() in ('true', '1', 'yes')
        )
        hide_full = (
            request.query_params.get('hide_full', '').lower() in ('true', '1', 'yes')
            or request.query_params.get('available_only', '').lower() in ('true', '1', 'yes')
        )

        results = []
        # Targeted muscle groups per class (cached by template, mirrors the web logic): match the
        # template name to a WorkoutContentItem and read muscles from raw_import_data['muscles']
        # or MUSCLE_GROUP tags. Cached so it costs one query per distinct template, not per class.
        import re as _re_mg
        from .models_wod import WorkoutContentItem as _WCI
        _muscle_cache = {}
        def _get_targeted_muscles(_occ):
            # Mirror the web streaming-config selection (views_classes): pick the WorkoutContentItem
            # DATE-matched (and category-matched) to THIS occurrence, not a generic template .first().
            # Cached by (template_id, occurrence_date) so it costs one lookup per distinct class/day.
            _tpl = getattr(_occ, 'class_template', None) if _occ else None
            if not _tpl:
                return []
            _tpl_name = _tpl.name or ''
            _cat_code = (getattr(_tpl.category, 'code', '') if getattr(_tpl, 'category', None) else '') or ''
            _occ_date = getattr(_occ, 'occurrence_date', None)
            _occ_date_str = _occ_date.strftime('%Y-%m-%d') if _occ_date else ''
            _key = (str(_tpl.id), _occ_date_str)
            if _key in _muscle_cache:
                return _muscle_cache[_key]
            _res = []
            try:
                _wi = None
                # 1. date-aware + category-aware lookup (same heuristics as the web endpoint)
                if _occ_date_str:
                    def _wod_ctype(_t):
                        _u = (_t or '').upper()
                        if 'DTP' in _u: return 'DTP'
                        if 'FOUNDATION' in _u: return 'FOUNDATION'
                        if 'STRETCH' in _u: return 'STRETCH'
                        if 'ATHLETIC' in _u: return 'ATHLETIC'
                        if 'TOTAL' in _u: return 'TOTAL'
                        return ''
                    _occ_type = _wod_ctype(_tpl_name)
                    for _itm in _WCI.objects.using(alias).filter(raw_import_data__date=_occ_date_str, status='ACTIVE'):
                        _rd = _itm.raw_import_data or {}
                        _raw_cat = str(_rd.get('category_code', '')).upper()
                        if _cat_code and _cat_code not in _raw_cat:
                            continue
                        _item_type = _wod_ctype(_rd.get('class_type') or _rd.get('sheet') or _itm.movement_name)
                        if _occ_type:
                            if _item_type == _occ_type:
                                _wi = _itm
                                break
                        else:
                            _wi = _itm
                            break
                    # 2. fallback: same shot_date + template name (same category only)
                    if not _wi:
                        _q2 = _WCI.objects.using(alias).filter(shot_date=_occ_date, movement_name__icontains=_tpl_name, status='ACTIVE')
                        if _cat_code:
                            _q2 = _q2.filter(raw_import_data__category_code=_cat_code)
                        _wi = _q2.first()
                # 3. final fallback: newest generic template-name match (same category only)
                if not _wi:
                    _q3 = _WCI.objects.using(alias).filter(movement_name__icontains=_tpl_name, status='ACTIVE')
                    if _cat_code:
                        _q3 = _q3.filter(raw_import_data__category_code=_cat_code)
                    _wi = _q3.order_by('-created_at').first()
                if _wi:
                    _raw = (_wi.raw_import_data or {}).get('muscles')
                    if _raw:
                        if isinstance(_raw, list):
                            _res = [str(m).strip() for m in _raw if str(m).strip()]
                        else:
                            _res = [m.strip() for m in _re_mg.split(r'[,|&/]', str(_raw)) if m.strip()]
                    else:
                        _res = [ct.tag.name for ct in _wi.content_tags.using(alias).select_related('tag').filter(tag__tag_group='MUSCLE_GROUP') if ct.tag]
            except Exception:
                _res = []
            _muscle_cache[_key] = _res
            return _res

        for occ in qs:
            template = occ.class_template
            category = template.category if template else None

            # Calculate live capacity & booked seats
            confirmed_emails = set(
                occ.bookings.using(alias).filter(
                    status__in=['CONFIRMED', 'RESERVED', 'COMPLETED']
                ).values_list('user_profile__user__email', flat=True)
            )
            trial_crm_qs = TrialBooking.objects.using(alias).filter(
                class_occurrence_id=occ.id,
                status__in=['BOOKED', 'CONFIRMED', 'ATTENDED']
            )
            if confirmed_emails:
                trial_crm_qs = trial_crm_qs.exclude(lead__email_normalized__in=confirmed_emails)
            trial_crm_count = trial_crm_qs.count()

            booking_confirmed = occ.bookings.using(alias).filter(
                status__in=['CONFIRMED', 'RESERVED', 'COMPLETED']
            )
            booking_trial_count = booking_confirmed.filter(booking_type='TRIAL').count()
            total_trial_booked = trial_crm_count + booking_trial_count

            regular_booked_count = booking_confirmed.exclude(booking_type='TRIAL').count()
            total_booked = regular_booked_count + total_trial_booked

            total_capacity = occ.capacity or (template.default_capacity if template else 10)
            available_seats = max(0, total_capacity - total_booked)
            is_full = (available_seats == 0)

            # Waitlist status
            waitlist_count = occ.bookings.using(alias).filter(status='WAITLISTED').count()
            allow_waitlist = bool(template and getattr(template, 'allow_waitlist', True))
            max_waitlist = (
                occ.waitlist_capacity
                if occ.waitlist_capacity is not None
                else (template.default_waitlist_capacity if (template and template.default_waitlist_capacity is not None) else 5)
            )
            is_waitlist_open = allow_waitlist and (waitlist_count < max_waitlist)

            # Trial capacity and availability
            effective_trial_cap = (
                occ.trial_capacity
                if occ.trial_capacity is not None
                else (template.default_trial_capacity if template else 0)
            )
            allow_trial = effective_trial_cap > 0
            trial_available_seats = max(0, min(available_seats, effective_trial_cap - total_trial_booked)) if allow_trial else 0
            is_trial_available = allow_trial and (not is_full) and (trial_available_seats > 0) and not (template and template.program_id in _app_trial_disabled)

            if occ.status in ('CANCELLED', 'DEACTIVATED'):
                continue

            # Time boundary checks against authoritative current timestamp
            effective_end_at = occ.end_at
            if not effective_end_at and occ.start_at:
                dur = template.default_duration_minutes if template else 50
                effective_end_at = occ.start_at + timedelta(minutes=dur)

            has_ended = bool(effective_end_at and effective_end_at <= now) or (occ.status == 'COMPLETED')
            # Automatically hide completed or ended classes from member booking / upcoming schedule
            if has_ended and not (
                request.query_params.get('include_completed', '').lower() in ('true', '1')
                or request.query_params.get('include_ended', '').lower() in ('true', '1')
            ):
                continue

            has_started = bool(occ.start_at and occ.start_at <= now) or has_ended
            is_in_progress = bool(has_started and not has_ended)
            # Booking stays open until +BOOKING_GRACE_AFTER_START_MIN after start (access-control spec §4);
            # the first few minutes of a class are still bookable even though it has technically started.
            from .services_bookings import BOOKING_GRACE_AFTER_START_MIN
            booking_cutoff_passed = bool(
                occ.start_at and (occ.start_at + timedelta(minutes=BOOKING_GRACE_AFTER_START_MIN)) <= now
            ) or has_ended

            # Regular member booking state
            if has_ended:
                booking_state = 'ENDED'
                is_bookable = False
            elif booking_cutoff_passed:
                booking_state = 'IN_PROGRESS'
                is_bookable = False
            elif not is_full:
                booking_state = 'AVAILABLE'
                is_bookable = True
            elif is_waitlist_open:
                booking_state = 'WAITLIST'
                is_bookable = True
            else:
                booking_state = 'FULL'
                is_bookable = False

            # Filters:
            # 1. If trial slots requested, omit if trial capacity or class is full
            if is_trial_filter and not is_trial_available:
                continue

            # 2. If hide_full requested, omit if class AND waitlist are completely full
            if hide_full and not is_bookable:
                continue

            # Trainer details.
            # When no trainer is assigned we return TRUTHFUL empty values (no fake Pilates
            # specialties/bio/photo) so the app can show its own fallback (e.g. company logo)
            # and never prints "Reformer Pilates" on a non-Pilates class.
            trainer_name = 'SWEAT Trainer'
            trainer_photo = ''
            trainer_title = ''
            trainer_bio = ''
            trainer_specialties = []
            trainer_experience = 0.0

            trainer_assignment = occ.trainer_assignments.filter(status='ASSIGNED', trainer_role='LEAD').first() or occ.trainer_assignments.filter(status='ASSIGNED').first()
            if trainer_assignment and trainer_assignment.trainer_profile:
                t_prof = trainer_assignment.trainer_profile
                trainer_bio = t_prof.bio or trainer_bio
                trainer_experience = float(t_prof.experience_years) if t_prof.experience_years else 5.0
                specs = [sa.specialty.name for sa in t_prof.specialty_assignments.all() if sa.specialty and sa.is_active]
                if specs:
                    trainer_specialties = specs

                emp = getattr(t_prof, 'employee_profile', None)
                if emp:
                    trainer_title = emp.designation or trainer_title
                    if emp.user_profile and emp.user_profile.user:
                        t_user = emp.user_profile.user
                        trainer_name = f"{t_user.first_name} {t_user.last_name}".strip()
                        trainer_photo = t_user.avatar_url or ''

            user_booking = user_booking_map.get(str(occ.id))

            # Unified credit requirement resolution (Program/Category/Template credits)
            from .services_bookings import BookingWaitlistAttendanceService
            required_credits = float(BookingWaitlistAttendanceService.get_occurrence_required_credits(occ))

            is_cross_branch = bool(active_mem and occ.branch_id and str(occ.branch_id) not in member_home_branch_ids)
            can_raise_ticket = False
            can_purchase_passport = False
            is_included = True
            ineligible_reason = None
            allowed_pkg_name = active_mem.package.name if (active_mem and active_mem.package) else None
            eff_slot_is_credit = is_credit_based_user

            if active_mem:
                eff_mem = (
                    BookingWaitlistAttendanceService.resolve_member_booking_membership(
                        user_profile, occ, db_alias=alias
                    )
                    if user_profile
                    else active_mem
                ) or active_mem
                eff_is_credit, eff_credit_ent = BookingWaitlistAttendanceService.get_membership_credit_entitlement(
                    eff_mem, db_alias=alias
                )
                eff_slot_is_credit = bool(eff_is_credit)
                if eff_mem and eff_mem.package:
                    allowed_pkg_name = eff_mem.package.name

                if eff_is_credit:
                    branch_ok, branch_err = BookingWaitlistAttendanceService.is_membership_branch_permitted(
                        eff_mem, occ, db_alias=alias, is_credit_based=True
                    )
                    if not branch_ok:
                        is_included = False
                        ineligible_reason = branch_err
                    elif (
                        eff_credit_ent
                        and not eff_credit_ent.is_unlimited
                        and float(eff_credit_ent.remaining_units or 0) < required_credits
                    ):
                        is_included = False
                        ineligible_reason = (
                            f"Insufficient credits. This class requires {required_credits:g} credit(s), "
                            f"but you have {float(eff_credit_ent.remaining_units or 0):g} remaining."
                        )
                    else:
                        is_included = True
                        ineligible_reason = None
                else:
                    # Session-based membership
                    # Same pack/category rule as booking time (services_bookings CATEGORY_MISMATCH):
                    # only Elite crosses categories, unless a package access rule allows it.
                    _cat_mismatch_reason = None
                    try:
                        from .services_bookings import is_matching_program_category
                        _occ_prog = getattr(template, 'program', None) if template else None
                        _occ_cat = (getattr(template, 'category', None) if template else None) or (getattr(_occ_prog, 'category', None) if _occ_prog else None)
                        _mem_prog = eff_mem.program or (eff_mem.package.program if eff_mem.package else None)
                        _mem_cat = getattr(_mem_prog, 'category', None) if _mem_prog else None
                        if _mem_cat and _occ_cat and not is_matching_program_category(_mem_cat, _occ_cat, _mem_prog, _occ_prog):
                            _acc = BookingWaitlistAttendanceService.resolve_package_class_access(eff_mem.package_version, occ, db_alias=alias)
                            if not _acc.get('allowed', False) or not _acc.get('rule'):
                                _cat_mismatch_reason = (
                                    f"Your '{eff_mem.package.name if eff_mem.package else 'membership'}' pack belongs to "
                                    f"'{_mem_cat.name}' and cannot be used for '{_occ_cat.name}' classes. "
                                    f"Only Elite packages have cross-category booking privileges.")
                    except Exception:
                        logger.warning('schedule category check failed', exc_info=True)
                    eff_cross_branch = bool(
                        eff_mem.home_branch_id and occ.branch_id and str(eff_mem.home_branch_id) != str(occ.branch_id)
                        and str(occ.branch_id) not in member_home_branch_ids
                    )
                    is_cross_branch = eff_cross_branch
                    if eff_cross_branch:
                        if member_has_passport:
                            is_included = True
                            ineligible_reason = None
                        elif member_has_passport_entitlement:
                            is_included = False
                            ineligible_reason = "All passport (cross-branch) sessions have been consumed. Purchase additional passport sessions to book at this branch."
                            can_purchase_passport = True
                        else:
                            is_included = False
                            ineligible_reason = "This class is at a branch your membership doesn't cover. A cross-branch (passport) session is required."
                            can_raise_ticket = True
                    else:
                        ver_included_ids = (
                            included_class_ids_by_ver.get(str(eff_mem.package_version_id))
                            if eff_mem.package_version_id
                            else included_class_ids
                        )
                        is_included = (str(template.id) in ver_included_ids) if (ver_included_ids is not None and template) else True
                        if not is_included and template:
                            ineligible_reason = f"Class '{template.name}' is not included in package version {eff_mem.package_version.version_number if (eff_mem and eff_mem.package_version) else 1}."
                    if _cat_mismatch_reason:
                        is_included = False
                        ineligible_reason = _cat_mismatch_reason
                        can_raise_ticket = False
                        can_purchase_passport = False

                if is_included and eff_mem and occ.start_at:
                    eff_adv_days = BookingWaitlistAttendanceService.get_effective_advance_booking_days(
                        schedule_org,
                        branch=occ.branch,
                        membership=eff_mem,
                        db_alias=alias,
                        effective_bp=effective_bp if (not occ.branch or (policy_branch and occ.branch_id == policy_branch.id)) else None,
                    )
                    days_ahead = (occ.start_at.astimezone(local_tz).date() - local_now.date()).days
                    if eff_adv_days and days_ahead > eff_adv_days:
                        is_included = False
                        ineligible_reason = f"Advance bookings beyond {eff_adv_days} days are not permitted under your plan."

                if is_included and not user_booking:
                    if member_booking_mode == 'SINGLE_BOOKING' and member_upcoming_count >= restricted_max_adv:
                        is_included = False
                        ineligible_reason = f"Booking restricted due to previous no-shows. Maximum active advance bookings allowed: {restricted_max_adv}."
                    elif schedule_max_upcoming and member_upcoming_count >= schedule_max_upcoming:
                        is_included = False
                        ineligible_reason = f"Maximum upcoming bookings ({schedule_max_upcoming}) reached."

            can_book_flag = is_bookable and is_included and not is_full and not booking_cutoff_passed and not has_ended

            results.append({
                'id': str(occ.id),
                'class_id': str(template.id) if template else None,
                'class_name': template.name if template else 'SWEAT Class',
                # Class/program image for the card. Empty when unset so the app shows the
                # company-logo fallback instead of a generic Pilates placeholder.
                'image_url': (template.image_url if (template and template.image_url) else ''),
                'program_id': str(template.program_id) if (template and template.program_id) else None,
                'program_name': template.program.name if (template and template.program) else (category.name if category else ''),
                'category': category.name if category else '',
                'category_id': str(category.id) if category else None,
                'category_code': category.code if category else None,
                'branch': {
                    'id': str(occ.branch.id) if occ.branch else None,
                    'name': occ.branch.name if occ.branch else 'SWEAT Studio',
                } if occ.branch else None,
                'date': (occ.start_at.astimezone(local_tz).date().isoformat() if occ.start_at else target_date.isoformat()),
                'start_at': occ.start_at.isoformat() if occ.start_at else None,
                'end_at': occ.end_at.isoformat() if occ.end_at else None,
                'duration_minutes': template.default_duration_minutes if template else 50,
                'intensity_level': getattr(template, 'intensity_level', 'All Levels') if template else 'All Levels',
                'targeted_muscles': _get_targeted_muscles(occ),
                'trainer': {
                    'name': trainer_name,
                    'title': trainer_title,
                    'avatar_url': trainer_photo,
                    'bio': trainer_bio,
                    'specialties': trainer_specialties,
                    'experience_years': trainer_experience,
                },
                'capacity': {
                    'total_capacity': total_capacity,
                    'booked_count': total_booked,
                    'available_seats': available_seats,
                    'is_full': is_full,
                    'waitlist_count': waitlist_count,
                    'max_waitlist': max_waitlist,
                    'is_waitlist_open': is_waitlist_open,
                    'is_waitlist_full': not is_waitlist_open,
                    'is_completely_full': is_full and not is_waitlist_open,
                    'trial_capacity': effective_trial_cap,
                    'trial_booked_count': total_trial_booked,
                    'available_trial_seats': trial_available_seats,
                    'is_trial_available': is_trial_available,
                },
                'booking_state': booking_state,
                'is_bookable': is_bookable,
                'can_book': can_book_flag,
                'can_waitlist': is_bookable and is_full and is_waitlist_open and not booking_cutoff_passed and not has_ended,
                'has_started': has_started,
                'has_ended': has_ended,
                'is_in_progress': is_in_progress,
                'is_trial_available': is_trial_available,
                'available_trial_seats': trial_available_seats,
                'can_book_trial_for_me': bool(is_trial_available and not _used_any_trial and not (template and template.program_id in _my_trial_blocks)),
                'trial_block_reason': (_my_trial_blocks.get(template.program_id) if template and template.program_id and template.program_id in _my_trial_blocks else ('TRIAL_ALREADY_USED' if _used_any_trial else None)),
                'user_booking': user_booking,
                'is_included_in_plan': is_included,
                'ineligible_reason': ineligible_reason,
                'allowed_package_name': allowed_pkg_name,
                'required_credits': required_credits,
                'is_credit_based': eff_slot_is_credit,
                'is_cross_branch': is_cross_branch,
                'can_raise_ticket': can_raise_ticket,
                'can_purchase_passport': can_purchase_passport,
            })

        # Derive active categories strictly from returned schedule slots / purchased program classes
        seen_cat_names = set()
        dedup_categories = []
        for s in results:
            cat_name = s.get('category')
            cat_id = s.get('category_id')
            cat_code = s.get('category_code')
            if cat_name:
                norm_name = cat_name.strip().lower()
                if norm_name not in seen_cat_names:
                    seen_cat_names.add(norm_name)
                    dedup_categories.append({
                        'id': cat_id or norm_name,
                        'code': cat_code or '',
                        'name': cat_name.strip(),
                    })

        return Response({
            'date': target_date.isoformat(),
            'branch_id': effective_branch_id,
            'home_branch_id': str(user_home_branch.id) if user_home_branch else None,
            'home_branch_name': user_home_branch.name if user_home_branch else None,
            'advance_booking_days_max': schedule_adv_days_max,
            'max_upcoming_bookings': schedule_max_upcoming,
            'upcoming_bookings_count': member_upcoming_count,
            'booking_mode': member_booking_mode,
            'restricted_max_advance_bookings': restricted_max_adv,
            'classes_count': len(results),
            'categories': dedup_categories,
            'purchased_programs': purchased_programs,
            'selected_program_id': selected_program_id or 'all',
            'slots': results,
        })


# ============================================================================
# 3. Class Booking, Waitlist, Cancellation & QR Pass Views
# ============================================================================

class MobileClaimFreeTrialView(APIView):
    """
    POST /api/v1/mobile/bookings/claim-free-trial/
    POST /api/v1/mobile/trials/book/
    Allows new members & leads (logged-in or guest) to claim 1 free trial session at ₹0 cost.
    Ensures trial cannot be booked twice.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        alias, tenant = _resolve_mobile_tenant_and_db(request)
        if not alias or not tenant:
            return Response(
                {
                    'detail': 'Organization not found or inactive. Please specify a valid organization.',
                    'code': 'TENANT_NOT_FOUND',
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        user = request.user if (hasattr(request, 'user') and request.user.is_authenticated) else None
        data = request.data or {}

        # If user is not logged in, resolve or create user from request payload
        auth_tokens = None
        if not user:
            email = (data.get('email') or '').strip().lower()
            phone = (data.get('phone') or data.get('contactNumber') or '').strip()
            first_name = (data.get('first_name') or data.get('name') or '').strip()
            last_name = (data.get('last_name') or '').strip()
            if not email and phone:
                clean_digits = re.sub(r'\D', '', phone)[-10:]
                email = f"lead_{clean_digits}@sweat.internal"

            if not email and not phone:
                return Response(
                    {'detail': 'Please provide first name and email or phone number to book a trial.', 'code': 'GUEST_INFO_REQUIRED'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Check if an account already exists with this email or phone
            existing_user = TenantUser.objects.using(alias).filter(
                models.Q(email__iexact=email) | (models.Q(phone=phone) if phone else models.Q(pk=None))
            ).first()

            if existing_user:
                # Only a genuine MEMBER (someone holding an active membership) is asked to log in,
                # so the trial books under their member account. A LEAD / prospect record -- OTP
                # auto-provisioned, a CRM lead, or a previously-created trial lead -- has no real
                # login the person knows, so reuse it to book the trial rather than dead-ending them
                # with "please log in". Per-program trial limits below still prevent double trials.
                from .models_memberships import Membership as _Membership
                _existing_is_member = _Membership.objects.using(alias).filter(
                    user_profile__user=existing_user, status='ACTIVE', end_date__gte=timezone.now().date()
                ).exists()
                if _existing_is_member:
                    return Response(
                        {
                            'detail': 'An account with this email address or phone number already exists. Please log in to your account to book your trial session.',
                            'code': 'AUTHENTICATION_REQUIRED',
                            'requires_login': True,
                        },
                        status=status.HTTP_401_UNAUTHORIZED,
                    )
                user = existing_user
                if tenant:
                    tokens = _build_tenant_token(user, tenant, alias)
                    auth_tokens = {'access': str(tokens.access_token), 'refresh': str(tokens)}
            else:
                org = Organization.objects.using(alias).filter(status='ACTIVE').first()
                branch_id = data.get('branch_id') or data.get('branch')
                branch = Branch.objects.using(alias).filter(id=branch_id).first() if branch_id else Branch.objects.using(alias).filter(status='ACTIVE').first()
                base_username = email.split('@')[0] if email else f"lead_{uuid.uuid4().hex[:6]}"
                username = base_username
                idx = 1
                while TenantUser.objects.using(alias).filter(username__iexact=username).exists():
                    username = f"{base_username}_{idx}"
                    idx += 1

                user = TenantUser(
                    organization=org,
                    username=username,
                    email=email,
                    phone=phone,
                    first_name=first_name or 'Trial',
                    last_name=last_name or 'Guest',
                    display_name=f"{first_name} {last_name}".strip() or 'Trial Guest',
                    home_branch=branch,
                    user_type='LEAD',
                    status='ACTIVE',
                    is_login_allowed=True,
                )
                user.set_password(f"Sweat@{uuid.uuid4().hex[:8]}")
                user.save(using=alias)

                member_role = Role.objects.using(alias).filter(code='MEMBER').first()
                if member_role:
                    RoleAssignment.objects.using(alias).get_or_create(
                        user=user,
                        role=member_role,
                        defaults={'branch': branch, 'is_active': True}
                    )

                if tenant:
                    tokens = _build_tenant_token(user, tenant, alias)
                    auth_tokens = {'access': str(tokens.access_token), 'refresh': str(tokens)}

        profile = _get_or_create_user_profile(user, alias)

        occurrence_id = data.get('occurrence_id')
        if not occurrence_id:
            return Response({'detail': 'occurrence_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        # 1. Enforce 1-time Free Trial policy with slot-level idempotency.
        # Only an ACTIVE trial booking for this slot counts as "already claimed" -- a
        # previously CANCELLED/declined/no-show/rescheduled trial must NOT block the member
        # from booking this slot again (they cancelled, so they should be able to rebook).
        existing_booking = Booking.objects.using(alias).filter(
            user_profile=profile, occurrence_id=occurrence_id, booking_type='TRIAL'
        ).exclude(status__in=['CANCELLED', 'NO_SHOW', 'RESCHEDULED', 'DECLINED']).first()

        if existing_booking:
            return Response({
                'booking_id': str(existing_booking.id),
                'booking_number': existing_booking.booking_number,
                'status': existing_booking.status,
                'waitlist_position': existing_booking.waitlist_position,
                'is_free_trial': True,
                'already_claimed': True,
                'message': 'Free trial booked successfully! See you on the reformer.',
            }, status=status.HTTP_200_OK)

        # 2. Resolve occurrence (needed to scope the trial check to this class's program)
        try:
            occurrence = (
                ClassOccurrence.objects.using(alias)
                .select_related('class_template__category__organization', 'branch')
                .get(id=occurrence_id)
            )
        except ClassOccurrence.DoesNotExist:
            return Response({'detail': 'Class slot not found.'}, status=status.HTTP_404_NOT_FOUND)

        # One-free-trial-total policy (app): a single free trial is allowed across ALL
        # programs, so once the member has taken any trial (e.g. Pilates) every other
        # program's trial (e.g. Bootcamp) is blocked too. CRM is unaffected (per-program).
        from .services_bookings import program_id_for_occurrence, trialed_program_ids
        _prog_id = program_id_for_occurrence(occurrence)
        _trialed_pids = trialed_program_ids(alias, user_profile=profile, email=user.email, phone=user.phone)
        if _trialed_pids:
            return Response(
                {
                    'detail': 'You have already redeemed your free trial. Please select a session pack to book this class.',
                    'code': 'TRIAL_ALREADY_USED',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        from .services_bookings import member_program_ids
        if _prog_id and _prog_id in member_program_ids(alias, profile):
            return Response(
                {
                    'detail': 'You already have a membership for this program. Please book this class from your membership.',
                    'code': 'ALREADY_MEMBER_OF_PROGRAM',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Check occurrence lifecycle and start/end time boundaries
        now = timezone.now()
        effective_end_at = occurrence.end_at
        if not effective_end_at and occurrence.start_at:
            duration = occurrence.class_template.default_duration_minutes if occurrence.class_template else 50
            effective_end_at = occurrence.start_at + timedelta(minutes=duration)

        if occurrence.status in ('CANCELLED', 'COMPLETED', 'DEACTIVATED'):
            return Response({
                'detail': f'This class session is {occurrence.status.lower()}.',
                'code': f'CLASS_{occurrence.status}',
            }, status=status.HTTP_400_BAD_REQUEST)

        if effective_end_at and effective_end_at <= now:
            return Response({
                'detail': 'Cannot book a trial for a class occurrence that has already ended.',
                'code': 'CLASS_ALREADY_ENDED',
            }, status=status.HTTP_400_BAD_REQUEST)

        if occurrence.start_at and occurrence.start_at <= now:
            return Response({
                'detail': 'Cannot book a trial for a class occurrence that has already started.',
                'code': 'CLASS_ALREADY_STARTED',
            }, status=status.HTTP_400_BAD_REQUEST)

        # Pre-check trial capacity availability before booking
        effective_trial_cap = (
            occurrence.trial_capacity
            if occurrence.trial_capacity is not None
            else (occurrence.class_template.default_trial_capacity if occurrence.class_template else 0)
        )
        if effective_trial_cap <= 0:
            return Response({
                'detail': 'Trial bookings are not enabled for this session.',
                'code': 'TRIAL_NOT_PERMITTED',
            }, status=status.HTTP_400_BAD_REQUEST)

        # App-only trial block (e.g. Recovery): capacity stays intact so CRM/front-desk can still
        # book a trial, but the member app cannot. Mirrors is_trial_available in the schedule.
        _tmpl = occurrence.class_template
        if _tmpl and _tmpl.program_id in _app_trial_disabled_program_ids(alias):
            return Response({
                'detail': 'Free trials for this program are not available in the app. Please contact the studio.',
                'code': 'TRIAL_NOT_AVAILABLE_IN_APP',
            }, status=status.HTTP_400_BAD_REQUEST)

        # Check total capacity
        confirmed_count = occurrence.bookings.using(alias).filter(
            status__in=['CONFIRMED', 'RESERVED', 'COMPLETED']
        ).count()
        trial_crm_count = TrialBooking.objects.using(alias).filter(
            class_occurrence_id=occurrence.id,
            status__in=['BOOKED', 'CONFIRMED', 'ATTENDED']
        ).count()
        total_booked = confirmed_count + trial_crm_count
        total_capacity = occurrence.capacity or (occurrence.class_template.default_capacity if occurrence.class_template else 10)
        if total_booked >= total_capacity:
            return Response({
                'detail': 'This class session is fully booked. No trial slots available.',
                'code': 'TRIAL_CAPACITY_FULL',
            }, status=status.HTTP_400_BAD_REQUEST)

        # Check trial specific capacity
        booking_trial_count = occurrence.bookings.using(alias).filter(
            booking_type='TRIAL',
            status__in=['CONFIRMED', 'RESERVED', 'COMPLETED']
        ).count()
        if (booking_trial_count + trial_crm_count) >= effective_trial_cap:
            return Response({
                'detail': 'Trial capacity reached for this session. This trial session is now full. Please select another slot.',
                'code': 'TRIAL_CAPACITY_FULL',
            }, status=status.HTTP_400_BAD_REQUEST)

        # 3. Book slot using atomic booking service
        try:
            booking = BookingWaitlistAttendanceService.create_booking(
                user_profile=profile,
                occurrence=occurrence,
                booking_type='TRIAL',
                booking_source='MOBILE_APP',
                membership=None,
                created_by_user=user,
                db_alias=alias,
            )
        except ParqRequiredValidationError as e:
            return Response({
                'code': e.code,
                'detail': str(e.message if hasattr(e, 'message') else e),
                'error': str(e.message if hasattr(e, 'message') else e),
                'membership_id': str(e.membership.id) if e.membership else None,
                'form_id': str(e.form.id) if e.form else None,
                'form_title': e.form.name if e.form else None,
            }, status=status.HTTP_400_BAD_REQUEST)
        except ValidationError as e:
            if getattr(e, 'code', None) in ['PARQ_REQUIRED', 'PARQ_CONFIG_ERROR']:
                return Response({
                    'code': getattr(e, 'code', 'PARQ_REQUIRED'),
                    'detail': str(e.messages[0] if hasattr(e, 'messages') and e.messages else e),
                    'error': str(e.messages[0] if hasattr(e, 'messages') and e.messages else e),
                }, status=status.HTTP_400_BAD_REQUEST)
            detail = e.messages[0] if hasattr(e, 'messages') and e.messages else str(e)
            is_trial_cap = 'trial' in detail.lower() or 'capacity' in detail.lower() or 'full' in detail.lower()
            return Response({
                'detail': detail,
                'code': 'TRIAL_CAPACITY_FULL' if is_trial_cap else 'VALIDATION_ERROR'
            }, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        if booking.status == 'WAITLISTED':
            booking.delete()
            return Response({
                'detail': 'Trial capacity reached for this session. This trial session is now full. Please select another slot.',
                'code': 'TRIAL_CAPACITY_FULL',
            }, status=status.HTTP_400_BAD_REQUEST)

        # Advance CRM Lead status to TRIAL_BOOKED and log TrialBooking record
        try:
            lead = Lead.objects.using(alias).filter(
                models.Q(email_normalized__iexact=user.email) |
                (models.Q(phone_normalized=user.phone) if user.phone else models.Q(pk=None))
            ).first()
            if not lead:
                org = occurrence.branch.organization if occurrence.branch else Organization.objects.using(alias).filter(status='ACTIVE').first()
                lead_source, _ = LeadSource.objects.using(alias).get_or_create(
                    organization=org,
                    code='MOBILE_APP',
                    defaults={'name': 'Mobile App', 'source_type': 'MOBILE_APP', 'status': 'ACTIVE'}
                )
                lead = CRMLeadService.create_lead(
                    organization=org,
                    first_name=user.first_name,
                    last_name=user.last_name,
                    phone=user.phone,
                    email=user.email,
                    branch=occurrence.branch,
                    lead_source=lead_source,
                    db_alias=alias,
                )
            if lead:
                if lead.current_status != 'CONVERTED':
                    lead.current_status = 'TRIAL_BOOKED'
                    lead.save(using=alias, update_fields=['current_status'])
                trial_obj, created_tb = TrialBooking.objects.using(alias).get_or_create(
                    lead=lead,
                    class_occurrence_id=occurrence.id,
                    defaults={
                        'user_profile': profile,
                        'branch': occurrence.branch,
                        'scheduled_start': occurrence.start_at,
                        'scheduled_end': occurrence.end_at,
                        'status': 'BOOKED',
                        'confirmation_status': 'CONFIRMED' if booking.status == 'CONFIRMED' else 'PENDING',
                        'booking_source': 'MOBILE_APP',
                    }
                )
                if created_tb:
                    from .services_reliability import enqueue_outbox_event
                    enqueue_outbox_event(
                        organization=occurrence.branch.organization if occurrence.branch else (lead.organization if lead else None),
                        event_type='CRM_TRIAL_BOOKED',
                        aggregate_type='TrialBooking',
                        aggregate_id=str(trial_obj.id),
                        payload={
                            'trial_id': str(trial_obj.id),
                            'lead_id': str(lead.id),
                            'branch_id': str(occurrence.branch.id) if occurrence.branch else None,
                            'scheduled_start': occurrence.start_at.isoformat() if occurrence.start_at else None,
                        },
                        db_alias=alias,
                    )
        except Exception as trial_crm_err:
            logger.warning("Could not sync CRM trial booking for %s: %s", user.email, trial_crm_err)

        resp_data = {
            'booking_id': str(booking.id),
            'booking_number': booking.booking_number,
            'status': booking.status,
            'waitlist_position': None,
            'is_free_trial': True,
            'class_name': occurrence.class_template.name,
            'branch_name': occurrence.branch.name if occurrence.branch else 'SWEAT Studio',
            'date': occurrence.occurrence_date.isoformat() if occurrence.occurrence_date else None,
            'start_at': occurrence.start_at.isoformat() if occurrence.start_at else None,
            'message': 'Free trial booked successfully! See you on the reformer.',
        }
        if auth_tokens:
            resp_data['auth'] = auth_tokens

        return Response(resp_data, status=status.HTTP_201_CREATED)


class ExperienceStudioView(APIView):
    """
    POST /api/v1/mobile/experience-studio/
    Captures a lead's 'Experience the Studio' visit intent: branch + date + preferred time + class.
    LOOSE preference -- no capacity check, no slot held, and does NOT consume the free trial.
    Stored as a TrialBooking(trial_type='STUDIO_EXPERIENCE') so it surfaces in the CRM lead
    profile under a dedicated 'Experience the Studio' section.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        from datetime import time as dt_time, timezone as dt_timezone
        from zoneinfo import ZoneInfo
        from .models_crm import Lead, LeadSource, TrialBooking

        alias, tenant = _resolve_mobile_tenant_and_db(request)
        if not alias or not tenant:
            return Response(
                {'detail': 'Organization not found or inactive. Please specify a valid organization.',
                 'code': 'TENANT_NOT_FOUND'},
                status=status.HTTP_404_NOT_FOUND,
            )
        data = request.data or {}
        first_name = (data.get('first_name') or data.get('name') or '').strip()
        last_name = (data.get('last_name') or '').strip()
        email = (data.get('email') or '').strip().lower()
        phone = (data.get('phone') or data.get('contactNumber') or '').strip()
        branch_id = data.get('branch_id') or data.get('branch')
        date_str = data.get('date')
        time_str = (data.get('time') or data.get('time_slot') or data.get('preferred_time') or '').strip()
        class_name = (data.get('class') or data.get('class_name') or data.get('program') or '').strip()
        program_id = data.get('program_id')

        if not email and not phone:
            return Response({'detail': 'Please provide your name and email or phone number.',
                             'code': 'GUEST_INFO_REQUIRED'}, status=status.HTTP_400_BAD_REQUEST)
        if not branch_id:
            return Response({'detail': 'Please select a branch to visit.', 'code': 'BRANCH_REQUIRED'},
                            status=status.HTTP_400_BAD_REQUEST)
        branch = Branch.objects.using(alias).filter(id=branch_id).first()
        if not branch:
            return Response({'detail': 'Branch not found.'}, status=status.HTTP_404_NOT_FOUND)

        # Build the preferred visit time (branch tz -> UTC). Loose: just a preference.
        tz_name = getattr(branch, 'timezone', None) or 'Asia/Kolkata'
        try:
            btz = ZoneInfo(tz_name)
        except Exception:
            btz = ZoneInfo('Asia/Kolkata')
        try:
            d = datetime.strptime(date_str[:10], '%Y-%m-%d').date() if date_str else timezone.now().date()
        except Exception:
            d = timezone.now().date()
        start_t = None
        for fmt in ('%H:%M', '%I:%M %p', '%I %p', '%H:%M:%S', '%I:%M%p'):
            try:
                start_t = datetime.strptime(time_str, fmt).time()
                break
            except Exception:
                continue
        if not start_t:
            start_t = dt_time(10, 0)
        start_dt = datetime.combine(d, start_t).replace(tzinfo=btz).astimezone(dt_timezone.utc)
        end_dt = start_dt + timedelta(hours=1)

        org = Organization.objects.using(alias).filter(status='ACTIVE').first()

        # Resolve or create the lead.
        lead = None
        if email:
            lead = Lead.objects.using(alias).filter(email_normalized__iexact=email).first()
        if not lead and phone:
            lead = Lead.objects.using(alias).filter(phone_normalized=re.sub(r'\D', '', phone)[-10:]).first()
        if not lead:
            lead_source, _ = LeadSource.objects.using(alias).get_or_create(
                organization=org, code='MOBILE_APP',
                defaults={'name': 'Mobile App', 'source_type': 'MOBILE_APP', 'status': 'ACTIVE'})
            lead = CRMLeadService.create_lead(
                organization=org, first_name=first_name or 'Guest', last_name=last_name,
                phone=phone, email=email, branch=branch, lead_source=lead_source, db_alias=alias)

        # Optional: record the class/program of interest on the lead.
        if program_id:
            from .models_catalog import Program
            prog = Program.objects.using(alias).filter(id=program_id).first()
            if prog and hasattr(lead, 'interested_program_id'):
                lead.interested_program = prog
                try:
                    lead.save(using=alias, update_fields=['interested_program', 'updated_at'])
                except Exception:
                    lead.save(using=alias, update_fields=['interested_program'])

        note = ("Experience the Studio - class of interest: %s" % class_name) if class_name else "Experience the Studio visit"
        exp = TrialBooking.objects.using(alias).create(
            lead=lead,
            branch=branch,
            trial_type='STUDIO_EXPERIENCE',
            scheduled_start=start_dt,
            scheduled_end=end_dt,
            status='BOOKED',
            confirmation_status='PENDING',
            booking_source='MOBILE_APP',
            notes=note,
        )

        return Response({
            'id': str(exp.id),
            'type': 'STUDIO_EXPERIENCE',
            'branch': {'id': str(branch.id), 'name': branch.name},
            'date': d.isoformat(),
            'time': start_t.strftime('%H:%M'),
            'class': class_name or None,
            'lead_id': str(lead.id) if lead else None,
            'message': 'Thanks! See you at the studio. Our team will reach out to confirm your visit.',
        }, status=status.HTTP_201_CREATED)


def _capture_pulsecube_booking_failure(*, occurrence=None, profile=None, membership=None, reason_code='', message='', db_alias=None):
    """Best-effort PulseCube capture of a blocked member booking. Never raises into the flow."""
    try:
        from .services_pulsecube import PulseCubeService
        org = None
        if occurrence is not None:
            org = getattr(getattr(occurrence, 'branch', None), 'organization', None)
        if org is None and membership is not None:
            org = getattr(membership, 'organization', None)
        if org is None and profile is not None:
            org = getattr(getattr(profile, 'home_branch', None), 'organization', None)
        if org is None:
            return
        PulseCubeService.capture(
            organization=org, reason_code=reason_code, message=message,
            profile=profile, membership=membership, occurrence=occurrence,
            source='MOBILE_APP', action='BOOK_CLASS', db_alias=db_alias,
        )
    except Exception:
        pass


class MobileBookClassView(APIView):
    """
    POST /api/v1/mobile/bookings/book/
    Books a seat using an available session credit from member's active package.
    Automates FIFO waitlist joining if slot is full. Concurrency protected.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, occurrence_id=None):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        occ_id = occurrence_id or request.data.get('occurrence_id')
        if not occ_id:
            return Response({'detail': 'occurrence_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        # 1. Resolve occurrence
        try:
            occurrence = (
                ClassOccurrence.objects.using(alias)
                .select_related('class_template__category__organization', 'branch')
                .get(id=occ_id)
            )
        except ClassOccurrence.DoesNotExist:
            return Response({'detail': 'Class slot not found.'}, status=status.HTTP_404_NOT_FOUND)

        # Check occurrence lifecycle and start/end time boundaries
        now = timezone.now()
        effective_end_at = occurrence.end_at
        if not effective_end_at and occurrence.start_at:
            duration = occurrence.class_template.default_duration_minutes if occurrence.class_template else 50
            effective_end_at = occurrence.start_at + timedelta(minutes=duration)

        if occurrence.status in ('CANCELLED', 'COMPLETED', 'DEACTIVATED'):
            return Response({
                'detail': f'This class session is {occurrence.status.lower()}.',
                'code': f'CLASS_{occurrence.status}',
            }, status=status.HTTP_400_BAD_REQUEST)

        if effective_end_at and effective_end_at <= now:
            return Response({
                'detail': 'Cannot book a class occurrence that has already ended.',
                'code': 'CLASS_ALREADY_ENDED',
            }, status=status.HTTP_400_BAD_REQUEST)

        if occurrence.start_at and occurrence.start_at <= now:
            return Response({
                'detail': 'Cannot book a class occurrence that has already started.',
                'code': 'CLASS_ALREADY_STARTED',
            }, status=status.HTTP_400_BAD_REQUEST)

        # 2. Detect guest pass booking vs member booking
        is_guest_req = (
            bool(request.data.get('is_guest'))
            or str(request.data.get('booking_type', '')).strip().upper() == 'GUEST'
            or ('book-guest' in request.path)
        )
        guest_name = (request.data.get('guest_name') or '').strip() if is_guest_req else None
        guest_phone = (request.data.get('guest_phone') or '').strip() if is_guest_req else None
        target_booking_type = 'GUEST' if is_guest_req else 'MEMBER'

        active_membership = None
        if not is_guest_req:
            # Resolve active membership authoritatively (supports Elite CREDIT_WALLET across programs/branches)
            active_membership = BookingWaitlistAttendanceService.resolve_member_booking_membership(
                user_profile=profile,
                occurrence=occurrence,
                db_alias=alias,
            )
            if not active_membership:
                return Response(
                    {
                        'detail': 'No active session pack found. Please purchase a session pack to book this class.',
                        'code': 'NO_ACTIVE_MEMBERSHIP',
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Check remaining balance against required units for credit-based vs session-based packs
            entitlements = list(active_membership.entitlements.using(alias).filter(status='ACTIVE'))
            is_credit_mem, credit_ent = BookingWaitlistAttendanceService.get_membership_credit_entitlement(
                active_membership, db_alias=alias
            )
            if is_credit_mem and credit_ent:
                req_credits = BookingWaitlistAttendanceService.get_occurrence_required_credits(occurrence)
                if not credit_ent.is_unlimited and (credit_ent.remaining_units or Decimal('0.00')) < req_credits:
                    rem_f = float(credit_ent.remaining_units or 0)
                    req_f = float(req_credits)
                    return Response(
                        {
                            'detail': f'Insufficient credits. This class requires {req_f:g} credit(s), but you have {rem_f:g} remaining.',
                            'code': 'INSUFFICIENT_CREDITS' if rem_f > 0 else 'ZERO_CREDITS_REMAINING',
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            else:
                total_remaining = sum(
                    (e.allocated_units - e.consumed_units)
                    for e in entitlements
                    if e.is_unlimited or e.allocated_units > e.consumed_units
                )
                has_unlimited = any(e.is_unlimited for e in entitlements)

                if not has_unlimited and total_remaining <= 0:
                    return Response(
                        {
                            'detail': 'You have 0 remaining session credits in your active pack. Please renew or purchase a new pack.',
                            'code': 'ZERO_CREDITS_REMAINING',
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        # 3. Create booking with concurrency lock
        try:
            booking = BookingWaitlistAttendanceService.create_booking(
                user_profile=profile,
                occurrence=occurrence,
                booking_type=target_booking_type,
                booking_source='MOBILE_APP',
                membership=active_membership,
                guest_name=guest_name,
                guest_phone=guest_phone,
                created_by_user=user,
                db_alias=alias,
            )
        except ParqRequiredValidationError as e:
            _detail = str(e.message if hasattr(e, 'message') else e)
            _capture_pulsecube_booking_failure(
                occurrence=occurrence, profile=profile, membership=active_membership,
                reason_code=getattr(e, 'code', None) or 'PARQ_REQUIRED', message=_detail, db_alias=alias,
            )
            return Response({
                'code': e.code,
                'detail': _detail,
                'error': _detail,
                'membership_id': str(e.membership.id) if e.membership else None,
                'form_id': str(e.form.id) if e.form else None,
                'form_title': e.form.name if e.form else None,
            }, status=status.HTTP_400_BAD_REQUEST)
        except ValidationError as e:
            detail = e.messages[0] if hasattr(e, 'messages') and e.messages else str(e)
            is_full = 'capacity and waitlist' in detail.lower() or 'completely full' in detail.lower()
            is_pkg_mismatch = 'not included in package' in detail.lower()
            err_code = getattr(e, 'code', None) or ('CLASS_AND_WAITLIST_FULL' if is_full else ('PACKAGE_CLASS_NOT_INCLUDED' if is_pkg_mismatch else 'BOOKING_VALIDATION_ERROR'))
            resp = {
                'detail': detail,
                'code': err_code,
            }
            if err_code == 'NO_PASSPORT_INCLUDED' or 'raise a ticket' in detail.lower():
                resp['code'] = 'NO_PASSPORT_INCLUDED'
                resp['can_raise_ticket'] = True
            elif err_code == 'PASSPORT_EXHAUSTED_PURCHASE_ALLOWED' or 'purchase additional passport' in detail.lower():
                resp['code'] = 'PASSPORT_EXHAUSTED_PURCHASE_ALLOWED'
                resp['can_purchase_passport'] = True
            _capture_pulsecube_booking_failure(
                occurrence=occurrence, profile=profile, membership=active_membership,
                reason_code=resp['code'], message=detail, db_alias=alias,
            )
            return Response(resp, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        is_waitlisted = (booking.status == 'WAITLISTED')
        is_credit_ent = bool(booking.entitlement and booking.entitlement.entitlement_type == 'CREDIT_WALLET')
        consumed_units = float(
            BookingWaitlistAttendanceService._get_booking_consumed_units(
                booking, occurrence=occurrence, db_alias=alias
            )
        ) if (not is_waitlisted and not is_guest_req) else 0.0
        if is_guest_req:
            confirm_msg = f'Guest pass confirmed for {guest_name}! Booking ref: {booking.booking_number}'
        elif is_credit_ent:
            c_str = f'{consumed_units:g}'
            c_unit = 'credit' if consumed_units == 1.0 else 'credits'
            confirm_msg = f'Seat confirmed! {c_str} {c_unit} deducted. Booking ref: {booking.booking_number}'
        else:
            confirm_msg = f'Seat confirmed! 1 session credit deducted. Booking ref: {booking.booking_number}'

        return Response({
            'booking_id': str(booking.id),
            'booking_number': booking.booking_number,
            'status': booking.status,
            'booking_type': booking.booking_type,
            'is_guest_pass': bool(getattr(booking, 'is_guest_pass', False)),
            'guest_name': getattr(booking, 'guest_name', None),
            'is_credit_based': is_credit_ent,
            'credits_deducted': consumed_units,
            'waitlist_position': booking.waitlist_position if is_waitlisted else None,
            'class_name': occurrence.class_template.name,
            'branch_name': occurrence.branch.name if occurrence.branch else 'SWEAT Studio',
            'date': occurrence.occurrence_date.isoformat() if occurrence.occurrence_date else None,
            'start_at': occurrence.start_at.isoformat() if occurrence.start_at else None,
            'message': (
                confirm_msg
                if not is_waitlisted
                else f'Class is currently full. You are #{booking.waitlist_position} on the waitlist.'
            ),
        }, status=status.HTTP_201_CREATED)


class MobileMyBookingsView(APIView):
    """
    GET /api/v1/mobile/bookings/my-bookings/
    Returns user's Upcoming, Waitlisted, and Past class sessions.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)
        now = timezone.now()

        # Trigger automatic attendance lifecycle reconciliation
        try:
            from .services_bookings import BookingWaitlistAttendanceService
            # Member-scoped: the studio-wide past-trial sweep runs from the CRM attendance
            # list, not on every member's "My bookings" open.
            BookingWaitlistAttendanceService.reconcile_past_occurrences_attendance(
                user_profile=profile,
                db_alias=alias,
                include_trials=False,
            )
        except Exception:
            pass

        bookings = (
            Booking.objects.using(alias)
            .filter(user_profile=profile)
            .select_related(
                'occurrence__class_template__program__category',
                'occurrence__class_template__category',
                'occurrence__branch',
                'branch',
                'entitlement',
            )
            .prefetch_related(
                'attendance_records',
                'occurrence__trainer_assignments__trainer_profile__employee_profile__user_profile__user'
            )
            .order_by('-occurrence__start_at')
        )

        upcoming = []
        waitlisted = []
        past = []
        _policy_cache = {}

        for b in bookings:
            occ = b.occurrence
            template = occ.class_template if occ else None
            branch = occ.branch or b.branch

            # Trainer info
            trainer_name = 'SWEAT Trainer'
            if occ:
                _tas = list(occ.trainer_assignments.all())
                trainer_rec = next((a for a in _tas if a.trainer_role == 'LEAD'), None) or (_tas[0] if _tas else None)
                if trainer_rec and trainer_rec.trainer_profile and getattr(trainer_rec.trainer_profile, 'employee_profile', None):
                    emp = trainer_rec.trainer_profile.employee_profile
                    if emp.user_profile and emp.user_profile.user:
                        t_user = emp.user_profile.user
                        trainer_name = f"{t_user.first_name} {t_user.last_name}".strip()

            from .services_booking_policy import BookingPolicyService
            org = occ.class_template.category.organization if (occ and occ.class_template and occ.class_template.category) else getattr(branch, 'organization', None)
            _pk = (getattr(org, 'id', None), getattr(branch, 'id', None))
            if _pk not in _policy_cache:
                _policy_cache[_pk] = BookingPolicyService.get_effective_policy(org, branch=branch, db_alias=alias) if org else {}
            bp = _policy_cache[_pk]

            diff_minutes = int((occ.start_at - now).total_seconds() / 60) if (occ and occ.start_at) else 9999
            cutoff_hours = bp.get('cancellation_cutoff_hours', 2)
            reschedule_cutoff_hours = bp.get('rescheduling_cutoff_hours', 2)
            is_late_cancel = diff_minutes < (cutoff_hours * 60)
            is_past_reschedule_cutoff = diff_minutes < (reschedule_cutoff_hours * 60)

            att_rec = b.attendance_records.first()
            effective_status = b.status
            if b.status in ['COMPLETED', 'CONFIRMED']:
                if att_rec and att_rec.check_in_status == 'SUCCESSFUL':
                    effective_status = 'LATE' if att_rec.status in ['LATE', 'LATE_ENTRY', 'LATE_SHOW'] else 'ATTENDED'
                elif occ and occ.end_at and occ.end_at <= now:
                    effective_status = 'NO_SHOW'

            is_guest = bool(getattr(b, 'is_guest_pass', False) or b.booking_type == 'GUEST')
            item = {
                'id': str(b.id),
                'booking_number': b.booking_number,
                'occurrence_id': str(occ.id) if occ else None,
                'status': effective_status,
                'attendance_status': att_rec.status if att_rec else effective_status,
                'check_in_at': att_rec.check_in_at.isoformat() if att_rec and att_rec.check_in_at else None,
                'check_out_at': att_rec.check_out_at.isoformat() if att_rec and att_rec.check_out_at else None,
                'payment_status': getattr(b, 'payment_status', 'PAID'),
                'confirmation_status': getattr(b, 'confirmation_status', 'CONFIRMED'),
                'booking_type': b.booking_type,
                'is_guest_pass': is_guest,
                'guest_name': getattr(b, 'guest_name', None),
                'guest_phone': getattr(b, 'guest_phone', None),
                'is_credit_based': bool(not is_guest and b.entitlement and b.entitlement.entitlement_type == 'CREDIT_WALLET'),
                'credits_used': 0.0 if is_guest else float(BookingWaitlistAttendanceService._get_booking_consumed_units(b, occ, db_alias=alias)),
                'waitlist_position': b.waitlist_position,
                'class_name': template.name if template else 'Reformer Pilates',
                'category': template.category.name if template and template.category else 'Bootcamp',
                'branch_name': branch.name if branch else 'SWEAT Studio',
                'date': occ.occurrence_date.isoformat() if occ and occ.occurrence_date else None,
                'start_at': occ.start_at.isoformat() if occ and occ.start_at else None,
                'start_time': occ.start_at.isoformat() if occ and occ.start_at else None,
                'end_at': occ.end_at.isoformat() if occ and occ.end_at else None,
                'qr_pass': str(b.id),
                'duration_minutes': template.default_duration_minutes if template else 50,
                'trainer_name': trainer_name,
                'booked_at': b.booked_at.isoformat() if b.booked_at else None,
                'can_reschedule': ((b.booking_type or '').upper() == 'TRIAL') and (b.status in ['CONFIRMED', 'RESERVED', 'BOOKED']) and not is_past_reschedule_cutoff,
                'can_cancel': (b.status in ['CONFIRMED', 'RESERVED']),
                'cancellation_cutoff_hours': cutoff_hours,
                'rescheduling_cutoff_hours': reschedule_cutoff_hours,
                'is_late_cancellation': is_late_cancel,
                'late_cancellation_session_action': bp.get('late_cancellation_session_action', 'CONSUME'),
                'cancellation_fee': bp.get('late_cancellation_fee', '0.00'),
                'late_cancellation_fee': bp.get('late_cancellation_fee', '0.00'),
            }

            if b.status == 'WAITLISTED' and occ and occ.start_at >= now:
                waitlisted.append(item)
            elif b.status in ['CONFIRMED', 'RESERVED', 'BOOKED'] and occ and occ.start_at is not None:
                # Keep booking in "upcoming" until 30 minutes after the class ends,
                # so members see it throughout the session (RC-1 + RC-2 fix).
                _end = occ.end_at or (occ.start_at + timezone.timedelta(hours=1))
                if (_end + timezone.timedelta(minutes=30)) >= now:
                    upcoming.append(item)
                else:
                    past.append(item)
            else:
                past.append(item)

        # Sort upcoming by earliest start time first
        upcoming.sort(key=lambda x: x.get('start_at') or '')
        waitlisted.sort(key=lambda x: x.get('start_at') or '')

        return Response({
            'upcoming': upcoming,
            'waitlisted': waitlisted,
            'past': past,
        })


class MobileCancelBookingView(APIView):
    """
    POST /api/v1/mobile/bookings/<uuid:booking_id>/cancel/
    Cancels an upcoming class booking within cutoff window, refunds credit, and promotes waitlist.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, booking_id):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        try:
            booking = (
                Booking.objects.using(alias)
                .select_related('occurrence__class_template__category__organization', 'branch', 'user_profile')
                .get(id=booking_id)
            )
        except Booking.DoesNotExist:
            return Response({'detail': 'Booking not found.'}, status=status.HTTP_404_NOT_FOUND)

        # Security check: User can only cancel their own booking
        if booking.user_profile_id != profile.id:
            return Response({'detail': 'You can only cancel your own bookings.'}, status=status.HTTP_403_FORBIDDEN)

        if booking.status in ['CANCELLED', 'COMPLETED', 'NO_SHOW']:
            return Response({'detail': f'Booking is already {booking.status.lower()}.'}, status=status.HTTP_400_BAD_REQUEST)

        reason = request.data.get('reason', 'Member cancelled via mobile app.')

        try:
            from .services_booking_policy import BookingPolicyService
            policy_eval = BookingPolicyService.validate_member_cancellation(booking, cancelled_by_user=user, db_alias=alias)
            reason_code = 'MEMBER_LATE_CANCEL' if policy_eval['is_late'] else 'MEMBER_MOBILE_CANCEL'

            cancellation = BookingWaitlistAttendanceService.cancel_booking(
                booking=booking,
                cancelled_by_user=user,
                reason_code=reason_code,
                reason_text=reason,
                db_alias=alias,
            )
            session_action = cancellation.session_action_applied if cancellation else policy_eval['session_action']
        except ValidationError as e:
            detail = e.messages[0] if hasattr(e, 'messages') and e.messages else str(e)
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        # If this was a trial booking, keep the CRM TrialBooking + lead in sync so the member can
        # rebook. A cancelled mobile trial must flip the matching CRM TrialBooking to CANCELLED;
        # otherwise it stays BOOKED, keeps the lead at TRIAL_BOOKED, and keeps counting as a used
        # trial (trialed_program_ids reads TrialBooking status) -- which blocks rebooking.
        if (booking.booking_type or '').upper() == 'TRIAL':
            try:
                from .models_crm import TrialBooking, TrialStatusHistory
                _tbs = TrialBooking.objects.using(alias).filter(
                    user_profile=profile,
                    class_occurrence_id=booking.occurrence_id,
                ).exclude(status__in=['CANCELLED', 'ATTENDED', 'NO_SHOW'])
                for _tb in _tbs:
                    _old = _tb.status
                    _tb.status = 'CANCELLED'
                    _tb.save(using=alias, update_fields=['status'])
                    TrialStatusHistory.objects.using(alias).create(
                        trial_booking=_tb,
                        from_status=_old,
                        to_status='CANCELLED',
                        reason_code='MEMBER_APP_CANCEL',
                        changed_by_user=user,
                    )
                    _lead = _tb.lead
                    if _lead and _lead.current_status in ('TRIAL_BOOKED', 'TRIAL_CONFIRMED'):
                        _lead.current_status = 'FOLLOW_UP_PENDING'
                        _lead.save(using=alias, update_fields=['current_status'])
            except Exception as _trial_sync_err:
                logger.warning("Could not sync CRM trial cancellation for booking %s: %s", booking.id, _trial_sync_err)

        is_refunded = (session_action == 'RESTORE')
        is_guest_pass = bool(getattr(booking, 'is_guest_pass', False) or booking.booking_type == 'GUEST')
        is_credit_ent = bool(booking.entitlement and booking.entitlement.entitlement_type == 'CREDIT_WALLET')
        units_refunded = 0.0
        if is_refunded and not is_guest_pass:
            units_refunded = float(
                BookingWaitlistAttendanceService._get_booking_consumed_units(
                    booking, occurrence=booking.occurrence, db_alias=alias
                )
            )
        units_str = f"{units_refunded:g}"
        credit_unit_label = 'credit' if units_refunded == 1.0 else 'credits'

        if is_guest_pass:
            detail_msg = (
                'Guest booking cancelled. Monthly guest pass allowance restored.'
                if is_refunded
                else 'Guest booking cancelled per gym policy.'
            )
        elif is_credit_ent:
            detail_msg = (
                f'Booking cancelled. {units_str} {credit_unit_label} refunded to your passbook.'
                if is_refunded
                else 'Booking cancelled. Credits forfeited per gym policy.'
            )
        else:
            detail_msg = (
                'Booking cancelled. 1 session credit refunded to your passbook.'
                if is_refunded
                else 'Booking cancelled. Session credit forfeited per gym policy.'
            )

        # In-app notification to the member: class cancelled (+ whether the credit was restored).
        try:
            from zoneinfo import ZoneInfo
            from .models_govern import InAppNotification
            occ = booking.occurrence
            tpl = occ.class_template if occ else None
            cls_name = tpl.name if tpl else 'your class'
            org = (tpl.category.organization if (tpl and tpl.category) else None) or getattr(user, 'organization', None)
            when = ''
            if occ and occ.start_at:
                tz_name = getattr(booking.branch, 'timezone', None) or 'Asia/Kolkata'
                try:
                    when = ' on ' + occ.start_at.astimezone(ZoneInfo(tz_name)).strftime('%d %b, %I:%M %p')
                except Exception:
                    when = ''
            if is_guest_pass:
                msg = (
                    f"Guest pass booking for {cls_name}{when} has been cancelled and your monthly guest pass was restored."
                    if is_refunded
                    else f"Guest pass booking for {cls_name}{when} has been cancelled."
                )
                title = 'Guest Booking Cancelled'
            elif is_refunded:
                restored_phrase = f"{units_str} {credit_unit_label}" if is_credit_ent else "1 session credit"
                msg = f"Your {cls_name} class{when} has been cancelled and {restored_phrase} has been restored to your account."
                title = 'Class Cancelled - Credit Restored'
            else:
                msg = (f"Your {cls_name} class{when} has been cancelled. As it was within "
                       f"{policy_eval.get('cutoff_hours', 12)} hours of the start time, the session was not refunded per studio policy.")
                title = 'Class Cancelled'
            if org and user:
                InAppNotification.objects.using(alias).create(
                    organization=org,
                    user=user,
                    notification_type='BOOKING_CANCELLED',
                    title=title,
                    message=msg,
                    deep_link=f"/bookings?booking={booking.id}",
                    data={'booking_id': str(booking.id), 'refunded': is_refunded},
                )
        except Exception as _notif_err:
            logger.warning("Could not create cancellation in-app notification: %s", _notif_err)

        return Response({
            'detail': detail_msg,
            'booking_id': str(booking.id),
            'status': 'CANCELLED',
            'is_late': policy_eval['is_late'],
            'session_action': session_action,
            'session_credit_refunded': is_refunded,
            'credits_refunded': units_refunded if is_refunded else 0.0,
            'is_credit_based': is_credit_ent,
            'is_guest_pass': is_guest_pass,
            'refunded': is_refunded,
            'fee_applied': str(policy_eval['fee']),
        })


class MobileNotificationsView(APIView):
    """
    GET  /api/v1/mobile/notifications/   -> member's in-app notifications + unread count.
    POST /api/v1/mobile/notifications/   -> mark read: {"ids": [...]} or {"all": true}.
    Powers the app's notification bell/inbox (e.g. class-cancelled / credit-restored alerts).
    """
    permission_classes = [IsAuthenticated]

    def _alias(self, request):
        alias, _ = _resolve_mobile_tenant_and_db(request)
        return alias or getattr(request.user._state, 'db', None) or get_tenant_db_alias() or 'default'

    def get(self, request):
        alias = self._alias(request)
        from .models_govern import InAppNotification
        qs = InAppNotification.objects.using(alias).filter(user=request.user).order_by('-created_at')[:50]
        unread = InAppNotification.objects.using(alias).filter(user=request.user, is_read=False).count()
        items = [{
            'id': str(n.id),
            'type': n.notification_type,
            'title': n.title,
            'message': n.message,
            'is_read': n.is_read,
            'deep_link': n.deep_link,
            'data': n.data,
            'created_at': n.created_at.isoformat() if n.created_at else None,
        } for n in qs]
        return Response({'unread_count': unread, 'notifications': items})

    def post(self, request):
        alias = self._alias(request)
        from .models_govern import InAppNotification
        data = request.data or {}
        qs = InAppNotification.objects.using(alias).filter(user=request.user, is_read=False)
        if not data.get('all'):
            ids = data.get('ids') or []
            qs = qs.filter(id__in=ids)
        marked = qs.update(is_read=True, read_at=timezone.now())
        return Response({'marked_read': marked})


class MobileRescheduleBookingView(APIView):
    """
    POST /api/v1/mobile/bookings/<uuid:booking_id>/reschedule/
    Reschedules a member's own booking to another eligible class occurrence.
    Validates cutoff, verifies capacity/waitlist, transfers session credit entitlement.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, booking_id):
        # Re-enabled 2026-12-22 (management request): members may reschedule from the app,
        # subject to the booking policy (reschedule cutoff hours + max reschedules per booking).
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        try:
            booking = (
                Booking.objects.using(alias)
                .select_related('occurrence__class_template__category__organization', 'branch', 'user_profile')
                .get(id=booking_id)
            )
        except Booking.DoesNotExist:
            return Response({'detail': 'Booking not found.'}, status=status.HTTP_404_NOT_FOUND)

        if booking.user_profile_id != profile.id:
            return Response({'detail': 'You can only reschedule your own bookings.'}, status=status.HTTP_403_FORBIDDEN)

        if booking.status in ['CANCELLED', 'COMPLETED', 'NO_SHOW']:
            return Response({'detail': f'Booking is already {booking.status.lower()} and cannot be rescheduled.'}, status=status.HTTP_400_BAD_REQUEST)

        # Reschedule is permitted for TRIAL bookings only (management directive 2026-12-28).
        # Actual member sessions cannot be rescheduled from the app; mirrors the can_reschedule
        # flag in my-bookings so a direct API call cannot bypass the hidden button.
        if (booking.booking_type or '').upper() != 'TRIAL':
            return Response({'detail': 'Only trial bookings can be rescheduled.'}, status=status.HTTP_400_BAD_REQUEST)

        to_occurrence_id = request.data.get('to_occurrence_id') or request.data.get('new_occurrence_id')
        if not to_occurrence_id:
            return Response({'detail': 'to_occurrence_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            to_occurrence = (
                ClassOccurrence.objects.using(alias)
                .select_related('class_template__category__organization', 'branch')
                .get(id=to_occurrence_id)
            )
        except ClassOccurrence.DoesNotExist:
            return Response({'detail': 'Target class slot not found.'}, status=status.HTTP_404_NOT_FOUND)

        try:
            from .services_booking_policy import BookingPolicyService
            BookingPolicyService.validate_member_reschedule(booking, to_occurrence, rescheduled_by_user=user, db_alias=alias)

            new_booking = BookingWaitlistAttendanceService.reschedule_booking(
                booking=booking,
                to_occurrence=to_occurrence,
                rescheduled_by_user=user,
                reason_code='MEMBER_PORTAL_RESCHEDULE',
                reason_text=request.data.get('reason', 'Rescheduled by member via Member Portal'),
                db_alias=alias,
            )
            is_guest_resched = bool(getattr(new_booking, 'is_guest_pass', False) or new_booking.booking_type == 'GUEST')
            is_credit_resched = bool(
                not is_guest_resched and new_booking.entitlement and new_booking.entitlement.entitlement_type == 'CREDIT_WALLET'
            )
            req_credits = 0.0 if is_guest_resched else float(
                BookingWaitlistAttendanceService._get_booking_consumed_units(new_booking, to_occurrence, db_alias=alias)
            )
            if is_guest_resched:
                guest_label = getattr(new_booking, 'guest_name', None) or 'your guest'
                resched_detail = f'Guest pass for {guest_label} rescheduled successfully (0 credits charged).'
            else:
                resched_detail = 'Workout rescheduled successfully!'
            return Response({
                'detail': resched_detail,
                'booking_id': str(new_booking.id),
                'booking_number': new_booking.booking_number,
                'status': new_booking.status,
                'is_guest_pass': is_guest_resched,
                'guest_name': getattr(new_booking, 'guest_name', None),
                'is_credit_based': is_credit_resched,
                'class_name': to_occurrence.class_template.name,
                'start_at': to_occurrence.start_at.isoformat() if to_occurrence.start_at else None,
                'new_start_time': to_occurrence.start_at.isoformat() if to_occurrence.start_at else None,
                'branch_name': to_occurrence.branch.name if to_occurrence.branch else 'SWEAT Studio',
                'required_credits': req_credits,
            }, status=status.HTTP_200_OK)
        except ValidationError as e:
            detail = e.messages[0] if hasattr(e, 'messages') and e.messages else str(e)
            return Response(
                {'detail': detail, 'code': getattr(e, 'code', None) or 'RESCHEDULE_VALIDATION_ERROR'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)


class MobileQRPassView(APIView):
    """
    GET /api/v1/mobile/bookings/<uuid:booking_id>/qr-pass/
    GET /api/v1/mobile/qr-pass/
    Generates a cryptographically signed, verified QR pass token for turnstile / reception scanning
    strictly ON-DEMAND when within the admin-configured activation window.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, booking_id=None):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from .services_access_control import (
            generate_compact_qr_token,
            generate_booking_qr_token,
            hash_qr_token,
        )
        from .services_booking_policy import BookingPolicyService
        from .models_attendance import AccessPass, AttendanceRecord
        from .models_org import Organization
        from zoneinfo import ZoneInfo

        now = timezone.now()

        # 1. Resolve target booking. The booking_id is used only as a HINT: if it is valid AND belongs
        #    to this member, use it; otherwise fall back to the member's nearest upcoming/active confirmed
        #    booking below. This keeps the turnstile QR working when the app sends a stale / wrong /
        #    duplicate-account booking id (previously returned 404 "not found" or 403 "access denied").
        booking = None
        if booking_id:
            try:
                booking = (
                    Booking.objects.using(alias)
                    .select_related('occurrence__class_template', 'branch__organization', 'user_profile')
                    .get(id=booking_id)
                )
            except Booking.DoesNotExist:
                booking = None
            if booking is not None and booking.user_profile_id != profile.id:
                booking = None

        if booking is None:
            # Query candidate bookings that are upcoming or currently in session (no restrictive today_end cutoff)
            candidate_bookings = (
                Booking.objects.using(alias)
                .select_related('occurrence__class_template', 'branch__organization', 'user_profile')
                .filter(
                    user_profile=profile,
                    status__in=['CONFIRMED', 'ATTENDED'],
                    occurrence__start_at__gte=now - timedelta(hours=2),
                )
                .order_by('occurrence__start_at')
            )

            booking = candidate_bookings.first()
            if not booking:
                return Response({
                    'has_booking': False,
                    'is_active': False,
                    'status': 'NO_BOOKING',
                    'detail': 'No upcoming class session scheduled. Please reserve a class session to generate your turnstile access key.',
                }, status=status.HTTP_200_OK)

        # 2. Basic booking status validation
        if booking.status in ('CANCELLED', 'NO_SHOW'):
            return Response({
                'has_booking': False,
                'is_active': False,
                'status': booking.status,
                'detail': f'This booking has been {booking.status.lower()}. Access pass cannot be generated.',
            }, status=status.HTTP_200_OK)

        # If attendance is already complete (member checked out or session finalized)
        att = AttendanceRecord.objects.using(alias).filter(booking=booking).first()
        if att and att.attendance_completed:
            return Response({
                'has_booking': True,
                'is_active': False,
                'status': 'EXPIRED',
                'detail': 'Workout attendance has completed. Access pass has expired.',
            }, status=status.HTTP_200_OK)

        occ = booking.occurrence
        if not occ or not occ.start_at:
            return Response({
                'has_booking': False,
                'is_active': False,
                'status': 'INVALID',
                'detail': 'No class occurrence schedule associated with booking.',
            }, status=status.HTTP_400_BAD_REQUEST)

        # 3. Resolve Admin-Configured QR Activation Window (default: 20 minutes)
        org = None
        if booking.branch and booking.branch.organization:
            org = booking.branch.organization
        elif profile.organization:
            org = profile.organization
        else:
            org = Organization.objects.using(alias).filter(status='ACTIVE').first()

        policy = BookingPolicyService.get_effective_policy(
            org,
            branch=booking.branch,
            db_alias=alias,
        )
        qr_activation_minutes = int(policy.get('qr_activation_minutes_before_class', 20) or 20)

        # 4. Calculate timing boundaries
        start_at = occ.start_at
        duration = occ.class_template.default_duration_minutes if (occ.class_template and occ.class_template.default_duration_minutes) else 50
        end_at = occ.end_at or (start_at + timedelta(minutes=duration))
        activation_time = start_at - timedelta(minutes=qr_activation_minutes)

        # Format local times cleanly for human presentation
        tz_str = (booking.branch.timezone if (booking.branch and booking.branch.timezone) else None) or 'Asia/Kolkata'
        try:
            branch_tz = ZoneInfo(tz_str)
        except Exception:
            branch_tz = ZoneInfo('Asia/Kolkata')

        local_start = start_at.astimezone(branch_tz)
        local_act = activation_time.astimezone(branch_tz)
        start_str = local_start.strftime('%I:%M %p').lstrip('0')
        act_str = local_act.strftime('%I:%M %p').lstrip('0')
        date_str = local_start.strftime('%a, %b %d')

        # 5. EARLY REQUEST: Before Activation Window Opens
        # Demand-driven requirement: Do NOT generate a QR code in advance or queue it.
        if now < activation_time:
            return Response({
                'has_booking': True,
                'is_active': False,
                'status': 'EARLY',
                'booking_id': str(booking.id),
                'booking_number': booking.booking_number,
                'class_name': occ.class_template.name if occ and occ.class_template else 'SWEAT Session',
                'branch_name': booking.branch.name if booking.branch else 'SWEAT Studio',
                'start_at': start_at.isoformat(),
                'activation_time': activation_time.isoformat(),
                'activation_minutes_before': qr_activation_minutes,
                'formatted_start_time': f"{start_str} ({date_str})",
                'formatted_activation_time': act_str,
                'detail': (
                    f"Your QR code isn't available yet. Your class starts at {start_str}. "
                    f"Your turnstile access QR code will become available at {act_str} "
                    f"({qr_activation_minutes} minutes before class). Please return at that time to generate your QR code."
                ),
            }, status=status.HTTP_200_OK)

        # 6. EXPIRED REQUEST: 15+ minutes after session conclusion
        if (end_at + timedelta(minutes=15)) < now:
            return Response({
                'has_booking': True,
                'is_active': False,
                'status': 'EXPIRED',
                'detail': 'Class session has concluded. Access pass has expired.',
            }, status=status.HTTP_200_OK)

        # 7. ACTIVE WINDOW: activation_time <= now <= (end_at + 15m)
        # Generate on-demand 22-character cryptographic Base62 token and upsert AccessPass
        start_ts = int(start_at.timestamp())
        valid_until_ts = start_ts + 7200
        valid_from_dt = activation_time
        valid_until_dt = (end_at + timedelta(minutes=60))

        qr_display_token = generate_booking_qr_token(booking.id, settings.SECRET_KEY)
        t_hash = hash_qr_token(qr_display_token)

        existing_pass = AccessPass.objects.using(alias).filter(booking=booking).first()
        if existing_pass and existing_pass.status == 'CANCELLED':
            return Response({
                'has_booking': False,
                'is_active': False,
                'status': 'CANCELLED',
                'detail': 'This booking access pass has been cancelled.',
            }, status=status.HTTP_200_OK)

        if existing_pass and existing_pass.status == 'CONSUMED_EXITED':
            return Response({
                'has_booking': True,
                'is_active': False,
                'status': 'EXPIRED',
                'detail': 'Workout attendance has completed. Access pass has expired.',
            }, status=status.HTTP_200_OK)

        if existing_pass and existing_pass.status == 'CONSUMED_ENTERED':
            # Member already checked in — preserve CONSUMED_ENTERED so Exit scan works cleanly
            pass_obj = existing_pass
            pass_obj.valid_until = valid_until_dt
            pass_obj.updated_at = now
            pass_obj.save(using=alias, update_fields=['valid_until', 'updated_at'])
            response_status = 'COMPLETED'
        else:
            pass_obj, _ = AccessPass.objects.using(alias).update_or_create(
                booking=booking,
                defaults={
                    'user_profile': profile,
                    'branch': booking.branch,
                    'token_hash': t_hash,
                    'pass_type': 'CLASS_BOOKING',
                    'valid_from': valid_from_dt,
                    'valid_until': valid_until_dt,
                    'status': 'ACTIVE',
                    'updated_at': now,
                }
            )
            response_status = 'ACTIVE'

        # Push the QR token to the physical turnstile terminals so the camera
        # scan fires an AccessControl event that the daemon can receive.
        # This runs in a background thread to keep API response fast (<100ms).
        # Only runs when studio terminals are reachable (studio Wi-Fi).
        _push_qr_to_studio_terminals(
            pass_id=str(pass_obj.id),
            display_name=f"{user.first_name} {user.last_name}".strip() or profile.member_number or "SWEAT Member",
            qr_token=qr_display_token,
            branch=booking.branch,
            category_code=(
                occ.class_template.category.code
                if occ and occ.class_template and getattr(occ.class_template, 'category', None)
                else ''
            ),
            db_alias=alias,
        )

        # Construct legacy signed payload for backwards compatibility
        pass_data = {
            'bid': str(booking.id),
            'bno': booking.booking_number,
            'uid': str(user.id),
            'mno': profile.member_number or 'MEMBER',
            'name': f"{user.first_name} {user.last_name}".strip(),
            'class': occ.class_template.name if occ and occ.class_template else 'SWEAT Session',
            'branch': booking.branch.name if booking.branch else 'SWEAT Studio',
            'status': booking.status,
            'exp': valid_until_ts,
        }

        raw_str = json.dumps(pass_data, separators=(',', ':'))
        sig = hmac.new(settings.SECRET_KEY.encode('utf-8'), raw_str.encode('utf-8'), hashlib.sha256).hexdigest()[:16]
        token = f"{base64.urlsafe_b64encode(raw_str.encode()).decode().rstrip('=')}.{sig}"

        return Response({
            'has_booking': True,
            'is_active': True,
            'status': response_status,
            'pass_status': pass_obj.status,
            'pass_id': str(pass_obj.id),
            'booking_id': str(booking.id),
            'booking_number': booking.booking_number,
            'qr_token': qr_display_token,
            'compact_token': qr_display_token,
            'qr_payload': qr_display_token,
            'legacy_signed_token': token,
            'member_name': f"{user.first_name} {user.last_name}".strip(),
            'member_number': profile.member_number,
            'class_name': pass_data['class'],
            'branch_name': pass_data['branch'],
            'start_at': start_at.isoformat(),
            'activation_time': activation_time.isoformat(),
            'activation_minutes_before': qr_activation_minutes,
            'booking_status': booking.status,
            'valid_from': valid_from_dt.isoformat(),
            'valid_until': valid_until_dt.isoformat(),
            'pass_type': 'CLASS_BOOKING',
        })


# ============================================================================
# 4. Memberships, Class Packs & Payments Views
# ============================================================================

class MobilePackagesView(APIView):
    """
    GET /api/v1/mobile/packages/
    Catalog of available session packs (1 Session, 12 Sessions, 36 Sessions, Unlimited, etc.)
    with prices, validity days, program details, and offer badges.
    Supports ?branch_id= and ?program_id= filters.
    """
    permission_classes = [AllowAny]

    def get(self, request):
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            return Response([], status=status.HTTP_200_OK)

        branch_id = request.query_params.get('branch_id')
        program_id = request.query_params.get('program_id')

        packages = (
            Package.objects.using(alias)
            .filter(status='ACTIVE')
            .select_related('program')
            .prefetch_related('versions__prices', 'versions__entitlement_definitions')
            .order_by('created_at')
        )

        if program_id:
            packages = packages.filter(program_id=program_id)

        from .services_bookings import BookingWaitlistAttendanceService

        results = []
        for pkg in packages:
            latest_version = pkg.versions.filter(status='ACTIVE').order_by('-version_number').first()
            if not latest_version:
                continue
            if (
                getattr(latest_version, 'is_trial', False)
                or getattr(latest_version, 'is_trial_package', False)
                or getattr(latest_version, 'only_for_trial', False)
            ):
                continue
            if getattr(latest_version, 'show_on_app', True) is False:
                continue

            # Price lookup & Branch availability check
            prices = latest_version.prices.filter(status='ACTIVE')
            if branch_id:
                from .models_catalog import PackageBranchAvailability, ProgramBranchAvailability
                has_avail_rules = PackageBranchAvailability.objects.using(alias).filter(package=pkg).exists()
                if has_avail_rules:
                    is_avail = PackageBranchAvailability.objects.using(alias).filter(
                        package=pkg, branch_id=branch_id, status='ENABLED'
                    ).exists()
                    if not is_avail:
                        continue
                elif pkg.program:
                    has_prog_rules = ProgramBranchAvailability.objects.using(alias).filter(program=pkg.program).exists()
                    if has_prog_rules and not ProgramBranchAvailability.objects.using(alias).filter(
                        program=pkg.program, branch_id=branch_id, is_active=True
                    ).exists():
                        continue

                branch_price = prices.filter(branch_id=branch_id).first()
                price_obj = branch_price or prices.filter(branch__isnull=True).first()
            else:
                price_obj = prices.filter(branch__isnull=True).first() or prices.first()

            if not price_obj:
                continue

            # Entitlement / Credit / Session lookup. Prefer CREDIT_WALLET when configured, else base non-passport entitlement.
            _edefs = list(latest_version.entitlement_definitions.all())
            credit_edef = next(
                (e for e in _edefs if str(getattr(e, 'entitlement_type', '') or '').upper() == 'CREDIT_WALLET'),
                None,
            )
            ent_def = credit_edef or next(
                (e for e in _edefs
                 if 'CROSS' not in str(getattr(e, 'entitlement_type', '') or '').upper()
                 and 'PASSPORT' not in str(getattr(e, 'entitlement_type', '') or '').upper()),
                None,
            ) or (_edefs[0] if _edefs else None)
            is_credit_based = bool(credit_edef)
            is_unlimited = bool(ent_def and getattr(ent_def, 'is_unlimited', False))
            raw_units = getattr(ent_def, 'allocated_units', None) or getattr(ent_def, 'total_units', None) if ent_def else None
            if is_unlimited:
                session_count = 0
                credit_count = None
            elif raw_units is not None:
                credit_count = float(round(float(raw_units), 2))
                session_count = int(credit_count)
            else:
                credit_count = 12.0 if is_credit_based else None
                session_count = 12

            # Unit label for the app to render alongside the count (e.g. "300 Credit") so it never
            # has to hardcode "classes". A pack with any CREDIT_WALLET entitlement (Elite) spends a
            # universal credit; everything else is session-based.
            _has_credit_wallet = any(
                str(getattr(e, 'entitlement_type', '') or '').upper() == 'CREDIT_WALLET' for e in _edefs
            )
            unit_label = 'Credit' if _has_credit_wallet else 'Session'

            base_dec, tax_pct_dec, _, final_dec, prices_inc_tax = _resolve_package_price_totals(price_obj)
            base_price = float(base_dec)
            tax_pct = float(tax_pct_dec)
            final_price = float(final_dec)

            badge = ''
            if is_credit_based:
                badge = 'ELITE ACCESS'
            elif not is_unlimited:
                if session_count >= 36:
                    badge = 'BEST VALUE'
                elif session_count == 12:
                    badge = 'MOST POPULAR'
                elif session_count == 1:
                    badge = 'DROP-IN'

            _pkg_prog_name = pkg.program.name if pkg.program else ''
            _pkg_disp_name = format_program_package_name(_pkg_prog_name, pkg.name)
            perks_cfg = BookingWaitlistAttendanceService.get_package_version_perks(latest_version, db_alias=alias)
            results.append({
                'id': str(pkg.id),
                'package_version_id': str(latest_version.id),
                'price_id': str(price_obj.id),
                'name': pkg.name,
                'display_name': _pkg_disp_name,
                'display_package_name': _pkg_disp_name,
                'code': pkg.code,
                'description': latest_version.description_snapshot or getattr(pkg, 'description', '') or 'All-access studio membership package.',
                'program_id': str(pkg.program_id) if pkg.program_id else None,
                'program_name': _pkg_prog_name,
                'program_code': pkg.program.code if pkg.program else '',
                'is_credit_based': is_credit_based,
                'consumption_mode': 'CREDIT' if is_credit_based else 'SESSION',
                'credits': credit_count,
                'sessions': 'Unlimited' if is_unlimited else session_count,
                'session_count': None if is_unlimited else session_count,
                'unit_label': unit_label,
                'unit_label_plural': unit_label if unit_label == 'Credit' else unit_label + 's',
                'is_unlimited': is_unlimited,
                'validity_days': latest_version.validity_days or 90,
                'base_price': base_price,
                'tax_percent': tax_pct,
                'prices_include_tax': prices_inc_tax,
                'final_price': final_price,
                'currency': price_obj.currency or 'INR',
                'badge': badge,
                'perks': perks_cfg,
            })

        return Response(results)



class MobileMyCreditsView(APIView):
    """
    GET /api/v1/mobile/my-credits/
    Active session credit balance, validity countdown, and near-expiry renewal status.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        today = timezone.now().date()
        memberships = (
            Membership.objects.using(alias)
            .filter(
                user_profile=profile,
            )
            .select_related('package', 'package__program', 'program', 'package_version')
            .prefetch_related('entitlements')
            .order_by('-created_at')
        )

        from .services_bookings import BookingWaitlistAttendanceService

        # One-time start-date-change fee (fresh-date policy); surfaced on upcoming packs.
        from .models_govern import OrganizationSettings as _OrgSettingsSDC
        _os_sdc = _OrgSettingsSDC.objects.using(alias).first()
        _sdc_cfg = (getattr(_os_sdc, 'membership_config', {}) or {}).get('start_date_change', {}) or {}
        _sdc_fee = float(Decimal(str(_sdc_cfg.get('fee', '199.00') or '199.00')))

        packs = []
        total_remaining_credits = 0.0
        active_remaining_credits = 0.0
        frozen_remaining_credits = 0.0
        gp_limit = 0
        gp_used = 0
        passport_total = [0.0, 0.0, 0.0]  # allocated, used, remaining over ACTIVE packs
        passport_unlimited = False

        for m in memberships:
            # Hide UNPAID memberships. A PENDING_PAYMENT membership is a purchase that was
            # started but never paid (its order is PENDING_PAYMENT with nothing paid); it is not
            # a pack the member owns. Surfacing it makes the app list a package the member never
            # bought (e.g. an Elite-only member seeing a phantom "Recovery" plan in the program
            # switcher). On any payment the system flips the membership to ACTIVE, so a paid or
            # partially-paid pack is never left at PENDING_PAYMENT and is unaffected by this skip.
            if m.status == 'PENDING_PAYMENT':
                continue
            _all_ents = list(m.entitlements.all())
            entitlements = _primary_entitlements(_all_ents)
            _passport = _passport_summary(_all_ents)
            allocated = round(sum(float(e.allocated_units or 0.0) for e in entitlements), 2)
            consumed = round(sum(float(e.consumed_units or 0.0) for e in entitlements), 2)
            remaining = round(max(0.0, allocated - consumed), 2)
            is_unlimited = any(e.is_unlimited for e in entitlements)
            # Passport is a cap INSIDE the pack's sessions (a cross-branch booking uses 1 passport
            # + 1 pack session), so the member can never use more passport than the pack has left.
            if _passport['enabled'] and not is_unlimited:
                if _passport['is_unlimited']:
                    _passport['remaining'] = _int_if_whole(remaining)
                else:
                    _passport['remaining'] = _int_if_whole(min(float(_passport['remaining']), remaining))
            is_credit_m = any(getattr(e, 'entitlement_type', '') == 'CREDIT_WALLET' for e in entitlements)
            days_left = max(0, (m.end_date - today).days) if m.end_date else 0
            # Elite / credit packs book at ANY branch with their credits (no passport check in
            # booking), so all remaining credits are usable cross-branch.
            _passport['all_branches'] = bool(is_credit_m)
            if is_credit_m:
                _passport.update({
                    'enabled': True,
                    'is_unlimited': is_unlimited,
                    'allocated': 'Unlimited' if is_unlimited else _int_if_whole(allocated),
                    'used': _int_if_whole(consumed),
                    'remaining': 'Unlimited' if is_unlimited else _int_if_whole(remaining),
                })

            # Distinguish active vs upcoming future renewals vs expired/cancelled memberships
            effective_status = m.status
            if m.status == 'ACTIVE' and m.end_date and m.end_date < today:
                effective_status = 'EXPIRED'
            elif m.status == 'ACTIVE' and m.start_date and m.start_date > today:
                effective_status = 'UPCOMING'

            # Over-allocated Bootcamp mega-pack (staff gave >144 base sessions): once expired it is
            # hidden from the app (no extend/reactivation business). `allocated` here is the de-duped
            # home-session total (passport is excluded by _primary_entitlements), so the check is on
            # base sessions only, never base + passport.
            _mp_prog = m.program or (m.package.program if m.package else None)
            _mp_restricted = _is_megapack_restricted(_mp_prog, allocated)
            if _mp_restricted and effective_status == 'EXPIRED':
                continue

            # Hide EXPIRED free-trial packs. A free trial is never booked from or reactivated, and
            # surfacing it makes the member app pick it as a program's booking context over an active
            # Elite/credit wallet (e.g. an Elite member opening Bootcamp saw "BOOTCAMP - TRIAL SESSION /
            # no credits" instead of their Elite credits).
            _pv = m.package_version
            _is_trial_pack = bool(
                getattr(_pv, 'is_trial', False)
                or getattr(_pv, 'is_trial_package', False)
                or getattr(_pv, 'only_for_trial', False)
            )
            if _is_trial_pack and effective_status == 'EXPIRED':
                continue

            if effective_status in ('ACTIVE', 'FROZEN') and not is_unlimited:
                total_remaining_credits = round(total_remaining_credits + remaining, 2)
                if effective_status == 'ACTIVE':
                    active_remaining_credits = round(active_remaining_credits + remaining, 2)
                elif effective_status == 'FROZEN':
                    frozen_remaining_credits = round(frozen_remaining_credits + remaining, 2)

            _m_prog = m.program or (m.package.program if m.package else None)
            _m_prog_name = _m_prog.name if _m_prog else ''
            _m_pkg_name = m.package.name if m.package else ''
            _m_disp = format_program_package_name(_m_prog_name, _m_pkg_name)
            _m_perks = BookingWaitlistAttendanceService.get_membership_effective_perks(m, db_alias=alias)
            _m_guest = (
                BookingWaitlistAttendanceService.get_member_guest_pass_summary(m, db_alias=alias)
                if effective_status == 'ACTIVE'
                else {'enabled': False, 'limit': _m_perks.get('guest_passes_per_month', 0), 'used': 0, 'remaining': 0}
            )
            if effective_status == 'ACTIVE' and _m_guest.get('enabled'):
                gp_limit += _m_guest.get('limit', 0)
                gp_used += _m_guest.get('used', 0)

            packs.append({
                'membership_id': str(m.id),
                'package_name': _m_disp,
                'raw_package_name': _m_pkg_name,
                'program_name': _m_prog_name,
                'display_package_name': _m_disp,
                'status': effective_status,
                'is_frozen': effective_status == 'FROZEN',
                'is_bookable': effective_status == 'ACTIVE',
                'is_credit_based': is_credit_m,
                'allocated_sessions': allocated,
                'consumed_sessions': consumed,
                'remaining_sessions': 'Unlimited' if is_unlimited else remaining,
                'is_unlimited': is_unlimited,
                'start_date': m.start_date.isoformat() if m.start_date else None,
                'end_date': m.end_date.isoformat() if m.end_date else None,
                'days_remaining': days_left,
                'near_expiry': effective_status == 'ACTIVE' and (days_left <= 7 or (not is_unlimited and remaining <= 2)),
                'can_renew': effective_status in ('ACTIVE', 'EXPIRED'),
                'is_extension_restricted': _mp_restricted,
                'can_extend': not _mp_restricted,
                'extension_message': (MEGAPACK_EXTENSION_BLOCK_MSG if _mp_restricted else ''),
                'is_fresh_upcoming': effective_status == 'UPCOMING',
                'can_change_start_date': effective_status == 'UPCOMING' and consumed == 0,
                'start_date_change_fee': _sdc_fee,
                'perks': _m_perks,
                'guest_passes': _m_guest,
                'passport': _passport,
            })
            if effective_status == 'ACTIVE' and _passport['enabled']:
                if _passport['remaining'] == 'Unlimited':
                    passport_unlimited = True
                else:
                    if _passport['allocated'] != 'Unlimited':
                        passport_total[0] += float(_passport['allocated'])
                    passport_total[1] += float(_passport['used'])
                    passport_total[2] += float(_passport['remaining'])

        total_remaining_credits = int(total_remaining_credits) if total_remaining_credits == int(total_remaining_credits) else total_remaining_credits
        active_remaining_credits = int(active_remaining_credits) if active_remaining_credits == int(active_remaining_credits) else active_remaining_credits
        frozen_remaining_credits = int(frozen_remaining_credits) if frozen_remaining_credits == int(frozen_remaining_credits) else frozen_remaining_credits

        # Loyalty & Reward Points Account
        from .models_rewards import RewardAccount
        from .services_rewards import ReferralRewardService
        reward_acc = RewardAccount.objects.using(alias).filter(user_profile=profile).first()
        org = getattr(user, 'organization', None) or (profile.user.organization if hasattr(profile, 'user') else None)
        reward_cfg = ReferralRewardService.get_reward_config(organization=org, db_alias=alias)

        pts_balance = float(reward_acc.points_balance) if (reward_acc and reward_acc.points_balance > 0) else 0.0
        credit_balance = float(reward_acc.credit_balance) if (reward_acc and reward_acc.credit_balance > 0) else 0.0
        lifetime_earned = float(reward_acc.lifetime_earned) if (reward_acc and reward_acc.lifetime_earned > 0) else 0.0
        lifetime_redeemed = float(reward_acc.lifetime_redeemed) if (reward_acc and reward_acc.lifetime_redeemed > 0) else 0.0
        point_value = float(reward_cfg['point_value_rupees'])

        rewards_wallet = {
            'points_balance': pts_balance,
            'credit_balance': credit_balance,
            'points_monetary_value': pts_balance * point_value,
            'lifetime_earned': lifetime_earned,
            'lifetime_redeemed': lifetime_redeemed,
            'earn_rate_rupees': reward_cfg['earn_rate_rupees'],
            'points_per_rate': reward_cfg['points_per_rate'],
            'point_value_rupees': point_value,
            'is_enabled': reward_cfg['is_enabled'],
        }

        # Show the member's current plan first: active, then frozen, then the rest.
        # Within each group, the plan ending latest comes first.
        status_rank = {'ACTIVE': 0, 'FROZEN': 1}
        packs.sort(key=lambda p: p['end_date'] or '', reverse=True)
        packs.sort(key=lambda p: status_rank.get(p['status'], 2))
        active_packs_count = sum(1 for p in packs if p['status'] == 'ACTIVE')
        frozen_packs_count = sum(1 for p in packs if p['status'] == 'FROZEN')

        return Response({
            'total_credits_available': total_remaining_credits,
            'active_credits': active_remaining_credits,
            'frozen_credits': frozen_remaining_credits,
            'active_packs_count': active_packs_count,
            'frozen_packs_count': frozen_packs_count,
            'guest_passes': {
                'enabled': gp_limit > 0,
                'limit': gp_limit,
                'used': gp_used,
                'remaining': max(0, gp_limit - gp_used),
            },
            'passport': {
                'enabled': passport_unlimited or passport_total[0] > 0 or passport_total[2] > 0,
                'is_unlimited': passport_unlimited,
                'allocated': 'Unlimited' if passport_unlimited else _int_if_whole(passport_total[0]),
                'used': _int_if_whole(passport_total[1]),
                'remaining': 'Unlimited' if passport_unlimited else _int_if_whole(passport_total[2]),
                'all_branches': any(p['passport'].get('all_branches') for p in packs if p['status'] == 'ACTIVE'),
            },
            'packs': packs,
            'rewards_wallet': rewards_wallet,
            'reward_points': rewards_wallet,
        })


class MobileRewardWalletView(APIView):
    """
    GET /api/v1/mobile/rewards/wallet/
    Returns member's reward points balance, redemption value, policy config, and recent transactions.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from .models_rewards import RewardAccount, RewardLedger
        from .services_rewards import ReferralRewardService

        reward_acc = RewardAccount.objects.using(alias).filter(user_profile=profile).first()
        org = getattr(user, 'organization', None) or (profile.user.organization if hasattr(profile, 'user') else None)
        reward_cfg = ReferralRewardService.get_reward_config(organization=org, db_alias=alias)

        pts_balance = float(reward_acc.points_balance) if (reward_acc and reward_acc.points_balance > 0) else 0.0
        credit_balance = float(reward_acc.credit_balance) if (reward_acc and reward_acc.credit_balance > 0) else 0.0
        lifetime_earned = float(reward_acc.lifetime_earned) if (reward_acc and reward_acc.lifetime_earned > 0) else 0.0
        lifetime_redeemed = float(reward_acc.lifetime_redeemed) if (reward_acc and reward_acc.lifetime_redeemed > 0) else 0.0
        point_value = float(reward_cfg['point_value_rupees'])

        # Recent transactions
        recent_entries = []
        if reward_acc:
            ledgers = RewardLedger.objects.using(alias).filter(
                reward_account=reward_acc
            ).order_by('-created_at')[:20]

            for entry in ledgers:
                recent_entries.append({
                    'id': str(entry.id),
                    'transaction_type': entry.transaction_type,
                    'reward_type': entry.reward_type,
                    'quantity': float(entry.quantity),
                    'reason_code': entry.reason_code or '',
                    'reason': entry.reason or '',
                    'balance_after': float(entry.balance_after),
                    'order_id': str(entry.order_id) if entry.order_id else None,
                    'created_at': entry.created_at.isoformat() if entry.created_at else None,
                })

        return Response({
            'points_balance': pts_balance,
            'credit_balance': credit_balance,
            'points_monetary_value': pts_balance * point_value,
            'lifetime_earned': lifetime_earned,
            'lifetime_redeemed': lifetime_redeemed,
            'status': reward_acc.status if reward_acc else 'ACTIVE',
            'earn_rate_rupees': reward_cfg['earn_rate_rupees'],
            'points_per_rate': reward_cfg['points_per_rate'],
            'point_value_rupees': point_value,
            'is_enabled': reward_cfg['is_enabled'],
            'recent_activity': recent_entries,
        })


class MobileRewardHistoryView(APIView):
    """
    GET /api/v1/mobile/rewards/history/
    Paginated or listed transaction ledger for loyalty reward points and wallet credits.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from .models_rewards import RewardAccount, RewardLedger

        reward_acc = RewardAccount.objects.using(alias).filter(user_profile=profile).first()
        if not reward_acc:
            return Response({'count': 0, 'results': []})

        limit = min(int(request.query_params.get('limit', 50)), 100)
        ledgers = RewardLedger.objects.using(alias).filter(
            reward_account=reward_acc
        ).order_by('-created_at')[:limit]

        results = []
        for entry in ledgers:
            results.append({
                'id': str(entry.id),
                'transaction_type': entry.transaction_type,
                'reward_type': entry.reward_type,
                'quantity': float(entry.quantity),
                'reason_code': entry.reason_code or '',
                'reason': entry.reason or '',
                'balance_after': float(entry.balance_after),
                'order_id': str(entry.order_id) if entry.order_id else None,
                'created_at': entry.created_at.isoformat() if entry.created_at else None,
            })

        return Response({
            'count': len(results),
            'results': results,
        })



class MobileDiscountCouponsView(APIView):
    """
    GET /api/v1/mobile/coupons/
    Returns active promo and discount codes for the mobile app checkout & package discovery.
    Public / AllowAny so guests and authenticated members can browse active offers.
    """
    permission_classes = [AllowAny]

    def get(self, request):
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(getattr(request, 'user', None), '_state', None)
            alias = getattr(alias, 'db', None) or get_tenant_db_alias() or 'default'

        now = timezone.now()
        req_package_id = request.query_params.get('package_id')
        req_branch_id = request.query_params.get('branch_id')
        req_subtotal = request.query_params.get('subtotal')
        req_order_type = (request.query_params.get('order_type') or '').strip().upper() or None
        req_member_id = request.query_params.get('member_id') or request.query_params.get('user_profile_id') or request.query_params.get('user_id')

        # Authoritative member profile and lifecycle state resolution
        profile = DiscountCouponEngineService.resolve_authoritative_member_profile(
            req_member_id, request_user=request.user, db_alias=alias
        )

        member_lifecycle = None
        if profile:
            member_lifecycle = DiscountCouponEngineService.get_member_lifecycle_state(profile, alias)
        elif req_order_type in ('NEW_MEMBERSHIP', 'NEW_PACKAGE', 'LEAD_CONVERSION', 'CONVERT_LEAD'):
            member_lifecycle = 'NEW'
        elif req_member_id:
            from .models_crm import Lead as _LeadRef
            if _LeadRef.objects.using(alias).filter(id=req_member_id).exists():
                member_lifecycle = 'NEW'

        req_program_id = None
        if req_package_id:
            from .models_catalog import Package as _PkgRef
            req_program_id = _PkgRef.objects.using(alias).filter(id=req_package_id).values_list('program_id', flat=True).first()
        codes = (
            DiscountCode.objects.using(alias)
            .filter(
                status='ACTIVE',
                campaign__status='ACTIVE',
                campaign__valid_from__lte=now,
            )
            .filter(
                models.Q(campaign__valid_until__isnull=True) | models.Q(campaign__valid_until__gte=now)
            )
            .select_related('campaign', 'branch', 'package')
            .order_by('code')
        )

        results = []
        for c in codes:
            camp = c.campaign
            if isinstance(camp.configuration, dict) and camp.configuration.get('hidden'):
                continue
            if not camp.is_currently_valid():
                continue
            if camp.usage_limit:
                paid_cnt = DiscountRedemption.objects.using(alias).filter(
                    campaign=camp, order__status='PAID'
                ).count()
                if paid_cnt >= camp.usage_limit:
                    continue
            if camp.per_user_limit and profile:
                user_paid_cnt = DiscountRedemption.objects.using(alias).filter(
                    campaign=camp, user_profile=profile, order__status='PAID'
                ).count()
                if user_paid_cnt >= camp.per_user_limit:
                    continue
            _cfg = camp.configuration if isinstance(camp.configuration, dict) else {}
            if req_package_id:
                _code_pkg_id = str(c.package_id) if c.package_id else None
                _cfg_pkg_ids = [str(x) for x in _cfg.get('package_ids', []) if x] if isinstance(_cfg.get('package_ids'), list) else []
                _cfg_single_pkg_id = str(_cfg.get('package_id')) if (_cfg.get('package_id') and not _cfg_pkg_ids) else None
                _allowed_pkgs = [_code_pkg_id] if _code_pkg_id else (_cfg_pkg_ids if _cfg_pkg_ids else ([_cfg_single_pkg_id] if _cfg_single_pkg_id else []))
                _cfg_program_ids = [str(x) for x in _cfg.get('program_ids', []) if x] if isinstance(_cfg.get('program_ids'), list) else []

                pkg_matches = True
                if _allowed_pkgs and str(req_package_id) not in _allowed_pkgs:
                    pkg_matches = False
                if _cfg_program_ids and (not req_program_id or str(req_program_id) not in _cfg_program_ids):
                    pkg_matches = False

                if not pkg_matches:
                    continue
            if req_branch_id:
                _code_branch_id = str(c.branch_id) if c.branch_id else None
                _cfg_branch_ids = [str(x) for x in _cfg.get('branch_ids', []) if x] if isinstance(_cfg.get('branch_ids'), list) else []
                _cfg_single_branch_id = str(_cfg.get('branch_id')) if (_cfg.get('branch_id') and not _cfg_branch_ids) else None
                _allowed_branches = [_code_branch_id] if _code_branch_id else (_cfg_branch_ids if _cfg_branch_ids else ([_cfg_single_branch_id] if _cfg_single_branch_id else []))
                if _allowed_branches and str(req_branch_id) not in _allowed_branches:
                    continue
            if req_subtotal:
                try:
                    subtotal_val = float(req_subtotal)
                    if camp.minimum_order_amount and subtotal_val < float(camp.minimum_order_amount):
                        continue
                except (ValueError, TypeError):
                    pass
            _camp_scope = str(_cfg.get('eligibility_scope', 'GLOBAL')).strip().upper()
            if _camp_scope == 'TARGET_PROGRAM' and req_program_id and profile:
                effective_lifecycle = DiscountCouponEngineService.get_member_lifecycle_state(
                    profile, alias, target_program_id=req_program_id
                )
            else:
                effective_lifecycle = member_lifecycle or 'NEW'

            if req_order_type:
                _aots = _cfg.get('order_types') if isinstance(_cfg.get('order_types'), list) else None
                if _aots and not DiscountCouponEngineService.matches_order_type(req_order_type, _aots):
                    continue
            elif profile:
                _aots = _cfg.get('order_types') if isinstance(_cfg.get('order_types'), list) else None
                if _aots:
                    derived_ot = 'RENEWAL' if effective_lifecycle == 'ACTIVE' else ('REJOIN' if effective_lifecycle == 'EXPIRED' else ('NEW_PACKAGE' if (_camp_scope == 'TARGET_PROGRAM' and req_program_id) else 'NEW_MEMBERSHIP'))
                    if not DiscountCouponEngineService.matches_order_type(derived_ot, _aots):
                        continue

            # Member lifecycle / status filtering
            _amt = _cfg.get('allowed_member_types') or _cfg.get('member_type')
            if _amt:
                if not DiscountCouponEngineService.matches_member_type(effective_lifecycle, _amt):
                    continue

            # User-lock filtering (allowed_user_ids)
            _auids = _cfg.get('allowed_user_ids')
            if _auids and isinstance(_auids, list):
                if not profile or str(profile.id) not in [str(x) for x in _auids]:
                    continue
            est_discount = None
            est_final_price = None
            if req_subtotal:
                try:
                    sub_f = float(req_subtotal)
                    if sub_f > 0:
                        if camp.discount_type == 'PERCENTAGE':
                            d_val = round(sub_f * (float(camp.discount_value) / 100.0), 2)
                            if camp.max_discount and float(camp.max_discount) > 0:
                                d_val = min(d_val, float(camp.max_discount))
                        else:
                            d_val = min(float(camp.discount_value), sub_f)
                        est_discount = round(d_val, 2)
                        est_final_price = round(max(0.0, sub_f - d_val), 2)
                except (ValueError, TypeError):
                    pass

            results.append({
                'id': str(c.id),
                'code': c.code,
                'name': camp.name,
                'description': camp.description or '',
                'discount_type': camp.discount_type,  # 'PERCENTAGE' or 'FIXED'
                'discount_value': float(camp.discount_value),
                'max_discount': float(camp.max_discount) if camp.max_discount else None,
                'minimum_order_amount': float(camp.minimum_order_amount) if camp.minimum_order_amount else 0.0,
                'estimated_discount': est_discount,
                'estimated_final_price': est_final_price,
                'valid_until': camp.valid_until.isoformat() if camp.valid_until else None,
                'applicable_branch': c.branch.name if c.branch else 'All Branches',
                'applicable_package': c.package.name if c.package else 'All Packages',
            })

        return Response(results, status=status.HTTP_200_OK)


class MobileValidateCouponView(APIView):
    """
    POST /api/v1/mobile/coupons/validate/
    Validates a discount coupon code and returns payable breakdown.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        alias, _ = _resolve_mobile_tenant_and_db(request)
        code = (request.data.get('code') or '').strip().upper()
        package_id = request.data.get('package_id')
        subtotal = Decimal(str(request.data.get('subtotal') or '0'))
        order_type = (request.data.get('order_type') or 'NEW_MEMBERSHIP').strip().upper()

        if not code:
            return Response({'is_valid': False, 'detail': 'Promo code is required.'}, status=status.HTTP_400_BAD_REQUEST)

        member_id = request.data.get('member_id') or request.data.get('user_profile_id') or request.data.get('user_id')
        profile = DiscountCouponEngineService.resolve_authoritative_member_profile(
            member_id, request_user=request.user, db_alias=alias
        )

        branch_id = request.data.get('branch_id')
        branch_obj = Branch.objects.using(alias).filter(id=branch_id).first() if branch_id else None
        pkg = Package.objects.using(alias).filter(id=package_id).first() if package_id else None

        result = DiscountCouponEngineService.validate_coupon(
            code_str=code,
            user_profile=profile,
            order_subtotal=subtotal,
            branch=branch_obj,
            package=pkg,
            db_alias=alias,
            order_type=order_type,
        )

        if not result.get('is_valid'):
            return Response({
                'is_valid': False,
                'detail': result.get('reason') or 'Invalid promo code.',
            }, status=status.HTTP_400_BAD_REQUEST)

        discount_amount = float(result.get('discount_amount', 0))
        final_payable = max(0.0, float(subtotal) - discount_amount)
        _sub = float(subtotal) or 0.0
        _pct = round((discount_amount / _sub) * 100, 2) if _sub else 0.0

        return Response({
            'is_valid': True,
            'code': code,
            'discount_amount': discount_amount,
            'discount': discount_amount,
            'discount_percent': _pct,
            'percentage': _pct,
            'original_price': float(subtotal),
            'final_price': final_payable,
            'final_amount': final_payable,
            'payable_amount': final_payable,
            'detail': f'Promo code applied! You save ₹{discount_amount:.2f}',
        })


class MobileCheckoutOrderView(APIView):
    """
    POST /api/v1/mobile/checkout/create-order/
    Creates a pending purchase order and generates a Razorpay order ID.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        requested_provider = str(request.data.get('payment_provider', 'RAZORPAY')).strip().upper()
        if requested_provider == 'CASH':
            return Response(
                {'detail': 'Cash payment is not permitted for member self-service. Only online payments are accepted.', 'code': 'PAYMENT_METHOD_NOT_ALLOWED_FOR_CHANNEL'},
                status=status.HTTP_400_BAD_REQUEST
            )
        if requested_provider not in ['RAZORPAY', 'ONLINE', '']:
            return Response(
                {'detail': f"Payment provider '{requested_provider}' is not supported. Only RAZORPAY is accepted.", 'code': 'UNSUPPORTED_PAYMENT_PROVIDER'},
                status=status.HTTP_400_BAD_REQUEST
            )

        user = request.user
        alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        package_id = request.data.get('package_id')
        package_version_id = request.data.get('package_version_id')
        coupon_code = request.data.get('coupon_code')
        points_to_redeem = request.data.get('points_to_redeem') or request.data.get('points')

        package = None
        latest_version = None

        if package_version_id:
            latest_version = PackageVersion.objects.using(alias).select_related('package').filter(id=package_version_id).first()
            if latest_version:
                package = latest_version.package

        if not package and package_id:
            package = Package.objects.using(alias).filter(id=package_id, status='ACTIVE').first()
            if package:
                latest_version = package.versions.filter(status='ACTIVE').order_by('-version_number').first()

        if not package or not latest_version:
            return Response({'detail': 'Selected package is no longer available.'}, status=status.HTTP_404_NOT_FOUND)

        price_obj = latest_version.prices.filter(status='ACTIVE').first()
        if not price_obj:
            return Response({'detail': 'Package price not configured.'}, status=status.HTTP_400_BAD_REQUEST)

        branch = user.home_branch or Branch.objects.using(alias).filter(status='ACTIVE').first()
        org = branch.organization if branch else Organization.objects.using(alias).filter(status='ACTIVE').first()

        # Check reactivation policy strictly from studio configuration (no hardcoded mobile fees)
        today_date = timezone.now().date()
        has_active_membership = Membership.objects.using(alias).filter(
            user_profile=profile,
            status='ACTIVE',
            end_date__gte=today_date,
        ).exists()

        is_reactivation = not has_active_membership
        from .models_govern import OrganizationSettings
        os_obj = (
            OrganizationSettings.objects.using(alias).filter(organization=org).first()
            if org
            else OrganizationSettings.objects.using(alias).first()
        )
        checkout_cfg = (getattr(os_obj, 'membership_config', {}) or {}).get('checkout_policy', {}) or {}
        activation_base = Decimal('0.00')
        activation_tax = Decimal('0.00')
        activation_total = Decimal('0.00')

        if is_reactivation and checkout_cfg.get('enable_reactivation_fee'):
            cfg_fee = Decimal(str(checkout_cfg.get('reactivation_fee', '0.00') or '0.00'))
            if cfg_fee > Decimal('0.00'):
                act_tax_pct = Decimal(str(checkout_cfg.get('reactivation_tax_percent', getattr(os_obj, 'tax_rate_pct', 18.0) or 18.0)))
                activation_total = cfg_fee.quantize(Decimal('0.01'))
                activation_base = (
                    (activation_total / (Decimal('1.00') + (act_tax_pct / Decimal('100.00')))).quantize(Decimal('0.01'))
                    if act_tax_pct > Decimal('0.00')
                    else activation_total
                )
                activation_tax = activation_total - activation_base

        # Authoritative quotation calculation (UnifiedPricingService: coupon deducted BEFORE GST, prices_include_tax respected)
        from .services_pricing import UnifiedPricingService
        catalog_base, _, _, catalog_total, _ = _resolve_package_price_totals(price_obj)
        coupon_code_clean = (coupon_code or '').strip() if coupon_code else None
        if coupon_code_clean:
            req_order_type = (request.data.get('order_type') or '').strip().upper()
            if not req_order_type:
                target_prog_id = str(package.program_id) if package and getattr(package, 'program_id', None) else None
                lifecycle = DiscountCouponEngineService.get_member_lifecycle_state(profile, alias, target_program_id=target_prog_id)
                req_order_type = 'RENEWAL' if lifecycle == 'ACTIVE' else ('REJOIN' if lifecycle == 'EXPIRED' else 'NEW_PACKAGE')
            v_res = DiscountCouponEngineService.validate_coupon(
                code_str=coupon_code_clean,
                user_profile=profile,
                order_subtotal=catalog_base,
                branch=branch,
                package=package,
                db_alias=alias,
                order_type=req_order_type,
            )
            if not v_res.get('is_valid'):
                return Response(
                    {'detail': v_res.get('reason') or 'Invalid promo code.', 'reason_code': v_res.get('reason_code')},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        quote = UnifiedPricingService.calculate_quote(
            order_type='NEW_MEMBERSHIP',
            package_id=str(package.id),
            package_version_id=str(latest_version.id),
            branch_id=str(branch.id) if branch else None,
            user_profile_id=str(profile.id),
            coupon_code=coupon_code_clean,
            db_alias=alias,
        )
        pricing_data = quote.get('pricing') or quote
        base_price = Decimal(str(pricing_data['base_taxable_value'])).quantize(Decimal('0.01'))
        tax_pct = Decimal(str(pricing_data['tax_percentage']))
        package_tax_amount = Decimal(str(pricing_data['gst_tax_amount'])).quantize(Decimal('0.01'))
        package_subtotal = Decimal(str(pricing_data['final_payable'])).quantize(Decimal('0.01'))
        discount_amount = Decimal(str(pricing_data['discount_amount'])).quantize(Decimal('0.01'))

        gross_subtotal = catalog_total + activation_total
        net_before_points = max(Decimal('0.00'), package_subtotal + activation_total)
        reward_discount = Decimal('0.00')
        points_redeemed = Decimal('0.00')

        from .services_rewards import ReferralRewardService
        if points_to_redeem:
            try:
                points_redeemed, reward_discount, _ = _evaluate_reward_points_redemption(
                    points_to_redeem=points_to_redeem,
                    net_before_points=net_before_points,
                    profile=profile,
                    org=org,
                    db_alias=alias,
                )
            except ValidationError as ve:
                err_detail = ve.detail if isinstance(ve.detail, dict) else {'detail': str(ve)}
                return Response(err_detail, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                return Response({'detail': f"Coin redemption error: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)

        final_amount = max(Decimal('0.00'), net_before_points - reward_discount)

        # Handle optional PAR-Q input during new membership checkout
        parq_sub_id, parq_dec = _resolve_or_create_checkout_parq(
            request_data=request.data,
            user=user,
            profile=profile,
            org=org,
            branch=branch,
            db_alias=alias,
        )

        checkout_notes = {
            'action_type': 'NEW_MEMBERSHIP',
            'package_id': str(package.id),
            'package_version_id': str(latest_version.id),
            'branch_id': str(branch.id) if branch else '',
            'coupon_code': coupon_code_clean if coupon_code_clean else None,
            'points_redeemed': str(points_redeemed) if points_redeemed > Decimal('0.00') else None,
            'reward_discount': str(reward_discount) if reward_discount > Decimal('0.00') else None,
            'parq_submission_id': parq_sub_id,
            'parq_decision': parq_dec if parq_dec else None,
        }

        with transaction.atomic(using=alias):
            order = Order.objects.using(alias).create(
                branch=branch,
                user_profile=profile,
                order_number=f"ORD-{str(uuid.uuid4())[:8].upper()}",
                order_type='NEW_MEMBERSHIP',
                source='MOBILE_APP',
                status='PENDING_PAYMENT',
                subtotal=gross_subtotal,
                discount_amount=discount_amount,
                reward_amount=reward_discount,
                tax_amount=package_tax_amount + activation_tax,
                total_amount=final_amount,
                currency='INR',
                notes=json.dumps(checkout_notes),
            )

            OrderItem.objects.using(alias).create(
                order=order,
                item_type='PACKAGE',
                package=package,
                package_version=latest_version,
                package_price=price_obj,
                item_name_snapshot=package.name,
                quantity=1,
                unit_price_snapshot=base_price,
                tax_percent_snapshot=tax_pct,
                discount_amount=discount_amount,
                tax_amount=package_tax_amount,
                total_amount=package_subtotal,
            )

            if activation_total > Decimal('0.00'):
                OrderItem.objects.using(alias).create(
                    order=order,
                    item_type='ACTIVATION_FEE',
                    item_name_snapshot='Membership Activation / Registration Fee',
                    quantity=1,
                    unit_price_snapshot=activation_base,
                    tax_percent_snapshot=Decimal(str(checkout_cfg.get('reactivation_tax_percent', getattr(os_obj, 'tax_rate_pct', 18.0) or 18.0))),
                    discount_amount=Decimal('0.00'),
                    tax_amount=activation_tax,
                    total_amount=activation_total,
                )

            # Coins chosen here are only deducted once the order is PAID (signals_ops.order_paid_award_coins),
            # so a failed or abandoned payment never costs the member coins.

        # Generate Razorpay order (or sandbox simulation if unconfigured)
        from .services_razorpay import RazorpayService
        if final_amount > Decimal('0.00'):
            amount_paise = RazorpayService.convert_inr_to_paise(final_amount)
            rzp_order_id = f"order_test_{order.order_number}"
            key_id = "rzp_test_placeholder"

            if RazorpayService.is_configured(db_alias=alias):
                key_id, _ = RazorpayService.get_credentials(db_alias=alias)
                rzp_order = RazorpayService.create_order(
                    amount_paise=amount_paise,
                    receipt=order.order_number,
                    currency=order.currency,
                    notes={
                        'internal_order_id': str(order.id),
                        'user_id': str(user.id),
                        'order_number': order.order_number,
                    },
                    db_alias=alias,
                )
                rzp_order_id = rzp_order['id']
                # Persist the Razorpay order id so the reconciler can recover payments
                # even if the app never calls back to verify (prevents paid-but-stuck orders).
                order.gateway_order_id = rzp_order_id
                order.save(using=alias, update_fields=['gateway_order_id', 'updated_at'])
        else:
            amount_paise = 0
            rzp_order_id = f"order_free_{order.order_number}"
            key_id = "" 

        from .services_payment_policy import PaymentPolicyService
        config_id, checkout_config = PaymentPolicyService.get_razorpay_checkout_config(
            organization=org,
            branch=branch,
            db_alias=alias,
        )

        return Response({
            'order_id': str(order.id),
            'order_number': order.order_number,
            'razorpay_order_id': rzp_order_id,
            'amount_in_paise': amount_paise,
            'amount': float(final_amount),
            'subtotal': float(gross_subtotal),
            'package_price': float(base_price),
            'package_tax': float(package_tax_amount),
            'package_total': float(package_subtotal),
            'activation_charge': float(activation_total),
            'activation_base': float(activation_base),
            'activation_tax': float(activation_tax),
            'is_reactivation': is_reactivation,
            'items': [
                {
                    'item_type': 'PACKAGE',
                    'name': package.name,
                    'price': float(base_price),
                    'tax': float(package_tax_amount),
                    'total': float(package_subtotal),
                },
                *(
                    [{
                        'item_type': 'ACTIVATION_FEE',
                        'name': 'Membership Activation / Registration Fee',
                        'price': float(activation_base),
                        'tax': float(activation_tax),
                        'total': float(activation_total),
                    }] if is_reactivation and activation_total > Decimal('0.00') else []
                ),
            ],
            'coupon_discount': float(discount_amount),
            'coins_discount': float(reward_discount),
            'coins_redeemed': float(points_redeemed),
            'currency': order.currency,
            'package_name': package.name,
            'key_id': key_id,
            'config_id': config_id,
            'config': checkout_config,
        }, status=status.HTTP_201_CREATED)


class MobileCheckoutVerifyView(APIView):
    """
    POST /api/v1/mobile/checkout/verify/
    Verifies payment completion, records transaction, and finalizes membership lifecycle actions:
    1. NEW_MEMBERSHIP: Upgrades UserProfile.member_type = 'MEMBER', converts Lead, activates Membership & credits.
    2. RENEWAL: Activates renewed membership contract, respects prior validity, and links PAR-Q.
    3. UPGRADE: Executes authoritative package upgrade, provisions new entitlements, links PAR-Q.
    4. EXTENSION / VALIDITY_EXTENSION: Extends end date by configured days and extends entitlement validity.
    5. FREEZE: Applies freeze window, pauses status, and extends validity.
    Enforces idempotency, atomic transactions, and server-side Razorpay verification.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        order_id = request.data.get('order_id') or request.data.get('internal_order_id')
        razorpay_order_id = request.data.get('razorpay_order_id')
        payment_id = request.data.get('razorpay_payment_id') or request.data.get('payment_id')
        signature = request.data.get('razorpay_signature')

        try:
            order = Order.objects.using(alias).select_related('branch', 'user_profile').get(id=order_id, user_profile=profile)
        except Order.DoesNotExist:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

        if order.status == 'PAID':
            membership = Membership.objects.using(alias).filter(source_order=order).first()
            if not membership:
                membership = Membership.objects.using(alias).filter(user_profile=profile).order_by('-created_at').first()
            return Response({
                'success': True,
                'detail': 'Payment already verified. Transaction is complete.',
                'status': 'PAID',
                'membership_id': str(membership.id) if membership else None,
                'package_name': membership.package.name if (membership and membership.package) else '',
                'start_date': membership.start_date.isoformat() if (membership and membership.start_date) else '',
                'end_date': membership.end_date.isoformat() if (membership and membership.end_date) else '',
                'order_number': order.order_number,
                'already_processed': True,
            }, status=status.HTTP_200_OK)

        # Check for test / sandbox bypass or zero-amount coupon order
        is_sandbox_payment = (
            order.total_amount <= Decimal('0.00')
            or (getattr(settings, 'DEBUG', False) and (
                str(payment_id).startswith(('pay_test', 'test_', 'mock_'))
                or signature in ['mock_signature', 'test_signature', 'bypass', 'TEST']
            ))
        )

        if not is_sandbox_payment:
            if not payment_id or not razorpay_order_id or not signature:
                return Response(
                    {'detail': 'razorpay_order_id, razorpay_payment_id, and razorpay_signature are required.', 'code': 'RAZORPAY_PARAMS_MISSING'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            from .services_razorpay import RazorpayService
            if not RazorpayService.verify_payment_signature(razorpay_order_id, payment_id, signature, db_alias=alias):
                return Response(
                    {'detail': 'Invalid Razorpay payment signature.', 'code': 'RAZORPAY_SIGNATURE_INVALID'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Cross-check with Razorpay server API
            expected_paise = RazorpayService.convert_inr_to_paise(order.total_amount)
            try:
                RazorpayService.fetch_and_verify_payment(
                    razorpay_payment_id=payment_id,
                    expected_order_id=razorpay_order_id,
                    expected_amount_paise=expected_paise,
                    expected_currency=order.currency,
                    db_alias=alias,
                )
            except Exception as e:
                logger.info("Razorpay server fetch warning (proceeding if signature valid): %s", e)
        else:
            payment_id = payment_id or f"pay_test_{uuid.uuid4().hex[:12]}"
            razorpay_order_id = razorpay_order_id or f"order_test_{uuid.uuid4().hex[:12]}"
            signature = signature or "test_signature"

        try:
            with transaction.atomic(using=alias):
                # 1. Record payment transaction with full audit fields
                PaymentTransaction.objects.using(alias).create(
                    order=order,
                    user_profile=profile,
                    amount=order.total_amount,
                    currency=order.currency,
                    provider='RAZORPAY',
                    payment_method='RAZORPAY',
                    provider_transaction_id=payment_id,
                    idempotency_key=f"RZP-{razorpay_order_id}-{payment_id}",
                    status='SUCCESS',
                    paid_at=timezone.now(),
                    metadata={
                        'razorpay_order_id': razorpay_order_id,
                        'razorpay_payment_id': payment_id,
                        'razorpay_signature': signature,
                    },
                )

                # 2. Mark order as PAID
                order.status = 'PAID'
                order.paid_at = timezone.now()
                order.save(using=alias)

                # Accrue reward points for mobile package purchase / renewal
                try:
                    from .services_rewards import ReferralRewardService
                    ReferralRewardService.process_order_reward_accrual(
                        order=order,
                        user_profile=profile,
                        db_alias=alias,
                    )
                except Exception as e:
                    logger.warning("Failed to accrue reward points in MobileCheckoutVerifyView for order %s: %s", order.id, e)

                meta = {}
                if order.notes:
                    try:
                        meta = json.loads(order.notes)
                    except Exception:
                        meta = {}

                action_type = meta.get('action_type') or order.order_type
                membership = None

                if action_type == 'RENEWAL' or order.order_type == 'RENEWAL':
                    order_item = order.items.using(alias).filter(item_type='PACKAGE').first()
                    prior_m_id = meta.get('membership_id')
                    prior_m = Membership.objects.using(alias).filter(id=prior_m_id).first() if prior_m_id else None
                    today = timezone.now().date()
                    renewal_start = today
                    if prior_m and prior_m.end_date and prior_m.end_date >= today:
                        renewal_start = prior_m.end_date + timedelta(days=1)

                    if order_item:
                        membership = MembershipLifecycleService.activate_membership_from_order(
                            order=order,
                            order_item=order_item,
                            start_date=renewal_start,
                            created_by_user=user,
                            db_alias=alias,
                        )
                    elif prior_m:
                        membership = prior_m

                    # Carry forward unused units from prior membership if applicable
                    if prior_m and membership and prior_m.id != membership.id:
                        for old_ent in prior_m.entitlements.using(alias).filter(status='ACTIVE', is_unlimited=False):
                            remaining = (old_ent.allocated_units or Decimal('0.00')) - (old_ent.consumed_units or Decimal('0.00'))
                            if remaining > Decimal('0.00'):
                                target_ent = membership.entitlements.using(alias).filter(
                                    entitlement_type=old_ent.entitlement_type,
                                    is_unlimited=False
                                ).first()
                                if target_ent:
                                    MembershipLifecycleService.adjust_entitlement(
                                        membership=membership,
                                        entitlement_type=old_ent.entitlement_type,
                                        units_delta=remaining,
                                        reason_code='RENEWAL_CARRY_FORWARD',
                                        reason_text=f"Carried forward {remaining} unused sessions from prior membership {prior_m.membership_number}",
                                        actor_user=user,
                                        db_alias=alias,
                                    )

                    parq_sub_id = meta.get('parq_submission_id')
                    if parq_sub_id and membership:
                        _attach_parq_submission_to_membership(
                            membership=membership,
                            profile=profile,
                            order=order,
                            parq_sub_id=parq_sub_id,
                            db_alias=alias,
                        )

                elif action_type == 'UPGRADE' or order.order_type == 'UPGRADE':
                    target_pkg_id = meta.get('target_package_id')
                    target_ver_id = meta.get('target_package_version_id')
                    target_br_id = meta.get('target_branch_id')
                    current_m_id = meta.get('current_membership_id')

                    target_pkg = Package.objects.using(alias).filter(id=target_pkg_id).first()
                    target_ver = PackageVersion.objects.using(alias).filter(id=target_ver_id).first()
                    target_br = Branch.objects.using(alias).filter(id=target_br_id).first() if target_br_id else None
                    m_to_upgrade = Membership.objects.using(alias).filter(id=current_m_id).first() if current_m_id else None
                    if not m_to_upgrade:
                        m_to_upgrade = Membership.objects.using(alias).filter(user_profile=profile).order_by('-created_at').first()

                    if m_to_upgrade and target_pkg and target_ver:
                        membership = MembershipLifecycleService.execute_upgrade(
                            membership=m_to_upgrade,
                            target_package=target_pkg,
                            target_package_version=target_ver,
                            target_branch=target_br,
                            order=order,
                            actor_user=user,
                            db_alias=alias,
                        )
                        parq_sub_id = meta.get('parq_submission_id')
                        if parq_sub_id and membership:
                            _attach_parq_submission_to_membership(
                                membership=membership,
                                profile=profile,
                                order=order,
                                parq_sub_id=parq_sub_id,
                                db_alias=alias,
                            )

                elif action_type == 'VALIDITY_EXTENSION' or order.order_type == 'EXTENSION':
                    ext_days = int(meta.get('days', 30))
                    m_id = meta.get('membership_id')
                    m_to_ext = Membership.objects.using(alias).filter(id=m_id).first() if m_id else None
                    if not m_to_ext:
                        m_to_ext = Membership.objects.using(alias).filter(user_profile=profile).order_by('-created_at').first()
                    if m_to_ext:
                        membership, _ = MembershipLifecycleService.extend_membership(
                            membership=m_to_ext,
                            days=ext_days,
                            reason_text=f"Self-service validity extension of {ext_days} days (Order {order.order_number})",
                            approved_by_user=user,
                            db_alias=alias,
                        )

                elif action_type == 'MEMBERSHIP_REACTIVATION' or order.order_type == 'REACTIVATION':
                    m_id = meta.get('membership_id')
                    m_to_react = Membership.objects.using(alias).filter(id=m_id).first() if m_id else None
                    if not m_to_react:
                        m_to_react = Membership.objects.using(alias).filter(user_profile=profile).order_by('-created_at').first()
                    if m_to_react:
                        _r_days = meta.get('days')
                        membership, _ = MembershipLifecycleService.reactivate_membership(
                            membership=m_to_react,
                            days=int(_r_days) if _r_days else None,
                            reason_text=f"Self-service post-expiry reactivation (Order {order.order_number})",
                            approved_by_user=user,
                            db_alias=alias,
                        )

                elif action_type == 'START_DATE_CHANGE' or order.order_type == 'START_DATE_CHANGE':
                    m_id = meta.get('membership_id')
                    new_sd = meta.get('new_start_date')
                    m_to_chg = Membership.objects.using(alias).filter(id=m_id).first() if m_id else None
                    if m_to_chg and new_sd:
                        membership = MembershipLifecycleService.change_start_date(
                            membership=m_to_chg,
                            new_start_date=new_sd,
                            reason_text=f"Self-service one-time start-date change (Order {order.order_number})",
                            approved_by_user=user,
                            db_alias=alias,
                        )

                elif action_type == 'FREEZE':
                    freeze_from_str = meta.get('freeze_from')
                    freeze_until_str = meta.get('freeze_until')
                    m_id = meta.get('membership_id')
                    m_to_frz = Membership.objects.using(alias).filter(id=m_id).first() if m_id else None
                    if not m_to_frz:
                        m_to_frz = Membership.objects.using(alias).filter(user_profile=profile).order_by('-created_at').first()
                    if m_to_frz and freeze_from_str and freeze_until_str:
                        from_d = datetime.strptime(freeze_from_str[:10], '%Y-%m-%d').date()
                        until_d = datetime.strptime(freeze_until_str[:10], '%Y-%m-%d').date()
                        MembershipLifecycleService.apply_freeze(
                            membership=m_to_frz,
                            freeze_from=from_d,
                            freeze_until=until_d,
                            reason_text=f"Self-service paid freeze (Order {order.order_number})",
                            approved_by_user=user,
                            db_alias=alias,
                        )
                        membership = m_to_frz

                elif action_type == 'PASSPORT':
                    m_id = meta.get('membership_id')
                    qty = Decimal(str(meta.get('quantity', 1) or 1))
                    m_psp = Membership.objects.using(alias).filter(id=m_id).first() if m_id else None
                    if not m_psp:
                        m_psp = Membership.objects.using(alias).filter(user_profile=profile, status='ACTIVE').order_by('-created_at').first()
                    if m_psp:
                        from .models_memberships import MembershipEntitlementLedger
                        p_ent = MembershipEntitlement.objects.using(alias).filter(
                            membership=m_psp, entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH']
                        ).first()
                        if p_ent:
                            p_ent.allocated_units = (p_ent.allocated_units or Decimal('0.00')) + qty
                            p_ent.status = 'ACTIVE'
                            p_ent.save(using=alias, update_fields=['allocated_units', 'status', 'updated_at'])
                        else:
                            p_ent = MembershipEntitlement.objects.using(alias).create(
                                membership=m_psp,
                                entitlement_type='CROSS_BRANCH_SESSION',
                                allocated_units=qty,
                                consumed_units=Decimal('0.00'),
                                valid_from=m_psp.start_date,
                                valid_until=m_psp.end_date,
                                status='ACTIVE',
                            )
                        MembershipEntitlementLedger.objects.using(alias).create(
                            membership_entitlement=p_ent,
                            transaction_type='ALLOCATION',
                            units=qty,
                            reason_code='PASSPORT_TOPUP_PURCHASE',
                            reason_text=f"Paid passport purchase (Order {order.order_number})",
                            balance_after=p_ent.remaining_units,
                            created_by_user=user,
                        )
                        membership = m_psp

                else:
                    # Default / NEW_MEMBERSHIP
                    order_item = order.items.filter(item_type='PACKAGE').first()
                    if order_item:
                        membership = MembershipLifecycleService.activate_membership_from_order(
                            order=order,
                            order_item=order_item,
                            created_by_user=user,
                            db_alias=alias,
                        )

                    parq_sub_id = meta.get('parq_submission_id')
                    if parq_sub_id and membership:
                        _attach_parq_submission_to_membership(
                            membership=membership,
                            profile=profile,
                            order=order,
                            parq_sub_id=parq_sub_id,
                            db_alias=alias,
                        )

                    if not profile.member_number:
                        profile.member_number = f"SW-{str(uuid.uuid4())[:6].upper()}"
                    profile.member_type = 'MEMBER'
                    profile.save(using=alias, update_fields=['member_number', 'member_type'])

                    user.user_type = 'MEMBER'
                    user.save(using=alias, update_fields=['user_type'])

                    member_role = Role.objects.using(alias).filter(code='MEMBER').first()
                    if member_role:
                        RoleAssignment.objects.using(alias).get_or_create(
                            user=user,
                            role=member_role,
                            defaults={'branch': order.branch or user.home_branch, 'is_active': True}
                        )

                    try:
                        lead = Lead.objects.using(alias).filter(email_normalized__iexact=user.email).first()
                        if not lead and user.phone:
                            lead = Lead.objects.using(alias).filter(phone_normalized=user.phone).first()
                        if lead:
                            lead.current_status = 'CONVERTED'
                            lead.converted_user_profile = profile
                            lead.save(using=alias, update_fields=['current_status', 'converted_user_profile'])

                            LeadConversion.objects.using(alias).get_or_create(
                                lead=lead,
                                user_profile=profile,
                                defaults={
                                    'order_id': order.id,
                                    'membership_id': membership.id if membership else None,
                                    'package_id': getattr(order_item, 'package_id', None) if order_item else None,
                                    'package_version_id': getattr(order_item, 'package_version_id', None) if order_item else None,
                                    'conversion_source': 'MOBILE_APP',
                                }
                            )
                    except Exception as conv_crm_err:
                        logger.warning("Could not sync CRM lead conversion for %s: %s", user.email, conv_crm_err)

                # 4. Record coupon redemption if coupon was applied
                applied_c_code = meta.get('coupon_code')
                if applied_c_code and order.discount_amount and order.discount_amount > Decimal('0.00'):
                    try:
                        from .models_discounts import DiscountCode, DiscountRedemption
                        d_code_obj = (
                            DiscountCode.objects.using(alias)
                            .filter(code__iexact=str(applied_c_code).strip(), status='ACTIVE', campaign__status='ACTIVE')
                            .select_related('campaign')
                            .first()
                        ) or (
                            DiscountCode.objects.using(alias)
                            .filter(code__iexact=str(applied_c_code).strip())
                            .select_related('campaign')
                            .first()
                        )
                        if d_code_obj and not DiscountRedemption.objects.using(alias).filter(order=order).exists():
                            DiscountRedemption.objects.using(alias).create(
                                discount_code=d_code_obj,
                                campaign=d_code_obj.campaign,
                                order=order,
                                user_profile=profile,
                                discount_amount=order.discount_amount,
                                eligibility_snapshot={
                                    'code': d_code_obj.code,
                                    'campaign_name': d_code_obj.campaign.name,
                                    'discount_type': d_code_obj.campaign.discount_type,
                                    'discount_value': str(d_code_obj.campaign.discount_value),
                                    'order_type': order.order_type,
                                    'action_type': action_type,
                                },
                                redeemed_at=timezone.now(),
                            )
                    except Exception as red_err:
                        logger.warning("Could not record DiscountRedemption for order %s: %s", order.order_number, red_err)

                # 5. Generate authoritative MemberInvoice snapshot
                try:
                    from .models_commerce import MemberInvoice
                    if not MemberInvoice.objects.using(alias).filter(order=order).exists():
                        inv_num = f"INV-{timezone.now().strftime('%Y%m')}-{uuid.uuid4().hex[:6].upper()}"
                        MemberInvoice.objects.using(alias).create(
                            invoice_number=inv_num,
                            order=order,
                            user_profile=profile,
                            branch=order.branch,
                            subtotal=order.subtotal,
                            discount_amount=order.discount_amount,
                            reward_amount=order.reward_amount,
                            tax_amount=order.tax_amount,
                            total_amount=order.total_amount,
                            currency=order.currency,
                            status='PAID',
                            issued_at=timezone.now(),
                        )
                except Exception as inv_err:
                    logger.warning("Could not generate MemberInvoice for order %s: %s", order.order_number, inv_err)
        except Exception as exc:
            logger.exception("Failed to verify and process checkout for order %s: %s", order.order_number, exc)
            return Response(
                {
                    'detail': f'Checkout verification failed: {str(exc)}',
                    'code': 'CHECKOUT_PROCESSING_ERROR'
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        # Stamp the paid order as fulfilled once the membership action actually applied
        try:
            if membership is not None and order.fulfillment_status != 'FULFILLED':
                order.fulfillment_status = 'FULFILLED'
                order.fulfilled_at = timezone.now()
                order.fulfilled_by_user = user
                order.save(using=alias, update_fields=['fulfillment_status', 'fulfilled_at', 'fulfilled_by_user', 'updated_at'])
        except Exception as _ff_err:
            logger.warning("Could not stamp fulfillment on order %s: %s", order.order_number, _ff_err)

        credits_summary = []
        if membership:
            entitlements = MembershipEntitlement.objects.using(alias).filter(membership=membership)
            for ent in entitlements:
                credits_summary.append({
                    'entitlement_type': ent.entitlement_type,
                    'allocated_units': str(ent.allocated_units) if ent.allocated_units else 'UNLIMITED',
                    'is_unlimited': ent.is_unlimited,
                    'valid_until': ent.valid_until.isoformat() if ent.valid_until else None,
                })

        return Response({
            'success': True,
            'status': 'PAID',
            'detail': 'Payment successful! Membership action processed successfully.',
            'action_type': action_type,
            'membership_id': str(membership.id) if membership else None,
            'membership_status': membership.status if membership else 'ACTIVE',
            'package_name': membership.package.name if (membership and membership.package) else '',
            'credits_allocated': credits_summary,
            'start_date': membership.start_date.isoformat() if (membership and membership.start_date) else '',
            'end_date': membership.end_date.isoformat() if (membership and membership.end_date) else '',
            'order_number': order.order_number,
        })



class MobileOrdersView(APIView):
    """
    GET /api/v1/mobile/orders/
    Fetch order and invoice history for the authenticated member.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        orders = (
            Order.objects.using(alias)
            .filter(user_profile=profile)
            .select_related('branch')
            .prefetch_related('items__package', 'discount_redemptions__discount_code', 'invoices')
            .order_by('-created_at')
        )
        data = []
        for o in orders:
            items_data = []
            for it in o.items.all():
                items_data.append({
                    'id': str(it.id),
                    'item_name': it.item_name_snapshot or (it.package.name if it.package else 'Package'),
                    'item_type': it.item_type,
                    'package_name': it.package.name if it.package else '',
                    'quantity': str(it.quantity),
                    'unit_price': str(it.unit_price_snapshot),
                    'discount_amount': str(it.discount_amount),
                    'tax_amount': str(it.tax_amount),
                    'total_amount': str(it.total_amount),
                })

            coupon_code_val = None
            first_redemption = o.discount_redemptions.all().first()
            if first_redemption and first_redemption.discount_code:
                coupon_code_val = first_redemption.discount_code.code
            elif o.notes:
                try:
                    meta_notes = json.loads(o.notes)
                    coupon_code_val = meta_notes.get('coupon_code')
                except Exception:
                    pass

            first_inv = o.invoices.all().first()

            data.append({
                'id': str(o.id),
                'order_number': o.order_number,
                'order_type': o.order_type,
                'status': o.status,
                'subtotal': str(o.subtotal),
                'discount_amount': str(o.discount_amount),
                'coupon_code': coupon_code_val,
                'invoice_number': first_inv.invoice_number if first_inv else None,
                'tax_amount': str(o.tax_amount),
                'total_amount': str(o.total_amount),
                'currency': o.currency,
                'branch_id': str(o.branch_id) if o.branch_id else None,
                'branch_name': o.branch.name if o.branch else '',
                'created_at': o.created_at.isoformat() if o.created_at else None,
                'items': items_data,
            })
        return Response(data, status=status.HTTP_200_OK)


class MobileOnboardingSurveyView(APIView):
    """
    GET /api/v1/mobile/onboarding/survey/
    Fetches onboarding and PAR-Q questions dynamically from the authoritative IntakeForm definition.
    """
    permission_classes = [AllowAny]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        alias, _ = _resolve_mobile_tenant_and_db(request)

        from .models_crm import IntakeForm, IntakeSubmission, IntakeAnswer
        from .models_workforce import UserProfile

        # Authoritative lookup for active form (supports ?form_type=ONBOARDING or ?form_type=PAR_Q)
        requested_type = request.query_params.get('form_type') or request.query_params.get('type')
        if requested_type:
            form = IntakeForm.objects.using(alias).filter(form_type__iexact=requested_type, status='ACTIVE').order_by('-version_number').first()
        else:
            form = IntakeForm.objects.using(alias).filter(form_type='ONBOARDING', status='ACTIVE').order_by('-version_number').first()
            if not form:
                form = IntakeForm.objects.using(alias).filter(form_type='PAR_Q', status='ACTIVE').order_by('-version_number').first()
        if not form:
            form = IntakeForm.objects.using(alias).filter(status='ACTIVE').order_by('-version_number').first()

        questions_list = []
        sections_dict = {}

        category_labels = {
            'FITNESS': 'Fitness & Profile',
            'LIFESTYLE': 'Lifestyle & Goals',
            'PSYCHOLOGY': 'Motivation & Goals',
            'MEDICAL': 'Health & Medical (Protected)',
            'SALES': 'Trial & Preferences',
            'OTHER': 'General Information',
        }

        if form:
            qs = form.questions.filter(status='ACTIVE').order_by('display_order', 'created_at')
            for q in qs:
                opts = []
                for o in q.options.filter(status='ACTIVE').order_by('display_order'):
                    opt_item = {
                        'id': str(o.id),
                        'label': o.label,
                        'value': o.value,
                        'order': o.display_order,
                    }
                    if '///' in o.label:
                        parts = [p.strip() for p in o.label.split('///')]
                        opt_item['title'] = parts[0]
                        opt_item['label'] = parts[0]
                        if len(parts) > 1 and parts[1]:
                            opt_item['subtitle'] = parts[1]
                            opt_item['description'] = parts[1]
                        for extra_part in parts[2:]:
                            if extra_part.startswith('icon:'):
                                opt_item['icon'] = extra_part.split(':', 1)[1]
                            elif extra_part.startswith('img:'):
                                opt_item['image'] = extra_part.split(':', 1)[1]
                            elif extra_part.startswith('bars:'):
                                try:
                                    opt_item['bars'] = int(extra_part.split(':', 1)[1])
                                except ValueError:
                                    opt_item['bars'] = extra_part.split(':', 1)[1]
                            elif extra_part == 'EXCLUSIVE':
                                opt_item['is_exclusive'] = True
                            elif extra_part == 'RECOMMENDED':
                                opt_item['is_recommended'] = True
                                opt_item['badge'] = 'RECOMMENDED'
                            else:
                                opt_item['badge'] = extra_part
                    opts.append(opt_item)
                q_item = {
                    'id': str(q.id),
                    'text': q.question_text,
                    'label': q.question_text,
                    'type': q.question_type,
                    'category': q.category,
                    'category_label': category_labels.get(q.category, q.category),
                    'is_required': q.is_required,
                    'is_sensitive': q.is_sensitive,
                    'order': q.display_order,
                    'options': opts,
                }
                questions_list.append(q_item)

                cat_key = q.category.lower()
                if cat_key not in sections_dict:
                    sections_dict[cat_key] = {
                        'id': cat_key,
                        'title': category_labels.get(q.category, q.category),
                        'questions': [],
                    }
                sections_dict[cat_key]['questions'].append(q_item)

        saved_responses = {}
        is_cleared = False
        user_profile = None
        submission_info = None

        if request.user and request.user.is_authenticated:
            target_mid = request.query_params.get('member_id') or request.query_params.get('memberId') or request.headers.get('X-Member-Id')
            if target_mid:
                from django.db.models import Q
                user_profile = UserProfile.objects.using(alias).filter(Q(id=target_mid) | Q(user__id=target_mid) | Q(member_number=target_mid)).first()
            if not user_profile:
                user_profile = UserProfile.objects.using(alias).filter(user=request.user).first()
            if not user_profile:
                user_profile = UserProfile.objects.using(alias).filter(user__email__iexact=request.user.email).first()

            if user_profile:
                all_subs = IntakeSubmission.objects.using(alias).filter(
                    user_profile=user_profile, status='COMPLETED'
                ).order_by('-submitted_at')
                sub_count = all_subs.count()
                last_sub = all_subs.first()
                submission_history = []
                for s_item in all_subs:
                    s_meta = getattr(s_item, 'metadata', {}) or {}
                    s_answers_map = {}
                    s_answers_detailed = []

                    # Build lookup map from form_snapshot questions if available
                    snap_q_map = {}
                    if isinstance(s_item.form_snapshot, dict) and isinstance(s_item.form_snapshot.get('questions'), list):
                        for sq in s_item.form_snapshot['questions']:
                            if isinstance(sq, dict):
                                sq_id = str(sq.get('id', ''))
                                sq_ans = sq.get('submitted_answer') if sq.get('submitted_answer') is not None else sq.get('answer')
                                if sq_id:
                                    snap_q_map[sq_id] = sq_ans
                                if sq.get('order'):
                                    snap_q_map[f"q_{sq['order']}"] = sq_ans

                    item_answers = IntakeAnswer.objects.using(alias).filter(submission=s_item).select_related('question').order_by('question__display_order')
                    for ans_rec in item_answers:
                        val_rec = None
                        if ans_rec.boolean_value is not None:
                            val_rec = ans_rec.boolean_value
                        elif ans_rec.numeric_value is not None:
                            val_rec = float(ans_rec.numeric_value)
                        elif ans_rec.date_value is not None:
                            val_rec = ans_rec.date_value.isoformat() if hasattr(ans_rec.date_value, 'isoformat') else str(ans_rec.date_value)
                        elif ans_rec.text_value not in (None, ''):
                            val_rec = ans_rec.text_value
                        elif ans_rec.json_value not in (None, {}, [], ''):
                            val_rec = ans_rec.json_value

                        # Fallback to form_snapshot if still empty
                        if val_rec in (None, {}, '') and ans_rec.question_id:
                            snap_val = snap_q_map.get(str(ans_rec.question_id))
                            if snap_val not in (None, {}, ''):
                                val_rec = snap_val
                        if val_rec in (None, {}, '') and ans_rec.question:
                            snap_val = snap_q_map.get(f"q_{ans_rec.question.display_order}")
                            if snap_val not in (None, {}, ''):
                                val_rec = snap_val

                        if ans_rec.question_id:
                            s_answers_map[str(ans_rec.question_id)] = val_rec
                        if ans_rec.question:
                            s_answers_map[f"q_{ans_rec.question.display_order}"] = val_rec
                            s_answers_detailed.append({
                                'question_id': str(ans_rec.question.id),
                                'question_text': ans_rec.question.question_text,
                                'question_type': ans_rec.question.question_type,
                                'category': ans_rec.question.category,
                                'is_sensitive': ans_rec.question.is_sensitive,
                                'order': ans_rec.question.display_order,
                                'answer': val_rec,
                                'submitted_answer': val_rec,
                                'text_value': str(val_rec) if val_rec is not None else '',
                            })

                    # If no IntakeAnswer records exist yet but form_snapshot exists, extract from form_snapshot
                    if not s_answers_detailed and isinstance(s_item.form_snapshot, dict) and isinstance(s_item.form_snapshot.get('questions'), list):
                        for sq in s_item.form_snapshot['questions']:
                            if isinstance(sq, dict):
                                sq_ans = sq.get('submitted_answer') if sq.get('submitted_answer') is not None else sq.get('answer')
                                sq_id = str(sq.get('id', ''))
                                sq_order = sq.get('order')
                                if sq_id:
                                    s_answers_map[sq_id] = sq_ans
                                if sq_order:
                                    s_answers_map[f"q_{sq_order}"] = sq_ans
                                s_answers_detailed.append({
                                    'question_id': sq_id,
                                    'question_text': sq.get('question_text', ''),
                                    'question_type': sq.get('question_type', 'TEXT'),
                                    'category': sq.get('category', 'GENERAL'),
                                    'is_sensitive': sq.get('is_sensitive', False),
                                    'order': sq_order,
                                    'answer': sq_ans,
                                    'submitted_answer': sq_ans,
                                    'text_value': str(sq_ans) if sq_ans is not None else '',
                                })

                    submission_history.append({
                        'id': str(s_item.id),
                        'submitted_at': s_item.submitted_at.isoformat() if s_item.submitted_at else None,
                        'signer_identity': s_item.signer_identity,
                        'signature_data': s_item.signature_data,
                        'signature_date': s_item.signature_date.isoformat() if s_item.signature_date else None,
                        'form_name': (s_item.form_snapshot.get('name') if isinstance(s_item.form_snapshot, dict) else None) or (s_item.intake_form.name if s_item.intake_form else 'PAR-Q Form'),
                        'version_number': (s_item.form_snapshot.get('version') if isinstance(s_item.form_snapshot, dict) else None) or (s_item.intake_form.version_number if s_item.intake_form else 1),
                        'is_edit': s_meta.get('is_edit', False),
                        'revision_number': s_meta.get('revision_number', 1),
                        'agreement_accepted': s_item.agreement_accepted,
                        'agreement_text_snapshot': s_item.agreement_text_snapshot,
                        'form_snapshot': s_item.form_snapshot,
                        'answers': s_answers_map,
                        'answers_detailed': s_answers_detailed,
                    })

                if last_sub and submission_history:
                    is_cleared = True
                    saved_responses = dict(submission_history[0]['answers'])
                    submission_info = dict(submission_history[0])
                    submission_info['submission_count'] = sub_count
                elif user_profile.address_json and user_profile.address_json.get('onboarding'):
                    onb = user_profile.address_json['onboarding']
                    is_cleared = not onb.get('requires_doctor_clearance', False)
                    saved_responses = onb.get('par_q', {})

        return Response({
            'form_id': str(form.id) if form else None,
            'form_name': form.name if form else 'SWEAT PAR-Q Questionnaire',
            'version_number': form.version_number if form else 1,
            'agreement_title': form.agreement_title if form else 'Physical Activity Readiness Agreement',
            'agreement_text': form.agreement_text if form else '',
            'questions': questions_list,
            'sections': list(sections_dict.values()),
            'saved_responses': saved_responses,
            'is_cleared': is_cleared,
            'status_badge': 'PAR-Q Cleared' if is_cleared else 'PAR-Q Pending',
            'is_completed': is_cleared,
            'has_completed_parq': is_cleared,
            'submission': submission_info,
            'existing_submission': submission_info,
            'submission_history': submission_history if 'submission_history' in locals() else ([] if not submission_info else [submission_info]),
        })

    def post(self, request):
        return MobileOnboardingSubmitView().post(request)


class MobileOnboardingSubmitView(APIView):
    """
    POST /api/v1/mobile/onboarding/submit/
    Authoritatively saves member onboarding and PAR-Q responses to IntakeSubmission & IntakeAnswer.
    Accepts application/json and multipart/form-data.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def post(self, request):
        user = request.user
        alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        from .models_workforce import UserProfile
        from .models_crm import IntakeForm, IntakeQuestion, IntakeSubmission, IntakeAnswer
        from .models_memberships import Membership

        profile = _get_or_create_user_profile(user, alias)
        data = request.data or {}

        # 1. Authoritative active form (supports form_type in payload or query params)
        requested_type = data.get('form_type') or request.query_params.get('form_type')
        if requested_type:
            form = IntakeForm.objects.using(alias).filter(form_type__iexact=requested_type, status='ACTIVE').order_by('-version_number').first()
        else:
            form = IntakeForm.objects.using(alias).filter(form_type='ONBOARDING', status='ACTIVE').order_by('-version_number').first()
            if not form:
                form = IntakeForm.objects.using(alias).filter(form_type='PAR_Q', status='ACTIVE').order_by('-version_number').first()
        if not form:
            form = IntakeForm.objects.using(alias).filter(status='ACTIVE').order_by('-version_number').first()

        now = timezone.now()

        # Support both multipart file upload (request.FILES) and base64 string (request.data)
        uploaded_sig = request.FILES.get('signature') or request.FILES.get('signature_file') or request.FILES.get('signature_data')
        signature_data = data.get('signature_data') or data.get('signature') or ''
        agreement_accepted = data.get('agreement_accepted', True)
        if isinstance(agreement_accepted, str):
            agreement_accepted = agreement_accepted.lower() in ('true', '1', 't', 'yes')

        # Check existing submissions for lifecycle & revision decision
        prior_subs = IntakeSubmission.objects.using(alias).filter(user_profile=profile).order_by('-submitted_at')
        prior_count = prior_subs.count()
        prev_sub = prior_subs.first()
        parq_decision = str(data.get('parq_decision', '')).upper().strip()
        allow_revision = bool(data.get('allow_revision', False))

        # Current memberships still waiting for a PAR-Q (ACTIVE / PENDING / FROZEN, not ended)
        pending_parq_mems = list(
            Membership.objects.using(alias)
            .filter(user_profile=profile, status__in=['ACTIVE', 'PENDING', 'FROZEN'], end_date__gte=timezone.localdate())
            .exclude(parq_status='COMPLETED')
        )

        # A member with a package waiting on PAR-Q is filling it in to book: treat as a new assessment
        if prior_count > 0 and not parq_decision and not allow_revision and pending_parq_mems:
            parq_decision = 'NEW'

        # View-Only Guard: Prevent accidental / silent overwrite from normal member portal viewing flow
        if prior_count > 0 and not parq_decision and not allow_revision:
            return Response({
                'detail': 'A completed PAR-Q health assessment is already on file for this member. Existing answers cannot be overwritten from the normal viewing flow.',
                'code': 'PARQ_ALREADY_COMPLETED',
                'submission_id': str(prev_sub.id),
                'submitted_at': prev_sub.submitted_at.isoformat() if prev_sub.submitted_at else None,
            }, status=status.HTTP_400_BAD_REQUEST)

        # OPTION A: REUSE EXISTING PAR-Q
        if parq_decision == 'REUSE':
            if not prev_sub:
                return Response({
                    'detail': 'No existing completed PAR-Q assessment found to reuse.',
                    'code': 'NO_PARQ_TO_REUSE',
                }, status=status.HTTP_400_BAD_REQUEST)
            # Reusing MUST NOT create a duplicate IntakeSubmission record
            target_mem_id = data.get('membership_id')
            if target_mem_id:
                targets = list(Membership.objects.using(alias).filter(id=target_mem_id, user_profile=profile))
            else:
                targets = pending_parq_mems
            for target_m in targets:
                target_m.parq_status = 'COMPLETED'
                target_m.parq_submission = prev_sub
                target_m.parq_completed_at = prev_sub.submitted_at
                target_m.save(using=alias, update_fields=['parq_status', 'parq_submission', 'parq_completed_at', 'updated_at'])
            return Response({
                'detail': f"Existing PAR-Q from {prev_sub.submitted_at.strftime('%b %d, %Y')} reused successfully. Historical record preserved.",
                'is_cleared': True,
                'status_badge': 'PAR-Q Cleared',
                'submission_id': str(prev_sub.id),
                'is_reused': True,
            }, status=status.HTTP_200_OK)

        has_valid_signature = bool(uploaded_sig) or (
            bool(signature_data) and (
                str(signature_data).startswith('data:image/') or
                str(signature_data).startswith('/media/') or
                len(str(signature_data)) >= 100
            )
        )

        if not has_valid_signature:
            logger.warning(
                'PARQ submit without valid signature: user=%s profile=%s decision=%s content_type=%s data_keys=%s file_keys=%s sig_type=%s sig_len=%s sig_head=%r',
                getattr(user, 'id', None), getattr(profile, 'id', None), parq_decision or '-',
                request.content_type, sorted(list(data.keys()))[:40] if hasattr(data, 'keys') else type(data).__name__,
                sorted(list(request.FILES.keys())), type(signature_data).__name__, len(str(signature_data or '')),
                str(signature_data or '')[:40],
            )

        # OPTION B: EDIT EXISTING PAR-Q (Create audited revision with new signature)
        if parq_decision == 'EDIT' or allow_revision:
            is_edit = True
            rev_num = prior_count + 1
            if not has_valid_signature:
                return Response({
                    'detail': 'A newly drawn digital signature is required when creating a revised PAR-Q assessment.',
                    'code': 'NEW_SIGNATURE_REQUIRED',
                }, status=status.HTTP_400_BAD_REQUEST)

        # OPTION C: FILL OUT A NEW PAR-Q (Independent submission with new signature)
        elif parq_decision == 'NEW':
            is_edit = False
            rev_num = prior_count + 1
            if not has_valid_signature:
                return Response({
                    'detail': 'A newly drawn digital signature is required when completing a new PAR-Q assessment.',
                    'code': 'SIGNATURE_REQUIRED',
                }, status=status.HTTP_400_BAD_REQUEST)

        # First-time submission
        else:
            is_edit = False
            rev_num = 1
            if not has_valid_signature:
                return Response({
                    'detail': 'A valid drawn digital signature is required to complete the health assessment.',
                    'code': 'SIGNATURE_REQUIRED',
                }, status=status.HTTP_400_BAD_REQUEST)

        meta_info = {
            'is_edit': is_edit,
            'revision_number': rev_num,
            'channel': 'MEMBER_PORTAL',
            'signer_type': 'MEMBER_DIRECT',
            'accepted_by_name': f"{getattr(user, 'first_name', '')} {getattr(user, 'last_name', '')}".strip() or user.email,
            'previous_submission_id': str(prev_sub.id) if (is_edit and prev_sub) else None,
            'submission_type': 'REVISION' if is_edit else ('NEW_ASSESSMENT' if parq_decision == 'NEW' else 'INITIAL'),
            'parq_decision': parq_decision or ('INITIAL' if prior_count == 0 else 'EDIT'),
        }

        # 2. Persist authoritative IntakeSubmission (compress signature to disk if file/Base64)
        from .services_storage import save_compressed_signature
        sig_input = uploaded_sig if uploaded_sig else (signature_data if signature_data else None)
        stored_signature = save_compressed_signature(sig_input, tenant_slug=alias) if sig_input else None

        submission = IntakeSubmission(
            intake_form=form,
            user_profile=profile,
            submitted_by_user=user,
            agreement_accepted=bool(agreement_accepted),
            agreement_accepted_at=now if agreement_accepted else None,
            agreement_text_snapshot=form.agreement_text if form else '',
            form_snapshot={'name': form.name, 'version': form.version_number} if form else {},
            metadata=meta_info,
            signature_data=stored_signature,
            signature_date=now if sig_input else None,
            signer_identity=f"{getattr(user, 'first_name', '')} {getattr(user, 'last_name', '')}".strip() or user.email,
            signer_ip=request.META.get('REMOTE_ADDR'),
            signer_user_agent=request.META.get('HTTP_USER_AGENT', '')[:500],
            status='COMPLETED',
            submitted_at=now,
        )
        submission.save(using=alias)

        # 3. Save answers with full question snapshots & revision carryover
        answers_dict = data.get('answers') or data.get('par_q') or data.get('responses') or data
        if isinstance(answers_dict, str):
            try:
                answers_dict = json.loads(answers_dict)
            except Exception:
                pass
        if isinstance(answers_dict, list):
            mapped_dict = {}
            for item in answers_dict:
                if isinstance(item, dict):
                    q_key = str(item.get('question_id') or item.get('id') or '')
                    val_item = item.get('value', item.get('answer', item.get('text_value')))
                    if q_key:
                        mapped_dict[q_key] = val_item
                    if item.get('order'):
                        mapped_dict[f"q_{item['order']}"] = val_item
                        mapped_dict[str(item['order'])] = val_item
            answers_dict = mapped_dict

        snapshot_questions = []

        if form:
            form_questions = list(form.questions.using(alias).filter(status='ACTIVE').order_by('display_order'))
            processed_q_ids = set()

            for q in form_questions:
                processed_q_ids.add(str(q.id))
                val = None
                if isinstance(answers_dict, dict):
                    # Check exact UUID match, order keys (e.g. q_1, 1), and slug
                    if str(q.id) in answers_dict:
                        val = answers_dict[str(q.id)]
                    elif f"q_{q.display_order}" in answers_dict:
                        val = answers_dict[f"q_{q.display_order}"]
                    elif str(q.display_order) in answers_dict:
                        val = answers_dict[str(q.display_order)]

                # Carry over previous answer on revision if unchanged/unprovided
                if val is None and prev_sub:
                    prev_ans = prev_sub.answers.filter(question=q).first()
                    if prev_ans:
                        if prev_ans.boolean_value is not None:
                            val = prev_ans.boolean_value
                        elif prev_ans.numeric_value is not None:
                            val = float(prev_ans.numeric_value)
                        elif prev_ans.date_value is not None:
                            val = prev_ans.date_value.isoformat()
                        elif prev_ans.json_value is not None:
                            val = prev_ans.json_value
                        elif prev_ans.text_value:
                            val = prev_ans.text_value

                # Persist answer record
                ans = IntakeAnswer(submission=submission, question=q)
                if isinstance(val, bool):
                    ans.boolean_value = val
                elif isinstance(val, (int, float)):
                    ans.numeric_value = val
                elif isinstance(val, (dict, list)):
                    ans.json_value = val
                else:
                    ans.text_value = str(val) if val is not None else ''
                ans.save(using=alias)

                snapshot_questions.append({
                    'id': str(q.id),
                    'question_text': q.question_text,
                    'question_type': q.question_type,
                    'category': q.category,
                    'is_sensitive': q.is_sensitive,
                    'submitted_answer': val,
                })

        # Update submission with authoritative questions & answers snapshot
        submission.form_snapshot = {
            'form_title': form.name if form else 'PAR-Q Form',
            'version_number': form.version_number if form else 1,
            'agreement_title': form.agreement_title if form else 'Physical Activity Readiness & Assumption of Risk Agreement',
            'questions': snapshot_questions,
        }
        submission.save(using=alias, update_fields=['form_snapshot'])

        # 4. Authoritatively update member memberships to COMPLETED
        active_memberships = Membership.objects.using(alias).filter(
            user_profile=profile, status__in=['ACTIVE', 'PENDING', 'FROZEN']
        )
        for mem in active_memberships:
            mem.parq_status = 'COMPLETED'
            mem.parq_completed_at = now
            mem.parq_submission = submission
            mem.parq_form = form
            mem.save(using=alias, update_fields=['parq_status', 'parq_completed_at', 'parq_submission', 'parq_form'])

        # 5. Backward compatibility sync in address_json
        current_data = profile.address_json or {}
        current_data['onboarding'] = {
            'completed_at': now.isoformat(),
            'submission_id': str(submission.id),
            'is_cleared': True,
            'signature_present': bool(signature_data),
            'revision_number': rev_num,
            'is_edit': is_edit,
        }
        profile.address_json = current_data
        profile.save(using=alias, update_fields=['address_json'])

        detail_msg = f"PAR-Q health assessment updated (Revision #{rev_num}) and recorded in studio records." if is_edit else "PAR-Q health assessment submitted and digitally confirmed."

        return Response({
            'detail': detail_msg,
            'is_cleared': True,
            'status_badge': 'PAR-Q Cleared',
            'submission_id': str(submission.id),
            'is_edit': is_edit,
            'revision_number': rev_num,
            'memberships_updated': active_memberships.count(),
        })


class MobilePTAppointmentsView(APIView):
    """
    GET, POST /api/v1/mobile/pt/appointments/
    Lists and books 1-on-1 Personal Training appointments for authenticated members.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from .models_appointments import Appointment
        appts = (
            Appointment.objects.using(alias)
            .filter(user_profile=profile)
            .select_related('appointment_type', 'branch')
            .prefetch_related('assigned_trainers__trainer_profile__employee_profile__user_profile__user')
            .order_by('-start_at')
        )

        results = []
        for a in appts:
            assigned = a.assigned_trainers.first()
            trainer_name = 'SWEAT Master Coach'
            trainer_photo = ''
            trainer_designation = 'Personal Trainer'
            if assigned and assigned.trainer_profile:
                t_prof = assigned.trainer_profile
                emp = getattr(t_prof, 'employee_profile', None)
                if emp:
                    trainer_designation = emp.designation or trainer_designation
                    if emp.user_profile and emp.user_profile.user:
                        u = emp.user_profile.user
                        trainer_name = f"{u.first_name} {u.last_name}".strip()
                        trainer_photo = u.avatar_url or ''

            results.append({
                'id': str(a.id),
                'appointment_number': f"PT-{str(a.id)[:8].upper()}",
                'type_name': a.appointment_type.name if a.appointment_type else '1-on-1 Personal Training',
                'status': a.status,
                'start_at': a.start_at.isoformat() if a.start_at else None,
                'end_at': a.end_at.isoformat() if a.end_at else None,
                'trainer_name': trainer_name,
                'trainer_avatar': trainer_photo,
                'trainer_designation': trainer_designation,
                'branch_name': a.branch.name if a.branch else 'SWEAT Studio',
                'notes': a.notes or '',
            })
        return Response(results)

    def post(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from .models_appointments import Appointment, AppointmentType, AppointmentTrainer

        data = request.data
        trainer_id = data.get('trainer_id')
        start_at_str = data.get('start_at')
        if not start_at_str and data.get('appointment_date') and data.get('start_time'):
            start_at_str = f"{data.get('appointment_date')}T{data.get('start_time')}:00"
        duration_minutes = int(data.get('duration_minutes', 60))
        focus = data.get('focus') or data.get('focus_area') or 'Pilates Core & Athletic Conditioning'
        notes = data.get('notes', f"Focus: {focus}")

        if not start_at_str:
            return Response({'detail': 'start_at date and time is required.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            start_at = datetime.fromisoformat(start_at_str)
            if timezone.is_naive(start_at):
                start_at = timezone.make_aware(start_at)
        except Exception:
            return Response({'detail': 'Invalid datetime format for start_at.'}, status=status.HTTP_400_BAD_REQUEST)

        end_at = start_at + timedelta(minutes=duration_minutes)

        org = Organization.objects.using(alias).filter(status='ACTIVE').first()
        branch = getattr(user, 'home_branch', None) or Branch.objects.using(alias).filter(status='ACTIVE').first()

        appt_type = AppointmentType.objects.using(alias).filter(status='ACTIVE').first()
        if not appt_type:
            appt_type = AppointmentType.objects.using(alias).create(
                organization=org,
                code='PT-1ON1',
                name='1-on-1 Personal Training',
                default_duration_minutes=60,
                default_delivery_mode='OFFLINE',
                requires_trainer=True,
                status='ACTIVE',
            )

        from django.core.exceptions import ValidationError as DjangoValidationError
        from .services_memberships import MembershipLifecycleService

        try:
            with transaction.atomic(using=alias):
                appt = Appointment.objects.using(alias).create(
                    branch=branch,
                    appointment_type=appt_type,
                    user_profile=profile,
                    start_at=start_at,
                    end_at=end_at,
                    status='CONFIRMED',
                    booking_source='WEB',
                    notes=notes,
                )
                pt_mem, pt_ent, _ = MembershipLifecycleService.reserve_pt_session(
                    user_profile=profile,
                    appointment_id=appt.id,
                    db_alias=alias,
                    actor_user=user,
                )
                appt.membership_id = pt_mem.id
                appt.entitlement_id = pt_ent.id
                appt.save(using=alias, update_fields=['membership_id', 'entitlement_id'])

                if trainer_id:
                    trainer_prof = TrainerProfile.objects.using(alias).filter(id=trainer_id).first()
                    if trainer_prof:
                        AppointmentTrainer.objects.using(alias).create(
                            appointment=appt,
                            trainer_profile=trainer_prof,
                            role='LEAD',
                        )
        except DjangoValidationError as exc:
            detail_msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            return Response(
                {'detail': detail_msg, 'code': getattr(exc, 'code', None) or 'PT_ENTITLEMENT_REQUIRED'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response({
            'detail': '1-on-1 Personal Training session scheduled successfully!',
            'appointment_id': str(appt.id),
            'appointment_number': f"PT-{str(appt.id)[:8].upper()}",
            'status': appt.status,
            'start_at': appt.start_at.isoformat(),
        }, status=status.HTTP_201_CREATED)


class MobileCancelPTAppointmentView(APIView):
    """
    POST /api/v1/mobile/pt/appointments/<uuid:appointment_id>/cancel/
    Cancels a member's 1-on-1 Personal Training appointment.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, appointment_id):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from .models_appointments import Appointment
        from .services_memberships import MembershipLifecycleService
        try:
            appt = Appointment.objects.using(alias).get(id=appointment_id, user_profile=profile)
        except Appointment.DoesNotExist:
            return Response({'detail': 'Appointment not found.'}, status=status.HTTP_404_NOT_FOUND)

        if appt.status != 'CANCELLED':
            with transaction.atomic(using=alias):
                appt.status = 'CANCELLED'
                appt.save(using=alias, update_fields=['status'])
                MembershipLifecycleService.release_pt_session(
                    membership_id=appt.membership_id,
                    entitlement_id=appt.entitlement_id,
                    appointment_id=appt.id,
                    db_alias=alias,
                    actor_user=user,
                )

        return Response({
            'detail': 'Personal Training appointment cancelled successfully.',
            'appointment_id': str(appt.id),
            'status': 'CANCELLED',
        }, status=status.HTTP_200_OK)


class MobileLeadCaptureView(APIView):
    """
    POST /api/v1/mobile/leads/
    Public, unauthenticated lead creation endpoint.
    Accepts complete lead intake payload (First Name, Last Name, Email, Phone, Gender,
    Birthday, Branch, Program, Country, Location/Area, Goal) and creates the prospect
    directly in the CRM Leads panel with Round-Robin representative assignment.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        data = request.data or {}
        first_name = (data.get('first_name') or data.get('firstName') or '').strip()
        last_name = (data.get('last_name') or data.get('lastName') or '').strip()
        email = (data.get('email') or data.get('emailAddress') or '').strip().lower()
        phone = (data.get('phone') or data.get('contactNumber') or '').strip()

        if not first_name:
            return Response(
                {'detail': 'First name is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not email and not phone:
            return Response(
                {'detail': 'Either email address or contact number is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        alias, tenant = _resolve_mobile_tenant_and_db(request)
        if not alias or not tenant:
            return Response(
                {
                    'detail': 'Organization not found or inactive. Please specify a valid organization.',
                    'code': 'TENANT_NOT_FOUND',
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        with transaction.atomic(using=alias):
            org = Organization.objects.using(alias).filter(status='ACTIVE').order_by('-created_at').first()
            if not org:
                return Response(
                    {'detail': 'Studio organization configuration not found.'},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR
                )

            # Resolve Branch safely
            branch_id = data.get('branch_id') or data.get('location_id') or data.get('locationId')
            branch_name = data.get('branch_name') or data.get('branch')
            branch = None
            if branch_id and isinstance(branch_id, str):
                try:
                    uuid.UUID(str(branch_id).strip())
                    branch = Branch.objects.using(alias).filter(id=branch_id, status='ACTIVE').first()
                except (ValueError, TypeError):
                    branch = None
            if not branch and branch_name and isinstance(branch_name, str):
                branch = Branch.objects.using(alias).filter(name__icontains=branch_name.strip(), status='ACTIVE').first()
            if not branch:
                branch = Branch.objects.using(alias).filter(status='ACTIVE').first()

            # Resolve Program
            program_id = data.get('interested_program_id') or data.get('program_id')
            program_name = data.get('interested_in') or data.get('program_name')
            program = None
            _progs = Program.objects.using(alias).filter(status='ACTIVE', organization=org)
            if program_id:
                program = _progs.filter(id=program_id).first()
            if not program and program_name:
                # exact name first, then partial - only this studio's active programs
                program = (_progs.filter(name__iexact=program_name.strip()).first()
                           or _progs.filter(name__icontains=program_name.strip()).order_by('display_order', 'name').first())

            # Resolve Lead Source
            source_code = data.get('lead_source') or 'MOBILE_APP'
            lead_source, _ = LeadSource.objects.using(alias).get_or_create(
                organization=org,
                code=source_code,
                defaults={'name': 'Mobile App', 'source_type': 'MOBILE_APP', 'status': 'ACTIVE'}
            )

            # Build extra enrichment fields
            extra_fields = {}
            if data.get('gender'):
                extra_fields['gender'] = data.get('gender')
            if data.get('date_of_birth') or data.get('birthday'):
                extra_fields['date_of_birth'] = data.get('date_of_birth') or data.get('birthday')
            if data.get('fitness_goal') or data.get('goal'):
                extra_fields['fitness_goal'] = data.get('fitness_goal') or data.get('goal')
            if data.get('area') or data.get('location'):
                extra_fields['area'] = data.get('area') or data.get('location')
            if data.get('country'):
                extra_fields['country'] = data.get('country')
            if program:
                extra_fields['interested_program'] = program

            # Auto-create or update CRM Lead
            from .services_crm import leads_matching_contact
            lead = leads_matching_contact(Lead.objects.using(alias), phone, email).order_by('-created_at').first()

            if not lead:
                lead = CRMLeadService.create_lead(
                    organization=org,
                    first_name=first_name,
                    last_name=last_name or '',
                    phone=phone or '',
                    email=email,
                    branch=branch,
                    lead_source=lead_source,
                    assigned_sales_user=None,  # Runs configured auto-assignment (Round-Robin)
                    actor_user=None,
                    extra_fields=extra_fields,
                    db_alias=alias,
                )
                created = True
            else:
                created = False
                updated_fields = []
                if branch and not lead.branch:
                    lead.branch = branch
                    updated_fields.append('branch')
                if program and not lead.interested_program:
                    lead.interested_program = program
                    updated_fields.append('interested_program')
                for k, v in extra_fields.items():
                    if hasattr(lead, k) and not getattr(lead, k):
                        setattr(lead, k, v)
                        updated_fields.append(k)
                if updated_fields:
                    lead.save(using=alias, update_fields=updated_fields)

        return Response({
            'status': 'success',
            'lead_id': str(lead.id),
            'message': 'Lead registered successfully. Details are visible in the CRM Leads panel.',
            'lead': {
                'id': str(lead.id),
                'first_name': lead.first_name,
                'last_name': lead.last_name,
                'email': lead.email_normalized,
                'phone': lead.phone_normalized,
                'status': lead.current_status,
                'branch': branch.name if branch else None,
                'is_new': created,
            }
        }, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)



class MobileClassCategoriesView(APIView):
    """
    GET /api/v1/mobile/categories/
    Lists active class categories (formats) for the tenant.
    """
    permission_classes = [AllowAny]

    def get(self, request):
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            return Response([], status=status.HTTP_200_OK)

        categories = (
            ClassCategory.objects.using(alias)
            .filter(status='ACTIVE')
            .order_by('display_order', 'name')
        )
        results = [
            {'id': str(c.id), 'code': c.code, 'name': c.name, 'description': c.description or ''}
            for c in categories
        ]
        return Response(results)


class MobileMembershipActionsView(APIView):
    """
    GET /api/v1/mobile/memberships/actions/
    Returns member-facing options and policies for:
    - Renew Membership (fixed current program, selectable branch, filtered packages)
    - Upgrade Package (change branch, program, package with authoritative price diff)
    - Extend Validity (dynamic duration options & fees from CRM config, self-service checkout)
    - Freeze Membership (dynamic duration limits & fees from CRM config, self-service checkout)
    - Active freeze state, PAR-Q status, and Razorpay configuration
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        def _extract_pkg_sessions_and_days(v):
            if not v:
                return {'home_sessions': 0, 'passport_sessions': 0, 'total_sessions': 12, 'is_unlimited': False, 'days': 30}
            days = getattr(v, 'validity_days', None) or getattr(v, 'total_days', None)
            if not days:
                val = getattr(v, 'duration_value', 30) or 30
                u = str(getattr(v, 'duration_unit', 'MONTH') or 'MONTH').upper().rstrip('S')
                if u == 'DAY':
                    days = val
                elif u == 'WEEK':
                    days = val * 7
                elif u == 'MONTH':
                    days = val * 30
                elif u == 'YEAR':
                    days = val * 365
                else:
                    days = val
            home_sess = 0
            cross_sess = 0
            is_unlimited = bool(getattr(v, 'is_trial', False) or getattr(v, 'is_trial_package', False))
            try:
                ents = list(v.entitlement_definitions.using(alias).all())
                if ents:
                    for ed in ents:
                        if getattr(ed, 'is_unlimited', False):
                            is_unlimited = True
                        etype = str(getattr(ed, 'entitlement_type', '')).upper()
                        u_count = int(getattr(ed, 'allocated_units', 0) or 0)
                        if 'CROSS' in etype or 'PASSPORT' in etype:
                            cross_sess += u_count
                        else:
                            home_sess += u_count
                else:
                    raw_sc = getattr(v, 'session_count', None)
                    home_sess = int(raw_sc) if raw_sc is not None else 12
            except Exception:
                raw_sc = getattr(v, 'session_count', None)
                home_sess = int(raw_sc) if raw_sc is not None else 12
            # Passport (cross-branch) is a cap WITHIN the base sessions, not an additive pool:
            # a cross-branch booking also consumes a home session, so the true bookable total is
            # the home pool alone. Do NOT add cross_sess, or the total is overstated (e.g. 144->172).
            tot = 999 if is_unlimited else home_sess
            return {
                'home_sessions': home_sess,
                'passport_sessions': cross_sess,
                'total_sessions': tot,
                'is_unlimited': is_unlimited,
                'days': int(days or 30),
            }

        def _get_ver_days(v):
            return _extract_pkg_sessions_and_days(v)['days']

        def _get_ver_sessions(v):
            return _extract_pkg_sessions_and_days(v)['total_sessions']

        from decimal import Decimal
        from django.db.models import Q
        from .models_memberships import (
            Membership, MembershipFreeze, MembershipChangeRequest,
            MembershipRenewalPolicy, Package, PackageVersion, PackagePrice
        )
        from .models_catalog import Program
        from .models_workforce import Branch
        from .models_govern import OrganizationSettings
        from .models_crm import IntakeSubmission
        from .services_razorpay import RazorpayService

        _am_now = timezone.now().date()  # running-first-fix
        active_m = (
            Membership.objects.using(alias)
            .filter(user_profile=profile, status='ACTIVE', end_date__gte=_am_now)
            .filter(models.Q(start_date__lte=_am_now) | models.Q(start_date__isnull=True))
            .select_related('package', 'package_version', 'program', 'home_branch')
            .order_by('end_date', '-created_at')
            .first()
        ) or (
            Membership.objects.using(alias)
            .filter(user_profile=profile)
            .select_related('package', 'package_version', 'program', 'home_branch')
            .order_by('-created_at')
            .first()
        )

        org = getattr(user, 'organization', None)
        if not org and active_m and active_m.package:
            org = active_m.package.organization
        if not org:
            org = Organization.objects.using(alias).first()

        branch_qs = Branch.objects.using(alias).filter(status='ACTIVE')
        if org:
            branch_qs = branch_qs.filter(organization=org)
        if branch_qs.exclude(code='').exists():
            branch_qs = branch_qs.exclude(code='')
        raw_branches = list(
            branch_qs.values(
                'id', 'name', 'code', 'address', 'address_line_1',
                'location__name', 'location__city', 'location__state'
            )
        )
        branches = [
            {
                'id': str(b['id']),
                'name': b['name'],
                'code': b['code'],
                'address': b.get('address') or '',
                'address_line_1': b.get('address_line_1') or '',
                'location_name': b.get('location__name') or '',
                'city': b.get('location__city') or '',
                'state': b.get('location__state') or '',
            }
            for b in raw_branches
        ]

        programs_qs = Program.objects.using(alias).filter(status='ACTIVE')
        if org:
            programs_qs = programs_qs.filter(organization=org)
        # Only include commercial programs that have active commercial packages available for self-service purchase/upgrade
        programs_qs = (
            programs_qs.filter(packages__status='ACTIVE')
            .distinct()
            .order_by('display_order', 'name')
        )
        programs = list(
            programs_qs.values('id', 'name', 'code')
        )

        # Retrieve dynamic settings for extension & freeze
        os_obj = None
        if org:
            os_obj = OrganizationSettings.objects.using(alias).filter(organization=org).first()
        if not os_obj:
            os_obj = OrganizationSettings.objects.using(alias).filter(allow_member_freeze=True).first() or OrganizationSettings.objects.using(alias).first()
        cfg = getattr(os_obj, 'membership_config', {}) or {}
        ext_cfg = cfg.get('extension_policy', {})
        frz_cfg = cfg.get('freeze_policy', {})
        tax_pct = float(getattr(os_obj, 'tax_rate_pct', 18.0) or 18.0)

        # Retrieve authoritative policy config from MembershipPolicyConfig
        from .services_memberships import MembershipLifecycleService
        pol_cfg = MembershipLifecycleService.get_policy_config(org, db_alias=alias)
        ext_max_days = int(pol_cfg.extension_max_days or 90)
        ext_min_days = int(pol_cfg.extension_min_days or 1)
        ext_fee_per_day = float(pol_cfg.extension_per_day_fee or 50.0)
        ext_activation_fee = float(pol_cfg.extension_activation_fee or 0.0)
        ext_tax_inclusive = bool(getattr(pol_cfg, 'charges_tax_inclusive', True))

        # Build dynamic extension options (preset tiers + date picker allowance up to ext_max_days)
        ext_options_list = ext_cfg.get('available_options')
        if not ext_options_list:
            preset_days = [d for d in [7, 14, 30, 60, 90] if d <= ext_max_days]
            ext_options_list = []
            for d in preset_days:
                gross = round(ext_fee_per_day * d, 2)
                if ext_tax_inclusive:
                    # Member pays exactly ₹(fee_per_day × days); GST is a component inside it.
                    total = gross
                    b_fee = round(total / (1.0 + tax_pct / 100.0), 2)
                    t_amt = round(total - b_fee, 2)
                else:
                    b_fee = gross
                    t_amt = round(b_fee * (tax_pct / 100.0), 2)
                    total = round(b_fee + t_amt, 2)
                ext_options_list.append({
                    'days': d,
                    'base_fee': b_fee,
                    'tax_pct': tax_pct,
                    'tax_amount': t_amt,
                    'total_fee': total,
                    'tax_inclusive': ext_tax_inclusive,
                    'name': f"{d} Days Extension",
                })

        # Build dynamic freeze options (honoring org config override when present, else MembershipPolicyConfig 3-60d / 3 per cycle)
        freeze_enabled = frz_cfg.get('enabled', getattr(os_obj, 'allow_member_freeze', True))
        freeze_min_days = int(frz_cfg.get('min_days') if frz_cfg.get('min_days') is not None else (pol_cfg.freeze_min_days or 3))
        freeze_max_days = int(frz_cfg.get('max_days') if frz_cfg.get('max_days') is not None else (pol_cfg.freeze_max_days or 60))
        freeze_max_cycles = int(frz_cfg.get('max_freezes_per_cycle') if frz_cfg.get('max_freezes_per_cycle') is not None else (getattr(pol_cfg, 'freeze_max_count_per_cycle', 3) or 3))
        freeze_fee_fixed = float(frz_cfg.get('fee_fixed', 0.0))
        freeze_fee_per_day = float(frz_cfg.get('fee_per_day', float(pol_cfg.freeze_per_day_fee or 50.0)))

        # Passport (cross-branch) top-up policy. Fee precedence mirrors freeze:
        #   package cross-branch extra_unit_price  (most specific)
        #   > membership_config.passport_config.cost_per_session  (CRM admin knob, shared with CRM)
        #   > MembershipPolicyConfig.passport_per_session_fee     (policy default)
        #   > 99. Keeps the mobile quote equal to the CRM-configured price.
        psp_cfg = cfg.get('passport_config', {}) or {}
        passport_enabled = bool(psp_cfg.get('is_enabled', getattr(pol_cfg, 'passport_enabled', True)))
        _psp_cost = psp_cfg.get('cost_per_session')
        if _psp_cost not in (None, ''):
            passport_fee_per_session = float(_psp_cost)
        else:
            passport_fee_per_session = float(getattr(pol_cfg, 'passport_per_session_fee', None) or 99.0)
        if active_m and getattr(active_m, 'package_version', None):
            _ppdef = active_m.package_version.entitlement_definitions.using(alias).filter(
                entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH']
            ).first()
            if _ppdef and getattr(_ppdef, 'extra_unit_price', None) and _ppdef.extra_unit_price > 0:
                passport_fee_per_session = float(_ppdef.extra_unit_price)
        passport_options = {
            'enabled': passport_enabled,
            'fee_per_session': passport_fee_per_session,
            'tax_pct': 0.0,
            'currency': 'INR',
            'requires_approval': False,
            'policy_note': 'Passport sessions let you book classes at branches outside your home branch. Using one also consumes a home session.',
        }

        # Check existing PAR-Q
        prior_parq = IntakeSubmission.objects.using(alias).filter(user_profile=profile, status='COMPLETED').order_by('-submitted_at').first()
        parq_info = {
            'has_completed_parq': prior_parq is not None,
            'submission_id': str(prior_parq.id) if prior_parq else None,
            'submitted_at': prior_parq.submitted_at.isoformat() if prior_parq and prior_parq.submitted_at else None,
            'is_cleared': (getattr(prior_parq, 'is_cleared', prior_parq.status == 'COMPLETED') if prior_parq else False),
            'form_title': ((getattr(prior_parq.intake_form, 'name', None) or getattr(prior_parq.intake_form, 'title', 'Physical Activity Readiness Questionnaire')) if (prior_parq and getattr(prior_parq, 'intake_form', None)) else 'Physical Activity Readiness Questionnaire'),
        }

        # Razorpay Key
        razorpay_key_id = 'rzp_test_placeholder'
        if RazorpayService.is_configured(db_alias=alias):
            razorpay_key_id, _ = RazorpayService.get_credentials(db_alias=alias)

        if not active_m:
            return Response({
                'has_membership': False,
                'active_membership': None,
                'branches': branches,
                'programs': programs,
                'renew_options': [],
                'upgrade_options': [],
                'extend_options': {
                    'enabled': ext_cfg.get('enabled', True),
                    'available_options': ext_options_list,
                    'requires_approval': False,
                    'policy_note': 'Self-service extensions are processed immediately with secure checkout.',
                },
                'freeze_options': {
                    'enabled': freeze_enabled,
                    'min_days': freeze_min_days,
                    'max_days': freeze_max_days,
                    'fee_fixed': freeze_fee_fixed,
                    'fee_per_day': freeze_fee_per_day,
                    'tax_pct': tax_pct,
                    'requires_approval': False,
                    'policy_note': 'Freezes pause your membership and extend validity by the frozen period.',
                },
                'passport_options': passport_options,
                'active_freeze': None,
                'parq_info': parq_info,
                'razorpay_key_id': razorpay_key_id,
            })

        # Calculate session / credit balance cleanly (fractional-safe for CREDIT_WALLET)
        from .services_bookings import BookingWaitlistAttendanceService
        is_credit_active, _ = BookingWaitlistAttendanceService.get_membership_credit_entitlement(active_m, db_alias=alias)
        active_perks = BookingWaitlistAttendanceService.get_membership_effective_perks(active_m, db_alias=alias)
        active_guest_passes = BookingWaitlistAttendanceService.get_member_guest_pass_summary(active_m, db_alias=alias)
        total_sessions_dec = Decimal('0.00')
        remaining_sessions_dec = Decimal('0.00')
        used_sessions_dec = Decimal('0.00')
        for ent in active_m.entitlements.using(alias).all():
            _etype = str(getattr(ent, 'entitlement_type', '') or '').upper()
            if 'CROSS' in _etype or 'PASSPORT' in _etype:
                continue
            alloc = Decimal(str(getattr(ent, 'allocated_units', None) or getattr(ent, 'total_units', 0) or 0))
            cons = Decimal(str(getattr(ent, 'consumed_units', 0) or 0))
            total_sessions_dec += alloc
            used_sessions_dec += cons
            remaining_sessions_dec += max(Decimal('0.00'), alloc - cons)
        total_sessions = float(round(total_sessions_dec, 2)) if is_credit_active else int(total_sessions_dec)
        used_sessions = float(round(used_sessions_dec, 2)) if is_credit_active else int(used_sessions_dec)
        remaining_sessions = float(round(remaining_sessions_dec, 2)) if is_credit_active else int(remaining_sessions_dec)

        today = timezone.now().date()
        days_remaining = max(0, (active_m.end_date - today).days) if active_m.end_date else 0

        # Check active freeze
        active_freeze_rec = (
            MembershipFreeze.objects.using(alias)
            .filter(membership=active_m, status__in=['ACTIVE', 'SCHEDULED'])
            .order_by('-freeze_from')
            .first()
        )
        active_freeze_data = None
        if active_freeze_rec:
            active_freeze_data = {
                'id': str(active_freeze_rec.id),
                'freeze_from': active_freeze_rec.freeze_from.isoformat(),
                'freeze_until': active_freeze_rec.freeze_until.isoformat(),
                'days': active_freeze_rec.extend_membership_days or (active_freeze_rec.freeze_until - active_freeze_rec.freeze_from).days,
                'status': active_freeze_rec.status,
                'reason': active_freeze_rec.reason_text or '',
            }

        # Optional query param filters for selected branch
        filter_branch_id = request.query_params.get('branch_id')
        effective_branch = active_m.home_branch
        if filter_branch_id:
            found_br = Branch.objects.using(alias).filter(id=filter_branch_id, status='ACTIVE').first()
            if found_br:
                effective_branch = found_br

        # RENEW OPTIONS: Strictly fixed to active_m.program!
        renew_options = []
        from .models_catalog import PackageBranchAvailability, ProgramBranchAvailability
        if active_m.program:
            pkg_qs = (
                Package.objects.using(alias)
                .filter(status='ACTIVE', program=active_m.program)
                .select_related('program')
                .prefetch_related('versions__prices', 'versions__entitlement_definitions', 'branch_availabilities__branch')
            )
            for pkg in pkg_qs:
                ver = pkg.versions.filter(status='ACTIVE').order_by('-version_number').first()
                if not ver:
                    continue
                # Exclude trial packages from self-service renewal
                if getattr(ver, 'is_trial', False) or getattr(ver, 'is_trial_package', False) or getattr(ver, 'only_for_trial', False):
                    continue
                if getattr(ver, 'show_on_app', True) is False and getattr(ver, 'show_on_web', True) is False:
                    continue

                # Authoritative Branch Availability from CRM PackageBranchAvailability
                pbas = PackageBranchAvailability.objects.using(alias).filter(package=pkg, status='ENABLED')
                pkg_branch_ids = [str(b.branch_id) for b in pbas if b.branch and b.branch.status == 'ACTIVE']
                if not pkg_branch_ids and pkg.program:
                    prog_pbas = ProgramBranchAvailability.objects.using(alias).filter(program=pkg.program, is_active=True)
                    pkg_branch_ids = [str(b.branch_id) for b in prog_pbas if b.branch and b.branch.status == 'ACTIVE']

                if filter_branch_id and pkg_branch_ids and filter_branch_id not in pkg_branch_ids:
                    continue

                price_obj = ver.prices.filter(status='ACTIVE').first()
                if not price_obj or float(price_obj.base_price) <= 0:
                    continue
                b_dec, t_pct_dec, t_amt_dec, tot_dec, p_inc_tax = _resolve_package_price_totals(price_obj)
                b_price = float(b_dec)
                t_pct = float(t_pct_dec)
                t_amt = float(t_amt_dec)
                tot = float(tot_dec)
                _rn_prog_name = pkg.program.name if pkg.program else ''
                _rn_disp = format_program_package_name(_rn_prog_name, pkg.name)
                metrics = _extract_pkg_sessions_and_days(ver)
                ver_is_credit = ver.entitlement_definitions.filter(entitlement_type='CREDIT_WALLET').exists()
                ver_perks = BookingWaitlistAttendanceService.get_package_version_perks(ver, db_alias=alias)

                renew_options.append({
                    'package_id': str(pkg.id),
                    'package_version_id': str(ver.id),
                    'name': pkg.name,
                    'display_name': _rn_disp,
                    'display_package_name': _rn_disp,
                    'program_id': str(pkg.program.id),
                    'program_name': _rn_prog_name,
                    'program_code': pkg.program.code,
                    'duration_days': metrics['days'],
                    'session_count': metrics['total_sessions'],
                    'home_sessions': metrics['home_sessions'],
                    'passport_sessions': metrics['passport_sessions'],
                    'is_unlimited': metrics['is_unlimited'],
                    'is_credit_based': ver_is_credit,
                    'perks': ver_perks,
                    'available_branch_ids': pkg_branch_ids,
                    'base_price': b_price,
                    'tax_percent': t_pct,
                    'prices_include_tax': p_inc_tax,
                    'tax_amount': t_amt,
                    'total_price': tot,
                    'currency': price_obj.currency or 'INR',
                })

        # Current membership pricing snapshot for comparison
        cur_total_price = 0.0
        cur_sessions = total_sessions
        cur_days = 0
        if active_m.package_version:
            cur_days = _get_ver_days(active_m.package_version)
            p_obj = active_m.package_version.prices.filter(status='ACTIVE').first()
            if p_obj:
                _, _, _, cur_tot_dec, _ = _resolve_package_price_totals(p_obj)
                cur_total_price = float(cur_tot_dec)

        # UPGRADE OPTIONS: All programs & packages available for upgrade
        upgrade_options = []
        all_pkg_qs = (
            Package.objects.using(alias)
            .filter(status='ACTIVE', program__status='ACTIVE')
            .select_related('program')
            .prefetch_related('versions__prices', 'versions__entitlement_definitions', 'branch_availabilities__branch')
        )
        for pkg in all_pkg_qs:
            ver = pkg.versions.filter(status='ACTIVE').order_by('-version_number').first()
            if not ver:
                continue
            if active_m.package and pkg.id == active_m.package.id and active_m.package_version and ver.id == active_m.package_version.id:
                continue
            # Exclude trial packages from self-service upgrade
            if getattr(ver, 'is_trial', False) or getattr(ver, 'is_trial_package', False) or getattr(ver, 'only_for_trial', False):
                continue
            if getattr(ver, 'show_on_app', True) is False and getattr(ver, 'show_on_web', True) is False:
                continue

            # Branch availability
            pbas = PackageBranchAvailability.objects.using(alias).filter(package=pkg, status='ENABLED')
            pkg_branch_ids = [str(b.branch_id) for b in pbas if b.branch and b.branch.status == 'ACTIVE']
            if not pkg_branch_ids and pkg.program:
                prog_pbas = ProgramBranchAvailability.objects.using(alias).filter(program=pkg.program, is_active=True)
                pkg_branch_ids = [str(b.branch_id) for b in prog_pbas if b.branch and b.branch.status == 'ACTIVE']

            if filter_branch_id and pkg_branch_ids and filter_branch_id not in pkg_branch_ids:
                continue

            price_obj = ver.prices.filter(status='ACTIVE').first()
            if not price_obj or float(price_obj.base_price) <= 0:
                continue
            b_dec, t_pct_dec, t_amt_dec, tot_dec, p_inc_tax = _resolve_package_price_totals(price_obj)
            b_price = float(b_dec)
            t_pct = float(t_pct_dec)
            t_amt = float(t_amt_dec)
            tot = float(tot_dec)
            price_diff = max(0.0, round(tot - cur_total_price, 2))
            metrics = _extract_pkg_sessions_and_days(ver)
            extra_sessions = max(0, int(metrics['total_sessions'] - cur_sessions))
            extra_days = max(0, metrics['days'] - cur_days)
            ver_is_credit = ver.entitlement_definitions.filter(entitlement_type='CREDIT_WALLET').exists()
            ver_perks = BookingWaitlistAttendanceService.get_package_version_perks(ver, db_alias=alias)

            upgrade_options.append({
                'package_id': str(pkg.id),
                'package_version_id': str(ver.id),
                'name': pkg.name,
                'display_name': format_program_package_name(pkg.program.name if pkg.program else '', pkg.name),
                'program_id': str(pkg.program.id) if pkg.program else '',
                'program_name': pkg.program.name if pkg.program else '',
                'program_code': pkg.program.code if pkg.program else '',
                'duration_days': metrics['days'],
                'session_count': metrics['total_sessions'],
                'home_sessions': metrics['home_sessions'],
                'passport_sessions': metrics['passport_sessions'],
                'is_unlimited': metrics['is_unlimited'],
                'is_credit_based': ver_is_credit,
                'perks': ver_perks,
                'available_branch_ids': pkg_branch_ids,
                'base_price': b_price,
                'tax_percent': t_pct,
                'prices_include_tax': p_inc_tax,
                'tax_amount': t_amt,
                'total_price': tot,
                'price_difference': price_diff,
                'additional_sessions': extra_sessions,
                'additional_days': extra_days,
                'currency': price_obj.currency or 'INR',
            })

        _act_prog = active_m.program or (active_m.package.program if active_m.package else None)
        _act_prog_name = _act_prog.name if _act_prog else ''
        _act_pkg_name = active_m.package.name if active_m.package else 'Custom Membership'
        _act_disp = format_program_package_name(_act_prog_name, _act_pkg_name)

        active_membership_data = {
            'id': str(active_m.id),
            'membership_number': active_m.membership_number,
            'status': active_m.status,
            'lifecycle_status': active_m.lifecycle_status,
            'original_end_date': active_m.original_end_date.isoformat() if active_m.original_end_date else None,
            'reactivation_count': active_m.reactivation_count or 0,
            'package_id': str(active_m.package.id) if active_m.package else None,
            'package_name': _act_disp,
            'raw_package_name': _act_pkg_name,
            'display_package_name': _act_disp,
            'package_version_id': str(active_m.package_version.id) if active_m.package_version else None,
            'program_id': str(_act_prog.id) if _act_prog else None,
            'program_name': _act_prog_name or None,
            'program_code': _act_prog.code if _act_prog else None,
            'branch_id': str(active_m.home_branch.id) if active_m.home_branch else None,
            'branch_name': active_m.home_branch.name if active_m.home_branch else None,
            'start_date': str(active_m.start_date) if active_m.start_date else None,
            'end_date': str(active_m.end_date) if active_m.end_date else None,
            'days_remaining': days_remaining,
            'total_sessions': total_sessions,
            'remaining_sessions': remaining_sessions,
            'used_sessions': used_sessions,
            'is_frozen': active_m.status == 'FROZEN',
            'is_credit_based': is_credit_active,
            'perks': active_perks,
            'guest_passes': active_guest_passes,
            'parq_status': active_m.parq_status,
            'parq_completed_at': active_m.parq_completed_at.isoformat() if active_m.parq_completed_at else None,
        }

        upgrade_options = []  # upgrade hidden from the app (permanent, by design)

        # Post-expiry reactivation eligibility (Universal Package Expiry policy). Quoted against
        # the member's current/most-recent package; the app shows the reactivate button only when
        # can_reactivate is True (expired, has remaining sessions, within the 1-year window).
        try:
            react_calc = MembershipLifecycleService.calculate_reactivation(active_m, db_alias=alias)
        except Exception as _re:
            logger.warning("reactivation quote failed: %s", _re)
            react_calc = {'can_reactivate': False}
        try:
            react_info = MembershipLifecycleService.reactivation_info_for_app(active_m, db_alias=alias)
        except Exception as _ri:
            logger.warning("reactivation info failed: %s", _ri)
            react_info = {}
        # Over-allocated Bootcamp mega-pack (staff gave >144 base sessions): block post-expiry
        # reactivation AND validity extension so these packs cannot be prolonged.
        _mp_restricted = _membership_is_megapack_restricted(active_m, alias)
        reactivation_options = {
            'enabled': bool(react_calc.get('can_reactivate')) and not _mp_restricted,
            'can_reactivate': bool(react_calc.get('can_reactivate')) and not _mp_restricted,
            'fee': float(react_calc.get('fee')) if react_calc.get('fee') is not None else float(pol_cfg.reactivation_fee or 999),
            'tax_inclusive': bool(getattr(pol_cfg, 'charges_tax_inclusive', True)),
            'tax_pct': tax_pct,
            'period_days': react_calc.get('period_days', int(pol_cfg.reactivation_period_days or 90)),
            'window_days': react_calc.get('window_days', int(pol_cfg.reactivation_window_days or 365)),
            'window_end_date': react_calc.get('window_end_date'),
            'new_end_date': react_calc.get('new_end_date'),
            'reactivation_count': react_calc.get('reactivation_count', 0),
            'reason': ('This package was issued with an extended session allowance and is not eligible for reactivation.' if _mp_restricted else react_calc.get('error')),
            # Days-based pricing: total = reactivation_fee + fee_per_day * days (min_days..max_days)
            'membership_id': str(active_m.id),
            'reactivation_fee': react_info.get('reactivation_fee'),
            'fee_per_day': react_info.get('fee_per_day'),
            'min_days': react_info.get('min_days', 1),
            'max_days': react_info.get('max_days'),
            'default_days': react_info.get('default_days') or react_info.get('days'),
            'previous_end_date': react_info.get('previous_end_date'),
            'gap_days': react_info.get('gap_days', 0),
            'counts_from': 'PREVIOUS_END_DATE',
            'default_total_amount': react_info.get('total_amount'),
            'remaining_sessions': react_info.get('remaining_sessions'),
            'policy_note': (
                f"Reactivate your expired package: one-time ₹{react_info.get('reactivation_fee', 0):.0f} + "
                f"₹{react_info.get('fee_per_day', 0):.0f}/day, counted from your previous expiry date, inclusive of taxes."
                if react_info else ''
            ),
        }
        return Response({
            'has_membership': True,
            'active_membership': active_membership_data,
            'branches': branches,
            'programs': programs,
            'renew_options': renew_options,
            'upgrade_options': upgrade_options,
            'reactivation_options': reactivation_options,
            'extend_options': {
                'enabled': ext_cfg.get('enabled', True) and not _mp_restricted,
                'can_extend': ext_cfg.get('enabled', True) and not _mp_restricted,
                'restricted': _mp_restricted,
                'message': (MEGAPACK_EXTENSION_BLOCK_MSG if _mp_restricted else ''),
                'available_options': ext_options_list,
                'min_days': ext_min_days,
                'max_days': ext_max_days,
                'fee_per_day': ext_fee_per_day,
                'activation_fee': ext_activation_fee,
                'tax_inclusive': ext_tax_inclusive,
                'tax_pct': tax_pct,
                'max_extension_date': ((active_m.end_date + timedelta(days=ext_max_days)).isoformat() if active_m and active_m.end_date else None),
                'requires_approval': False,
                'policy_note': f'Self-service extensions on the mobile app are permitted up to {ext_max_days} days as configured. Fee is ₹{ext_fee_per_day:.0f}/day inclusive of taxes.',
            },
            'freeze_options': {
                'enabled': freeze_enabled,
                'min_days': freeze_min_days,
                'max_days': freeze_max_days,
                'max_freezes_per_cycle': freeze_max_cycles,
                'fee_fixed': freeze_fee_fixed,
                'fee_per_day': freeze_fee_per_day,
                'tax_pct': tax_pct,
                'requires_approval': False,
                'policy_note': 'Freezing pauses your membership status and shifts your expiry date automatically.',
            },
            'passport_options': passport_options,
            'active_freeze': active_freeze_data,
            'parq_info': parq_info,
            'razorpay_key_id': razorpay_key_id,
        })


class MobileMembershipRenewView(APIView):
    """
    POST /api/v1/mobile/memberships/renew/
    Initiates member-facing renewal checkout.
    - Validates target package belongs to current program (program remains fixed).
    - Supports dynamic branch selection.
    - Handles PAR-Q decision (REUSE, EDIT, NEW).
    - Generates Razorpay checkout order with server-calculated price and tax.
    - Final activation occurs strictly upon verified payment via MobileCheckoutVerifyView.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from decimal import Decimal
        from .models_memberships import Membership, Package, PackageVersion
        from .models_workforce import Branch
        from .models_commerce import Order, OrderItem
        from .models_crm import IntakeSubmission
        from .services_razorpay import RazorpayService

        _am_now = timezone.now().date()  # running-first-fix
        active_m = (
            Membership.objects.using(alias)
            .filter(user_profile=profile, status='ACTIVE', end_date__gte=_am_now)
            .filter(models.Q(start_date__lte=_am_now) | models.Q(start_date__isnull=True))
            .select_related('package', 'package_version', 'program', 'home_branch')
            .order_by('end_date', '-created_at')
            .first()
        ) or (
            Membership.objects.using(alias)
            .filter(user_profile=profile)
            .select_related('package', 'package_version', 'program', 'home_branch')
            .order_by('-created_at')
            .first()
        )
        if not active_m:
            return Response({'detail': 'No membership found to renew.'}, status=status.HTTP_400_BAD_REQUEST)

        package_id = request.data.get('package_id') or (str(active_m.package.id) if active_m.package else None)
        package_version_id = request.data.get('package_version_id')
        branch_id = request.data.get('branch_id')

        package = Package.objects.using(alias).filter(id=package_id, status='ACTIVE').first() if package_id else None
        if not package:
            return Response({'detail': 'Renewal package not found or inactive.'}, status=status.HTTP_404_NOT_FOUND)

        # CRITICAL RULE: Program must remain fixed during renewal!
        if active_m.program and package.program_id != active_m.program_id:
            return Response(
                {'detail': f"Renewal package must belong to your current program '{active_m.program.name}'. Use Upgrade Membership to switch programs."},
                status=status.HTTP_400_BAD_REQUEST
            )

        branch = None
        if branch_id:
            branch = Branch.objects.using(alias).filter(id=branch_id, status='ACTIVE').first()
        if not branch:
            branch = active_m.home_branch or Branch.objects.using(alias).filter(status='ACTIVE').first()

        if package_version_id:
            ver = PackageVersion.objects.using(alias).filter(id=package_version_id, package=package).first()
        else:
            ver = package.versions.using(alias).filter(status='ACTIVE').order_by('-version_number').first()

        if not ver:
            return Response({'detail': 'Active package version not found for renewal.'}, status=status.HTTP_400_BAD_REQUEST)

        price_obj = ver.prices.using(alias).filter(status='ACTIVE').first()
        if not price_obj:
            return Response({'detail': 'Package price not configured.'}, status=status.HTTP_400_BAD_REQUEST)

        # Process authoritative quote & discounts via UnifiedPricingService
        from .services_pricing import UnifiedPricingService
        from .services_rewards import ReferralRewardService
        from .services_discounts import DiscountCouponEngineService as _ENG

        renew_coupon_code = (request.data.get('coupon_code') or '').strip()
        points_to_redeem = request.data.get('points_to_redeem') or request.data.get('points')
        org = branch.organization if branch else (active_m.organization or Organization.objects.using(alias).filter(status='ACTIVE').first())

        if renew_coupon_code:
            _cv = _ENG.validate_coupon(
                code_str=renew_coupon_code,
                user_profile=profile,
                order_subtotal=Decimal('0.00'),
                package=package,
                branch=branch,
                db_alias=alias,
                order_type='RENEWAL',
            )
            if not _cv.get('is_valid'):
                return Response({
                    'detail': _cv.get('reason') or 'Invalid promo code.',
                    'reason_code': _cv.get('reason_code'),
                }, status=status.HTTP_400_BAD_REQUEST)

        quote = UnifiedPricingService.calculate_quote(
            order_type='RENEWAL',
            package_id=str(package.id),
            package_version_id=str(ver.id),
            branch_id=str(branch.id) if branch else None,
            user_profile_id=str(profile.id),
            coupon_code=renew_coupon_code if renew_coupon_code else None,
            db_alias=alias,
        )
        pricing_data = quote.get('pricing') or quote
        base_price = Decimal(str(pricing_data['base_taxable_value'])).quantize(Decimal('0.01'))
        tax_pct = Decimal(str(pricing_data['tax_percentage']))
        tax_amount = Decimal(str(pricing_data['gst_tax_amount'])).quantize(Decimal('0.01'))
        package_subtotal = Decimal(str(pricing_data['final_payable'])).quantize(Decimal('0.01'))
        renew_discount = Decimal(str(pricing_data['discount_amount'])).quantize(Decimal('0.01'))
        renew_original_total = Decimal(str(pricing_data.get('catalog_price', package_subtotal + renew_discount))).quantize(Decimal('0.01'))

        # Reward coin evaluation on post-coupon total
        points_redeemed = Decimal('0.00')
        reward_discount = Decimal('0.00')
        if points_to_redeem:
            try:
                points_redeemed, reward_discount, _ = _evaluate_reward_points_redemption(
                    points_to_redeem=points_to_redeem,
                    net_before_points=package_subtotal,
                    profile=profile,
                    org=org,
                    db_alias=alias,
                )
            except ValidationError as ve:
                err_detail = ve.detail if isinstance(ve.detail, dict) else {'detail': str(ve)}
                return Response(err_detail, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                return Response({'detail': f"Coin redemption error: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)

        total_price = max(Decimal('0.00'), package_subtotal - reward_discount)

        # Process PAR-Q decision via shared helper
        parq_submission_id, parq_decision = _resolve_or_create_checkout_parq(
            request_data=request.data,
            user=user,
            profile=profile,
            org=org,
            branch=branch,
            fallback_form=active_m.parq_form,
            db_alias=alias,
        )
        if not parq_decision:
            parq_decision = str(request.data.get('parq_decision', 'REUSE')).upper().strip()

        # Idempotency check: Reuse existing pending renewal order created in the last 10 minutes ONLY IF inputs match
        ten_mins_ago = timezone.now() - timedelta(minutes=10)
        existing_order = (
            Order.objects.using(alias)
            .filter(
                user_profile=profile,
                order_type='RENEWAL',
                status='PENDING_PAYMENT',
                created_at__gte=ten_mins_ago
            )
            .order_by('-created_at')
            .first()
        )
        if existing_order and existing_order.notes:
            try:
                prev_meta = json.loads(existing_order.notes)
                prev_ver_id = prev_meta.get('package_version_id')
                prev_pkg_id = prev_meta.get('package_id')
                if (
                    (prev_ver_id and prev_ver_id != str(ver.id))
                    or (prev_pkg_id and prev_pkg_id != str(package.id))
                    or (prev_meta.get('coupon_code') or '') != (renew_coupon_code or '')
                    or Decimal(str(prev_meta.get('points_redeemed') or '0')) != points_redeemed
                ):
                    existing_order = None
            except Exception:
                pass

        metadata_dict = {
            'action_type': 'RENEWAL',
            'membership_id': str(active_m.id),
            'branch_id': str(branch.id) if branch else '',
            'package_id': str(package.id),
            'package_version_id': str(ver.id),
            'parq_decision': parq_decision,
            'parq_submission_id': parq_submission_id,
            'coupon_code': renew_coupon_code if renew_coupon_code else None,
            'points_redeemed': str(points_redeemed) if points_redeemed > Decimal('0.00') else None,
            'reward_discount': str(reward_discount) if reward_discount > Decimal('0.00') else None,
        }

        with transaction.atomic(using=alias):
            if existing_order:
                order = existing_order
                order.subtotal = base_price
                order.tax_amount = tax_amount
                order.total_amount = total_price
                order.discount_amount = renew_discount
                order.reward_amount = reward_discount
                order.notes = json.dumps(metadata_dict)
                order.save(using=alias)
            else:
                order_num = f"REN-{uuid.uuid4().hex[:8].upper()}"
                order = Order.objects.using(alias).create(
                    branch=branch,
                    user_profile=profile,
                    order_number=order_num,
                    order_type='RENEWAL',
                    source='MOBILE_APP',
                    status='PENDING_PAYMENT',
                    subtotal=base_price,
                    discount_amount=renew_discount,
                    reward_amount=reward_discount,
                    tax_amount=tax_amount,
                    total_amount=total_price,
                    currency=price_obj.currency or 'INR',
                    notes=json.dumps(metadata_dict),
                )
                OrderItem.objects.using(alias).create(
                    order=order,
                    item_type='PACKAGE',
                    package=package,
                    package_version=ver,
                    package_price=price_obj,
                    item_name_snapshot=f"Membership Renewal: {package.name}",
                    quantity=Decimal('1.00'),
                    unit_price_snapshot=base_price,
                    tax_percent_snapshot=tax_pct,
                    tax_amount=tax_amount,
                    total_amount=package_subtotal,
                )

            # Coins chosen here are only deducted once the order is PAID (signals_ops.order_paid_award_coins).

        # Create Razorpay order
        amount_paise = RazorpayService.convert_inr_to_paise(total_price)
        key_id = 'rzp_test_placeholder'
        rzp_order_id = f"order_test_{order.order_number}"

        if RazorpayService.is_configured(db_alias=alias) and amount_paise > 0:
            key_id, _ = RazorpayService.get_credentials(db_alias=alias)
            try:
                rzp_order = RazorpayService.create_order(
                    amount_paise=amount_paise,
                    receipt=order.order_number,
                    currency=order.currency,
                    notes={
                        'internal_order_id': str(order.id),
                        'user_id': str(user.id),
                        'order_number': order.order_number,
                        'order_type': 'RENEWAL',
                    },
                    db_alias=alias,
                )
                rzp_order_id = rzp_order['id']
                # Persist the Razorpay order id so the reconciler can recover payments
                # even if the app never calls back to verify (prevents paid-but-stuck orders).
                order.gateway_order_id = rzp_order_id
                order.save(using=alias, update_fields=['gateway_order_id', 'updated_at'])
            except Exception as e:
                logger.error("Razorpay order creation failed for renewal: %s", e)
                rzp_order_id = f"order_test_{order.order_number}"

        return Response({
            'order_id': str(order.id),
            'order_number': order.order_number,
            'razorpay_order_id': rzp_order_id,
            'status': order.status,
            'amount': float(total_price),
            'internal_order_id': str(order.id),
            'coupon_applied': bool(renew_discount > 0),
            'coupon_code': renew_coupon_code if renew_discount > 0 else '',
            'original_amount': float(renew_original_total),
            'discount_amount': float(renew_discount),
            'amount_paise': amount_paise,
            'currency': order.currency,
            'razorpay_key_id': key_id,
            'package_name': package.name,
            'branch_name': branch.name if branch else '',
            'detail': 'Existing pending renewal order retrieved. Complete payment to activate your renewed package.' if existing_order else 'Renewal order created. Complete payment to activate your renewed package.',
            'requires_payment': True,
            'is_active': False,
        }, status=status.HTTP_200_OK if existing_order else status.HTTP_201_CREATED)


class MobileMembershipUpgradeView(APIView):
    """
    POST /api/v1/mobile/memberships/upgrade/
    Allows eligible members to upgrade independently without manual approval:
    - Select branch, program, package.
    - Authoritative server-side calculation of price difference, additional entitlements, and taxes.
    - Generates Razorpay checkout order for price difference.
    - Final upgrade executed strictly upon verified payment via MobileCheckoutVerifyView.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        # Self-service membership upgrade is disabled from the app by design (permanent, per
        # management) — upgrades are handled by the studio.
        return Response(
            {'detail': 'Membership upgrades are not available in the app. Please contact the studio.',
             'code': 'UPGRADE_TEMPORARILY_DISABLED'},
            status=status.HTTP_400_BAD_REQUEST,
        )
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from decimal import Decimal
        from .models_memberships import Membership, Package, PackageVersion
        from .models_workforce import Branch
        from .models_catalog import Program
        from .models_commerce import Order, OrderItem
        from .models_crm import IntakeSubmission
        from .services_razorpay import RazorpayService
        from .services_memberships import MembershipLifecycleService

        _am_now = timezone.now().date()  # running-first-fix
        active_m = (
            Membership.objects.using(alias)
            .filter(user_profile=profile, status='ACTIVE', end_date__gte=_am_now)
            .filter(models.Q(start_date__lte=_am_now) | models.Q(start_date__isnull=True))
            .select_related('package', 'package_version', 'program', 'home_branch')
            .order_by('end_date', '-created_at')
            .first()
        ) or (
            Membership.objects.using(alias)
            .filter(user_profile=profile)
            .select_related('package', 'package_version', 'program', 'home_branch')
            .order_by('-created_at')
            .first()
        )
        if not active_m:
            return Response({'detail': 'No active membership found to upgrade.'}, status=status.HTTP_400_BAD_REQUEST)

        # Enforce studio policy upgrade_allowed_window_days (0 or None means unlimited window)
        pol_cfg = MembershipLifecycleService.get_policy_config(active_m.organization, db_alias=alias)
        window_days = getattr(pol_cfg, 'upgrade_allowed_window_days', 0)
        if window_days and int(window_days) > 0:
            first_m = Membership.objects.using(alias).filter(user_profile=profile).order_by('created_at').first()
            initial_date = None
            if first_m:
                initial_date = first_m.start_date or (first_m.created_at.date() if first_m.created_at else None)
            if not initial_date:
                initial_date = active_m.start_date or (active_m.created_at.date() if active_m.created_at else timezone.now().date())
            today = timezone.now().date()
            days_elapsed = max(0, (today - initial_date).days)
            if days_elapsed > int(window_days):
                return Response({
                    'detail': f"Upgrade window expired. Upgrades by paying the difference are only permitted within {window_days} days of package purchase ({days_elapsed} days elapsed).",
                    'code': 'UPGRADE_WINDOW_EXPIRED',
                    'window_days': int(window_days),
                    'days_elapsed': days_elapsed,
                }, status=status.HTTP_400_BAD_REQUEST)

        target_pkg_id = request.data.get('target_package_id')
        target_ver_id = request.data.get('target_package_version_id')
        target_branch_id = request.data.get('target_branch_id')
        reason = (request.data.get('reason') or 'Self-service tier upgrade').strip()

        if not target_pkg_id:
            return Response({'detail': 'Target package is required for upgrade.'}, status=status.HTTP_400_BAD_REQUEST)

        target_pkg = Package.objects.using(alias).filter(id=target_pkg_id, status='ACTIVE').first()
        if not target_pkg:
            return Response({'detail': 'Target upgrade package not found or inactive.'}, status=status.HTTP_404_NOT_FOUND)

        if target_ver_id:
            target_ver = PackageVersion.objects.using(alias).filter(id=target_ver_id, package=target_pkg, status='ACTIVE').first()
        else:
            target_ver = target_pkg.versions.using(alias).filter(status='ACTIVE').order_by('-version_number').first()

        if not target_ver:
            return Response({'detail': 'Target package version not found.'}, status=status.HTTP_400_BAD_REQUEST)
        if target_ver.is_trial or target_ver.is_trial_package or target_ver.only_for_trial:
            return Response({
                'detail': 'Trial packages cannot replace an existing membership. Book a trial separately.',
            }, status=status.HTTP_400_BAD_REQUEST)

        target_branch = None
        if target_branch_id:
            target_branch = Branch.objects.using(alias).filter(id=target_branch_id, status='ACTIVE').first()
        if not target_branch:
            target_branch = active_m.home_branch or Branch.objects.using(alias).filter(status='ACTIVE').first()

        target_price_obj = target_ver.prices.using(alias).filter(status='ACTIVE').first()
        if not target_price_obj:
            return Response({'detail': 'Target package price not configured.'}, status=status.HTTP_400_BAD_REQUEST)

        target_base, target_tax_pct, target_tax, target_total, target_inc_tax = _resolve_package_price_totals(target_price_obj)

        # Current package value calculation (matching source order or package price totals)
        cur_total = Decimal('0.00')
        cur_base = Decimal('0.00')
        cur_tax = Decimal('0.00')
        if active_m.package_version:
            cur_p = active_m.package_version.prices.using(alias).filter(status='ACTIVE').first()
            if cur_p:
                cur_base, _, cur_tax, cur_total, _ = _resolve_package_price_totals(cur_p)

        # Upgrade coupon (order-type gated to UPGRADE)
        upg_coupon_code = (request.data.get('coupon_code') or '').strip()
        points_to_redeem = request.data.get('points_to_redeem') or request.data.get('points')
        org = target_branch.organization if target_branch else (active_m.organization or Organization.objects.using(alias).filter(status='ACTIVE').first())
        upg_discount = Decimal('0.00')
        upg_original_target = target_total

        # Base difference subject to coupon discount evaluation
        raw_diff_total = max(Decimal('0.00'), (target_total - cur_total).quantize(Decimal('0.01')))
        raw_diff_base = max(Decimal('0.00'), (target_base - cur_base).quantize(Decimal('0.01')))

        if upg_coupon_code:
            from .services_discounts import DiscountCouponEngineService as _ENG
            _cv = _ENG.validate_coupon(
                code_str=upg_coupon_code,
                user_profile=profile,
                order_subtotal=raw_diff_total,
                package=target_pkg,
                branch=target_branch,
                db_alias=alias,
                order_type='UPGRADE',
            )
            if _cv.get('is_valid'):
                upg_discount = Decimal(str(_cv.get('discount_amount') or 0)).quantize(Decimal('0.01'))
            else:
                return Response({
                    'detail': _cv.get('reason') or 'Invalid promo code.',
                    'reason_code': _cv.get('reason_code'),
                }, status=status.HTTP_400_BAD_REQUEST)

        # Statutory tax split after pre-GST coupon deduction on difference
        net_diff_total = max(Decimal('0.00'), raw_diff_total - upg_discount)
        if target_inc_tax:
            if target_tax_pct > Decimal('0.00'):
                diff_tax = (net_diff_total * (target_tax_pct / (Decimal('100.00') + target_tax_pct))).quantize(Decimal('0.01'))
                diff_base = (net_diff_total - diff_tax).quantize(Decimal('0.01'))
            else:
                diff_tax = Decimal('0.00')
                diff_base = net_diff_total
            diff_total_before_points = net_diff_total
        else:
            net_diff_base = max(Decimal('0.00'), raw_diff_base - upg_discount)
            diff_base = net_diff_base
            diff_tax = (diff_base * (target_tax_pct / Decimal('100.00'))).quantize(Decimal('0.01'))
            diff_total_before_points = (diff_base + diff_tax).quantize(Decimal('0.01'))

        # Reward coin evaluation on upgrade difference
        points_redeemed = Decimal('0.00')
        reward_discount = Decimal('0.00')
        if points_to_redeem and diff_total_before_points > Decimal('0.00'):
            try:
                points_redeemed, reward_discount, _ = _evaluate_reward_points_redemption(
                    points_to_redeem=points_to_redeem,
                    net_before_points=diff_total_before_points,
                    profile=profile,
                    org=org,
                    db_alias=alias,
                )
            except ValidationError as ve:
                err_detail = ve.detail if isinstance(ve.detail, dict) else {'detail': str(ve)}
                return Response(err_detail, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                return Response({'detail': f"Coin redemption error: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)

        diff_total = max(Decimal('0.00'), diff_total_before_points - reward_discount)

        # Process PAR-Q decision via shared helper
        parq_submission_id, parq_decision = _resolve_or_create_checkout_parq(
            request_data=request.data,
            user=user,
            profile=profile,
            org=org,
            branch=target_branch,
            fallback_form=active_m.parq_form,
            db_alias=alias,
        )
        if not parq_decision:
            parq_decision = str(request.data.get('parq_decision', 'REUSE')).upper().strip()

        # If price difference is zero, execute lateral transition immediately without charging target full price
        if diff_total <= Decimal('0.00'):
            from .services_memberships import MembershipLifecycleService
            upgraded_m = MembershipLifecycleService.execute_upgrade(
                membership=active_m,
                target_package=target_pkg,
                target_package_version=target_ver,
                target_branch=target_branch,
                order=None,
                actor_user=user,
                db_alias=alias,
            )
            if parq_submission_id and upgraded_m:
                _attach_parq_submission_to_membership(
                    membership=upgraded_m,
                    profile=profile,
                    order=None,
                    parq_sub_id=parq_submission_id,
                    db_alias=alias,
                )
            return Response({
                'order_id': None,
                'order_number': None,
                'status': 'ACTIVE',
                'membership_id': str(upgraded_m.id),
                'amount': 0.0,
                'target_package_name': target_pkg.name,
                'price_difference': 0.0,
                'net_difference': 0.0,
                'total_payable': 0.0,
                'requires_payment': False,
                'breakdown': {
                    'current_package_price': float(cur_total),
                    'target_package_price': float(target_total),
                    'difference_base': 0.0,
                    'difference_tax': 0.0,
                    'total_payable': 0.0,
                },
                'detail': f"Upgraded immediately to {target_pkg.name} at no additional charge.",
            }, status=status.HTTP_200_OK)

        # Create pending order for upgrade
        metadata_dict = {
            'action_type': 'UPGRADE',
            'current_membership_id': str(active_m.id),
            'target_package_id': str(target_pkg.id),
            'target_package_version_id': str(target_ver.id),
            'target_branch_id': str(target_branch.id) if target_branch else '',
            'parq_decision': parq_decision,
            'parq_submission_id': parq_submission_id,
            'reason': reason,
            'coupon_code': upg_coupon_code if upg_coupon_code else None,
            'points_redeemed': str(points_redeemed) if points_redeemed > Decimal('0.00') else None,
            'reward_discount': str(reward_discount) if reward_discount > Decimal('0.00') else None,
        }

        with transaction.atomic(using=alias):
            order_num = f"UPG-{uuid.uuid4().hex[:8].upper()}"
            order = Order.objects.using(alias).create(
                branch=target_branch,
                user_profile=profile,
                order_number=order_num,
                order_type='UPGRADE',
                source='MOBILE_APP',
                status='PENDING_PAYMENT',
                subtotal=diff_base,
                discount_amount=upg_discount,
                reward_amount=reward_discount,
                tax_amount=diff_tax,
                total_amount=diff_total,
                currency=target_price_obj.currency or 'INR',
                notes=json.dumps(metadata_dict),
            )
            OrderItem.objects.using(alias).create(
                order=order,
                item_type='PACKAGE',
                package=target_pkg,
                package_version=target_ver,
                package_price=target_price_obj,
                item_name_snapshot=f"Tier Upgrade: {target_pkg.name}",
                quantity=Decimal('1.00'),
                unit_price_snapshot=diff_base,
                tax_percent_snapshot=target_tax_pct,
                tax_amount=diff_tax,
                total_amount=diff_total,
            )
            if points_redeemed > Decimal('0.00'):
                ReferralRewardService.redeem_rewards(
                    user_profile=profile,
                    reward_type='POINTS',
                    quantity=points_redeemed,
                    monetary_value=reward_discount,
                    order=order,
                    reason_code='ORDER_REDEMPTION',
                    reason=f"Redeemed {points_redeemed} coins on Upgrade Order #{order.order_number}",
                    db_alias=alias,
                )

        amount_paise = RazorpayService.convert_inr_to_paise(diff_total)
        key_id = 'rzp_test_placeholder'
        rzp_order_id = f"order_test_{order.order_number}"

        if RazorpayService.is_configured(db_alias=alias) and amount_paise > 0:
            key_id, _ = RazorpayService.get_credentials(db_alias=alias)
            try:
                rzp_order = RazorpayService.create_order(
                    amount_paise=amount_paise,
                    receipt=order.order_number,
                    currency=order.currency,
                    notes={
                        'internal_order_id': str(order.id),
                        'user_id': str(user.id),
                        'order_number': order.order_number,
                        'order_type': 'UPGRADE',
                    },
                    db_alias=alias,
                )
                rzp_order_id = rzp_order['id']
                # Persist the Razorpay order id so the reconciler can recover payments
                # even if the app never calls back to verify (prevents paid-but-stuck orders).
                order.gateway_order_id = rzp_order_id
                order.save(using=alias, update_fields=['gateway_order_id', 'updated_at'])
            except Exception as e:
                logger.error("Razorpay order creation failed for upgrade: %s", e)
                rzp_order_id = f"order_test_{order.order_number}"

        return Response({
            'order_id': str(order.id),
            'order_number': order.order_number,
            'razorpay_order_id': rzp_order_id,
            'status': order.status,
            'amount': float(diff_total),
            'internal_order_id': str(order.id),
            'coupon_applied': bool(upg_discount > 0),
            'coupon_code': upg_coupon_code if upg_discount > 0 else '',
            'original_amount': float(max(Decimal('0.00'), round(upg_original_target - cur_total, 2))),
            'discount_amount': float(max(Decimal('0.00'), round((upg_original_target - cur_total) - diff_total, 2))),
            'amount_paise': amount_paise,
            'currency': order.currency,
            'razorpay_key_id': key_id,
            'target_package_name': target_pkg.name,
            'price_difference': float(diff_total),
            'net_difference': float(diff_total),
            'total_payable': float(diff_total),
            'requires_payment': True,
            'breakdown': {
                'current_package_price': float(cur_total),
                'target_package_price': float(target_total),
                'difference_base': float(diff_base),
                'difference_tax': float(diff_tax),
                'total_payable': float(diff_total),
            },
            'detail': f"Upgrade order for {target_pkg.name} created. Complete payment to finalize tier change.",
            'requires_payment': True,
        }, status=status.HTTP_201_CREATED)


class MobileMembershipExtendView(APIView):
    """
    POST /api/v1/mobile/memberships/extend/
    Self-service validity extension with dynamic fee lookup and Razorpay checkout:
    - Days selected dynamically (7, 14, 30, 60 days).
    - Dynamic fee calculated from CRM OrganizationSettings.
    - Immediate extension applied if free; Razorpay checkout created if fee > 0.
    - Verified payment in MobileCheckoutVerifyView atomically shifts expiry date.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from decimal import Decimal
        from .models_memberships import Membership
        from .models_govern import OrganizationSettings
        from .models_commerce import Order, OrderItem
        from .services_razorpay import RazorpayService
        from .services_memberships import MembershipLifecycleService

        target_membership_id = request.data.get('membership_id')
        if target_membership_id:
            active_m = (
                Membership.objects.using(alias)
                .filter(id=target_membership_id, user_profile=profile)
                .select_related('home_branch')
                .first()
            )
        else:
            active_m = (
                Membership.objects.using(alias)
                .filter(user_profile=profile)
                .select_related('home_branch')
                .order_by('-created_at')
                .first()
            )

        if not active_m:
            return Response({'detail': 'No membership found to extend.'}, status=status.HTTP_400_BAD_REQUEST)

        # Over-allocated Bootcamp mega-pack (>144 base sessions): extension is not permitted.
        if _membership_is_megapack_restricted(active_m, alias):
            return Response({'detail': MEGAPACK_EXTENSION_BLOCK_MSG, 'code': 'EXTENSION_NOT_AVAILABLE'}, status=status.HTTP_400_BAD_REQUEST)

        # Resolve authoritative policy config
        pol_cfg = MembershipLifecycleService.get_policy_config(active_m.organization, db_alias=alias)
        max_allowed_days = int(pol_cfg.extension_max_days or 90)
        min_allowed_days = int(pol_cfg.extension_min_days or 1)

        # Support date picker (target_end_date) OR integer days count
        target_end_date_str = request.data.get('target_end_date') or request.data.get('new_end_date')
        base_date = max(active_m.end_date, timezone.now().date()) if active_m.end_date else timezone.now().date()

        if target_end_date_str:
            try:
                from datetime import datetime as dt_cls
                selected_target_date = dt_cls.strptime(str(target_end_date_str)[:10], '%Y-%m-%d').date()
                days = (selected_target_date - base_date).days
                if days <= 0:
                    return Response({'detail': 'Selected extension date must be after current expiry date.'}, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                return Response({'detail': f'Invalid target_end_date format: {str(e)}. Use YYYY-MM-DD.'}, status=status.HTTP_400_BAD_REQUEST)
        else:
            try:
                days = int(request.data.get('days', 14))
            except (ValueError, TypeError):
                return Response({'detail': 'Extension duration must be an integer number of days or a valid target_end_date.'}, status=status.HTTP_400_BAD_REQUEST)

        # Enforce mobile allowance from backend configuration (strictly up to max_allowed_days, e.g. 90)
        if days < min_allowed_days:
            return Response({'detail': f'Extension duration must be at least {min_allowed_days} day(s).'}, status=status.HTTP_400_BAD_REQUEST)

        if days > max_allowed_days:
            return Response({
                'detail': f'Self-service extension on the mobile app is permitted up to {max_allowed_days} days as per studio configuration. For longer durations, please contact studio administration.',
                'code': 'EXTENSION_MAX_DAYS_EXCEEDED',
                'max_allowed_days': max_allowed_days,
            }, status=status.HTTP_400_BAD_REQUEST)

        # Check remaining sessions eligibility
        has_remaining, rem_sessions = MembershipLifecycleService.check_remaining_sessions(active_m, db_alias=alias)
        if pol_cfg.extension_requires_remaining_sessions and not has_remaining:
            return Response({
                'detail': 'Cannot extend package: no remaining sessions left for consumption. Members can only extend if they have unused sessions.',
                'code': 'NO_REMAINING_SESSIONS'
            }, status=status.HTTP_400_BAD_REQUEST)

        reason = (request.data.get('reason') or '').strip()
        if not reason:
            return Response({'detail': 'Reason is required for validity extension.'}, status=status.HTTP_400_BAD_REQUEST)

        # Dynamic fee calculation using CRM settings available_options or fallback to MembershipPolicyConfig
        os_obj = None
        if active_m.organization:
            os_obj = OrganizationSettings.objects.using(alias).filter(organization=active_m.organization).first()
        if not os_obj:
            os_obj = OrganizationSettings.objects.using(alias).first()
        cfg = getattr(os_obj, 'membership_config', {}) or {}
        ext_cfg = cfg.get('extension_policy', {})
        configured_options = ext_cfg.get('available_options', [])

        if configured_options:
            allowed_days = [int(opt.get('days')) for opt in configured_options if 'days' in opt]
            if days not in allowed_days:
                return Response({'detail': f'Extension duration of {days} days is not permitted. Permitted options: {allowed_days}'}, status=status.HTTP_400_BAD_REQUEST)

        tax_pct = Decimal(str(getattr(os_obj, 'tax_rate_pct', 18.0) or '18.0'))

        matched_base_fee = None
        for opt in configured_options:
            if int(opt.get('days', 0)) == days:
                matched_base_fee = Decimal(str(opt.get('base_fee', opt.get('fee', 0.0))))
                if 'tax_pct' in opt:
                    tax_pct = Decimal(str(opt.get('tax_pct', 18.0)))
                break

        today_date = timezone.now().date()
        is_expired = (active_m.status == 'EXPIRED' or (active_m.end_date and active_m.end_date < today_date))
        activation_fee = pol_cfg.extension_activation_fee if is_expired else Decimal('0.00')

        # Under the Universal Package Expiry policy, the standard per-day extension fee is
        # TAX-INCLUSIVE: the amount the member pays already contains GST (recorded as a
        # component, not added on top). Studio-configured custom tiers keep their explicit
        # pre-tax base + tax-on-top (legacy) semantics.
        if matched_base_fee is None:
            inclusive = bool(getattr(pol_cfg, 'charges_tax_inclusive', True))
            fee_per_day = pol_cfg.extension_per_day_fee or Decimal('50.00')
            gross = activation_fee + (fee_per_day * Decimal(days))
            matched_base_fee, tax_amount, total_fee = MembershipLifecycleService.split_charge_tax(
                gross, tax_pct, inclusive
            )
        else:
            matched_base_fee, tax_amount, total_fee = MembershipLifecycleService.split_charge_tax(
                matched_base_fee, tax_pct, inclusive=False
            )

        # If zero fee, extend immediately
        if total_fee <= Decimal('0.00'):
            return Response({'detail': 'This extension is not available on the app. Please contact studio administration.', 'code': 'EXTENSION_NOT_PERMITTED'}, status=status.HTTP_403_FORBIDDEN)

        branch = active_m.home_branch

        # Reward coins (app wallet) on the payable total; deducted only once PAID.
        from rest_framework.exceptions import ValidationError as _DRFValErr
        points_to_redeem = request.data.get('points_to_redeem') or request.data.get('points')
        points_redeemed = Decimal('0.00')
        reward_discount = Decimal('0.00')
        if points_to_redeem:
            try:
                points_redeemed, reward_discount, _ = _evaluate_reward_points_redemption(
                    points_to_redeem=points_to_redeem,
                    net_before_points=total_fee,
                    profile=profile,
                    org=active_m.organization,
                    db_alias=alias,
                )
            except _DRFValErr as ve:
                err_detail = ve.detail if isinstance(ve.detail, dict) else {'detail': str(ve)}
                return Response(err_detail, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                return Response({'detail': f"Coin redemption error: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)
        ext_net_payable = max(Decimal('0.00'), total_fee - reward_discount)

        metadata_dict = {
            'action_type': 'VALIDITY_EXTENSION',
            'membership_id': str(active_m.id),
            'days': days,
            'reason': reason,
            'points_redeemed': str(points_redeemed) if points_redeemed > Decimal('0.00') else None,
            'reward_discount': str(reward_discount) if reward_discount > Decimal('0.00') else None,
        }

        with transaction.atomic(using=alias):
            order_num = f"EXT-{uuid.uuid4().hex[:8].upper()}"
            order = Order.objects.using(alias).create(
                branch=branch,
                user_profile=profile,
                order_number=order_num,
                order_type='EXTENSION',
                source='MOBILE_APP',
                status='PENDING_PAYMENT',
                subtotal=matched_base_fee,
                discount_amount=Decimal('0.00'),
                reward_amount=reward_discount,
                tax_amount=tax_amount,
                total_amount=ext_net_payable,
                currency='INR',
                notes=json.dumps(metadata_dict),
            )
            OrderItem.objects.using(alias).create(
                order=order,
                item_type='PACKAGE',
                item_name_snapshot=f"Validity Extension: {days} Days",
                quantity=Decimal('1.00'),
                unit_price_snapshot=matched_base_fee,
                tax_percent_snapshot=tax_pct,
                tax_amount=tax_amount,
                total_amount=total_fee,
            )

        amount_paise = RazorpayService.convert_inr_to_paise(ext_net_payable)
        key_id = 'rzp_test_placeholder'
        rzp_order_id = f"order_test_{order.order_number}"

        if RazorpayService.is_configured(db_alias=alias) and amount_paise > 0:
            key_id, _ = RazorpayService.get_credentials(db_alias=alias)
            try:
                rzp_order = RazorpayService.create_order(
                    amount_paise=amount_paise,
                    receipt=order.order_number,
                    currency=order.currency,
                    notes={
                        'internal_order_id': str(order.id),
                        'user_id': str(user.id),
                        'order_number': order.order_number,
                        'order_type': 'EXTENSION',
                    },
                    db_alias=alias,
                )
                rzp_order_id = rzp_order['id']
                # Persist the Razorpay order id so the reconciler can recover payments
                # even if the app never calls back to verify (prevents paid-but-stuck orders).
                order.gateway_order_id = rzp_order_id
                order.save(using=alias, update_fields=['gateway_order_id', 'updated_at'])
            except Exception as e:
                logger.error("Razorpay order creation failed for extension: %s", e)
                rzp_order_id = f"order_test_{order.order_number}"

        return Response({
            'order_id': str(order.id),
            'order_number': order.order_number,
            'razorpay_order_id': rzp_order_id,
            'status': order.status,
            'amount': float(ext_net_payable),
            'amount_paise': amount_paise,
            'currency': order.currency,
            'razorpay_key_id': key_id,
            'coins_redeemed': float(points_redeemed),
            'coins_discount': float(reward_discount),
            'days': days,
            'current_end_date': str(active_m.end_date) if active_m.end_date else None,
            'detail': f"Extension order for {days} days created. Complete payment to extend your validity.",
            'requires_payment': True,
        }, status=status.HTTP_201_CREATED)


class MobileMembershipStartDateChangeView(APIView):
    """
    One-time start-date change for an UPCOMING (fresh/next) package.

    GET  /api/v1/mobile/memberships/change-start-date/?membership_id=UUID
         -> eligibility + ₹fee quote for changing the start date.
    POST /api/v1/mobile/memberships/change-start-date/  { membership_id, new_start_date, reason? }
         -> creates a PENDING_PAYMENT order; on payment (MobileCheckoutVerifyView) the pack's
            start date moves to the chosen fresh date and the full validity window shifts with it.

    One-time per pack for member self-service (CRM staff can change dates separately, fee waivable).
    """
    permission_classes = [IsAuthenticated]

    def _ctx(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)
        return user, alias, profile

    def _fee(self, membership, alias):
        from .models_govern import OrganizationSettings
        os_obj = None
        if getattr(membership, 'organization', None):
            os_obj = OrganizationSettings.objects.using(alias).filter(organization=membership.organization).first()
        if not os_obj:
            os_obj = OrganizationSettings.objects.using(alias).first()
        cfg = (getattr(os_obj, 'membership_config', {}) or {}).get('start_date_change', {}) or {}
        gross = Decimal(str(cfg.get('fee', '199.00') or '199.00'))
        tax_pct = Decimal(str(cfg.get('tax_pct', getattr(os_obj, 'tax_rate_pct', 18.0) or 18.0)))
        base, tax, total = MembershipLifecycleService.split_charge_tax(gross, tax_pct, inclusive=True)
        return base, tax, total, tax_pct

    def _eligibility(self, membership, alias):
        today = timezone.now().date()
        reasons = []
        if membership.status != 'ACTIVE':
            reasons.append('This pack is not in a state where its start date can be changed.')
        is_upcoming = bool(membership.start_date and membership.start_date > today)
        if not is_upcoming:
            reasons.append('Start date can only be changed for a pack that has not started yet.')
        consumed = sum(float(e.consumed_units or 0.0) for e in membership.entitlements.all())
        if consumed > 0:
            reasons.append('Start date cannot be changed once sessions have been used.')
        already = Order.objects.using(alias).filter(
            user_profile=membership.user_profile,
            order_type='START_DATE_CHANGE',
            status='PAID',
            notes__contains=str(membership.id),
        ).exists()
        if already:
            reasons.append('The one-time start-date change has already been used for this pack.')
        return (len(reasons) == 0), reasons, is_upcoming

    def get(self, request):
        user, alias, profile = self._ctx(request)
        mid = request.query_params.get('membership_id')
        m = Membership.objects.using(alias).filter(id=mid, user_profile=profile).first() if mid else None
        if not m:
            return Response({'detail': 'Membership not found.'}, status=status.HTTP_404_NOT_FOUND)
        eligible, reasons, is_upcoming = self._eligibility(m, alias)
        base, tax, total, _tax_pct = self._fee(m, alias)
        window_days = (m.end_date - m.start_date).days if (m.start_date and m.end_date) else None
        return Response({
            'membership_id': str(m.id),
            'can_change_start_date': eligible,
            'reasons': reasons,
            'is_upcoming': is_upcoming,
            'current_start_date': m.start_date.isoformat() if m.start_date else None,
            'current_end_date': m.end_date.isoformat() if m.end_date else None,
            'validity_days': window_days,
            'fee': float(total),
            'fee_base': float(base),
            'fee_tax': float(tax),
            'currency': 'INR',
            'note': 'Pick any future date — your pack restarts fresh for its full validity from that date.',
        }, status=status.HTTP_200_OK)

    def post(self, request):
        user, alias, profile = self._ctx(request)
        mid = request.data.get('membership_id')
        new_start = (request.data.get('new_start_date') or '').strip()
        reason = (request.data.get('reason') or 'Member requested a fresh start date.').strip()
        m = Membership.objects.using(alias).filter(id=mid, user_profile=profile).first() if mid else None
        if not m:
            return Response({'detail': 'Membership not found.'}, status=status.HTTP_404_NOT_FOUND)
        try:
            nd = date.fromisoformat(new_start[:10])
        except Exception:
            return Response({'detail': 'new_start_date (YYYY-MM-DD) is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if nd < timezone.now().date():
            return Response({'detail': 'New start date cannot be in the past.'}, status=status.HTTP_400_BAD_REQUEST)
        eligible, reasons, _ = self._eligibility(m, alias)
        if not eligible:
            return Response(
                {'detail': ' '.join(reasons), 'code': 'START_DATE_CHANGE_NOT_ELIGIBLE'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        base, tax, total, tax_pct = self._fee(m, alias)
        metadata_dict = {
            'action_type': 'START_DATE_CHANGE',
            'membership_id': str(m.id),
            'new_start_date': nd.isoformat(),
            'reason': reason,
        }
        with transaction.atomic(using=alias):
            order_num = f"SDC-{uuid.uuid4().hex[:8].upper()}"
            order = Order.objects.using(alias).create(
                branch=m.home_branch,
                user_profile=profile,
                order_number=order_num,
                order_type='START_DATE_CHANGE',
                source='MOBILE_APP',
                status='PENDING_PAYMENT',
                subtotal=base,
                discount_amount=Decimal('0.00'),
                reward_amount=Decimal('0.00'),
                tax_amount=tax,
                total_amount=total,
                currency='INR',
                notes=json.dumps(metadata_dict),
            )
            OrderItem.objects.using(alias).create(
                order=order,
                item_type='PACKAGE',
                item_name_snapshot=f"Start-date change to {nd.isoformat()}",
                quantity=Decimal('1.00'),
                unit_price_snapshot=base,
                tax_percent_snapshot=tax_pct,
                tax_amount=tax,
                total_amount=total,
            )

        amount_paise = RazorpayService.convert_inr_to_paise(total)
        key_id = 'rzp_test_placeholder'
        rzp_order_id = f"order_test_{order.order_number}"
        if RazorpayService.is_configured(db_alias=alias) and amount_paise > 0:
            key_id, _ = RazorpayService.get_credentials(db_alias=alias)
            try:
                rzp_order = RazorpayService.create_order(
                    amount_paise=amount_paise,
                    receipt=order.order_number,
                    currency=order.currency,
                    notes={
                        'internal_order_id': str(order.id),
                        'user_id': str(user.id),
                        'order_number': order.order_number,
                        'order_type': 'START_DATE_CHANGE',
                    },
                    db_alias=alias,
                )
                rzp_order_id = rzp_order['id']
                order.gateway_order_id = rzp_order_id
                order.save(using=alias, update_fields=['gateway_order_id', 'updated_at'])
            except Exception as e:
                logger.error("Razorpay order creation failed for start-date change: %s", e)
                rzp_order_id = f"order_test_{order.order_number}"

        return Response({
            'order_id': str(order.id),
            'order_number': order.order_number,
            'razorpay_order_id': rzp_order_id,
            'status': order.status,
            'amount': float(total),
            'amount_paise': amount_paise,
            'currency': order.currency,
            'razorpay_key_id': key_id,
            'new_start_date': nd.isoformat(),
            'detail': 'Start-date change order created. Complete payment to apply your fresh start date.',
            'requires_payment': True,
        }, status=status.HTTP_201_CREATED)


class MobileMembershipReactivationView(APIView):
    """
    POST /api/v1/mobile/memberships/reactivate/

    Universal Package Expiry policy — post-expiry reactivation.
    A flat tax-inclusive fee (default ₹999) reactivates an EXPIRED package that still has
    remaining sessions/services for one reactivation period (default 90 days), repeatable
    per period, but only within the reactivation window (default 1 year from the ORIGINAL
    expiry). Creates a Razorpay order; the package is reactivated on verified payment via
    MobileCheckoutVerifyView (action_type MEMBERSHIP_REACTIVATION).
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        """GET ?membership_id=&days= -> price quote (reactivation_fee + fee_per_day * days)."""
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)
        from .models_memberships import Membership
        from .services_memberships import MembershipLifecycleService
        qs = Membership.objects.using(alias).filter(user_profile=profile)
        m_id = request.query_params.get('membership_id')
        membership = qs.filter(id=m_id).first() if m_id else qs.order_by('-created_at').first()
        if not membership:
            return Response({'detail': 'No membership found.'}, status=status.HTTP_404_NOT_FOUND)
        try:
            days = int(request.query_params.get('days')) if request.query_params.get('days') else None
        except (TypeError, ValueError):
            return Response({'detail': 'days must be a number.'}, status=status.HTTP_400_BAD_REQUEST)
        info = MembershipLifecycleService.reactivation_info_for_app(membership, days=days, db_alias=alias)
        return Response({'membership_id': str(membership.id), **info}, status=status.HTTP_200_OK)

    def post(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from decimal import Decimal
        from .models_memberships import Membership
        from .models_govern import OrganizationSettings
        from .models_commerce import Order, OrderItem
        from .services_razorpay import RazorpayService
        from .services_memberships import MembershipLifecycleService

        target_membership_id = request.data.get('membership_id')
        if target_membership_id:
            membership = (
                Membership.objects.using(alias)
                .filter(id=target_membership_id, user_profile=profile)
                .select_related('home_branch')
                .first()
            )
        else:
            membership = (
                Membership.objects.using(alias)
                .filter(user_profile=profile)
                .select_related('home_branch')
                .order_by('-created_at')
                .first()
            )
        if not membership:
            return Response({'detail': 'No membership found to reactivate.'}, status=status.HTTP_400_BAD_REQUEST)

        # Over-allocated Bootcamp mega-pack (>144 base sessions): reactivation is not permitted.
        if _membership_is_megapack_restricted(membership, alias):
            return Response({'detail': 'This package is not eligible for reactivation.'}, status=status.HTTP_400_BAD_REQUEST)

        req_days = request.data.get('days')
        if req_days not in (None, ''):
            try:
                req_days = int(req_days)
            except (TypeError, ValueError):
                return Response({'detail': 'days must be a number.'}, status=status.HTTP_400_BAD_REQUEST)
            _probe = MembershipLifecycleService.calculate_reactivation(membership, days=None, db_alias=alias)
            _min = int(_probe.get('min_days') or 1)
            _max = int(_probe.get('max_total_days') or 90)
            if req_days < _min or req_days > _max:
                return Response({'detail': (f'Please choose between {_min} and {_max} days, counted from the '
                                            f'previous expiry date {_probe.get("previous_end_date")}.'),
                                 'code': 'INVALID_DAYS', 'min_days': _min, 'max_days': _max},
                                status=status.HTTP_400_BAD_REQUEST)
        else:
            req_days = None  # legacy app build: flat fee for the fixed period
        calc = MembershipLifecycleService.calculate_reactivation(membership, days=req_days, db_alias=alias)
        if not calc.get('can_reactivate'):
            return Response({
                'detail': calc.get('error') or 'This package cannot be reactivated.',
                'code': 'REACTIVATION_NOT_PERMITTED',
                'reactivation': calc,
            }, status=status.HTTP_400_BAD_REQUEST)

        pol_cfg = MembershipLifecycleService.get_policy_config(membership.organization, db_alias=alias)
        os_obj = OrganizationSettings.objects.using(alias).first()
        tax_pct = Decimal(str(getattr(os_obj, 'tax_rate_pct', 18.0) or '18.0'))
        inclusive = bool(getattr(pol_cfg, 'charges_tax_inclusive', True))

        fee = Decimal(calc['fee'])
        period = int(calc['period_days'])
        base_fee, tax_amount, total_fee = MembershipLifecycleService.split_charge_tax(fee, tax_pct, inclusive)

        if total_fee <= Decimal('0.00'):
            return Response({'detail': 'Reactivation is not available on the app. Please contact studio administration.',
                             'code': 'REACTIVATION_NOT_PERMITTED'}, status=status.HTTP_403_FORBIDDEN)

        branch = membership.home_branch

        # Promo coupon (reactivation supports coupons) + reward coins, on the payable total.
        from rest_framework.exceptions import ValidationError as _DRFValErr
        from .services_discounts import DiscountCouponEngineService as _ENG
        react_coupon_code = (request.data.get('coupon_code') or '').strip()
        react_coupon_discount = Decimal('0.00')
        if react_coupon_code:
            _cv = _ENG.validate_coupon(
                code_str=react_coupon_code,
                user_profile=profile,
                order_subtotal=total_fee,
                branch=branch,
                package=getattr(membership, 'package', None),
                db_alias=alias,
                order_type='REACTIVATION',
            )
            if not _cv.get('is_valid'):
                return Response({
                    'detail': _cv.get('reason') or 'Invalid promo code.',
                    'reason_code': _cv.get('reason_code'),
                }, status=status.HTTP_400_BAD_REQUEST)
            try:
                react_coupon_discount = Decimal(str(_cv.get('discount_amount') or '0')).quantize(Decimal('0.01'))
            except Exception:
                react_coupon_discount = Decimal('0.00')
        after_coupon = max(Decimal('0.00'), total_fee - react_coupon_discount)

        points_to_redeem = request.data.get('points_to_redeem') or request.data.get('points')
        points_redeemed = Decimal('0.00')
        reward_discount = Decimal('0.00')
        if points_to_redeem:
            try:
                points_redeemed, reward_discount, _ = _evaluate_reward_points_redemption(
                    points_to_redeem=points_to_redeem,
                    net_before_points=after_coupon,
                    profile=profile,
                    org=membership.organization,
                    db_alias=alias,
                )
            except _DRFValErr as ve:
                err_detail = ve.detail if isinstance(ve.detail, dict) else {'detail': str(ve)}
                return Response(err_detail, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                return Response({'detail': f"Coin redemption error: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)
        react_net_payable = max(Decimal('0.00'), after_coupon - reward_discount)

        metadata_dict = {
            'action_type': 'MEMBERSHIP_REACTIVATION',
            'membership_id': str(membership.id),
            'period_days': period,
            'days': req_days,
            'reason': (request.data.get('reason') or 'Self-service post-expiry reactivation').strip(),
            'coupon_code': react_coupon_code if react_coupon_code else None,
            'points_redeemed': str(points_redeemed) if points_redeemed > Decimal('0.00') else None,
            'reward_discount': str(reward_discount) if reward_discount > Decimal('0.00') else None,
        }

        with transaction.atomic(using=alias):
            order_num = f"REACT-{uuid.uuid4().hex[:8].upper()}"
            order = Order.objects.using(alias).create(
                branch=branch,
                user_profile=profile,
                order_number=order_num,
                order_type='REACTIVATION',
                source='MOBILE_APP',
                status='PENDING_PAYMENT',
                subtotal=base_fee,
                discount_amount=react_coupon_discount,
                reward_amount=reward_discount,
                tax_amount=tax_amount,
                total_amount=react_net_payable,
                currency='INR',
                notes=json.dumps(metadata_dict),
            )
            OrderItem.objects.using(alias).create(
                order=order,
                item_type='PACKAGE',
                item_name_snapshot=f"Package Reactivation: {period} Days",
                quantity=Decimal('1.00'),
                unit_price_snapshot=base_fee,
                tax_percent_snapshot=tax_pct,
                tax_amount=tax_amount,
                total_amount=total_fee,
            )

        amount_paise = RazorpayService.convert_inr_to_paise(react_net_payable)
        key_id = 'rzp_test_placeholder'
        rzp_order_id = f"order_test_{order.order_number}"
        if RazorpayService.is_configured(db_alias=alias) and amount_paise > 0:
            key_id, _ = RazorpayService.get_credentials(db_alias=alias)
            try:
                rzp_order = RazorpayService.create_order(
                    amount_paise=amount_paise,
                    receipt=order.order_number,
                    currency=order.currency,
                    notes={
                        'internal_order_id': str(order.id),
                        'user_id': str(user.id),
                        'order_number': order.order_number,
                        'order_type': 'REACTIVATION',
                    },
                    db_alias=alias,
                )
                rzp_order_id = rzp_order['id']
                # Persist the Razorpay order id so the reconciler can recover payments
                # even if the app never calls back to verify (prevents paid-but-stuck orders).
                order.gateway_order_id = rzp_order_id
                order.save(using=alias, update_fields=['gateway_order_id', 'updated_at'])
            except Exception as e:
                logger.error("Razorpay order creation failed for reactivation: %s", e)
                rzp_order_id = f"order_test_{order.order_number}"

        return Response({
            'order_id': str(order.id),
            'order_number': order.order_number,
            'razorpay_order_id': rzp_order_id,
            'status': order.status,
            'amount': float(react_net_payable),
            'amount_paise': amount_paise,
            'currency': order.currency,
            'razorpay_key_id': key_id,
            'coupon_applied': bool(react_coupon_discount > 0),
            'coupon_code': react_coupon_code if react_coupon_discount > 0 else '',
            'coupon_discount': float(react_coupon_discount),
            'coins_redeemed': float(points_redeemed),
            'coins_discount': float(reward_discount),
            'original_amount': float(total_fee),
            'period_days': period,
            'days': period,
            'reactivation_fee': float(calc.get('base_fee') or 0),
            'fee_per_day': float(calc.get('fee_per_day') or 0),
            'new_end_date': calc.get('new_end_date'),
            'reactivation_count': calc.get('reactivation_count'),
            'window_end_date': calc.get('window_end_date'),
            'detail': f"Reactivation order for {period} days created. Complete payment to reactivate your package.",
            'requires_payment': True,
        }, status=status.HTTP_201_CREATED)


class MobileMembershipFreezeView(APIView):
    """
    POST /api/v1/mobile/memberships/freeze/
    Self-service membership freeze management:
    - Validates duration (7 to max allowed days).
    - Dynamic fee calculation from CRM OrganizationSettings.
    - Freezes immediately if no charge; initiates Razorpay checkout if fee applies.
    - Verified payment applies freeze and shifts validity atomically.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from decimal import Decimal
        from datetime import datetime
        from .models_memberships import Membership, MembershipFreeze
        from .models_govern import OrganizationSettings
        from .models_commerce import Order, OrderItem
        from .services_razorpay import RazorpayService
        from .services_memberships import MembershipLifecycleService

        target_membership_id = request.data.get('membership_id')
        if target_membership_id:
            active_m = (
                Membership.objects.using(alias)
                .filter(id=target_membership_id, user_profile=profile, status='ACTIVE')
                .select_related('home_branch', 'package')
                .first()
            )
        else:
            active_m = (
                Membership.objects.using(alias)
                .filter(user_profile=profile, status='ACTIVE')
                .select_related('home_branch', 'package')
                .order_by('-created_at')
                .first()
            )
        if not active_m:
            return Response({'detail': 'Only active memberships can be frozen.'}, status=status.HTTP_400_BAD_REQUEST)

        _org = getattr(active_m, 'organization', None) or (active_m.package.organization if active_m and active_m.package else None) or getattr(user, 'organization', None)
        _os_perm = None
        if _org:
            _os_perm = OrganizationSettings.objects.using(alias).filter(organization=_org).first()
        if not _os_perm:
            _os_perm = OrganizationSettings.objects.using(alias).filter(allow_member_freeze=True).first() or OrganizationSettings.objects.using(alias).first()

        _frz_perm = (getattr(_os_perm, 'membership_config', {}) or {}).get('freeze_policy', {}) if _os_perm else {}
        _freeze_enabled = _frz_perm.get('enabled', getattr(_os_perm, 'allow_member_freeze', True) if _os_perm else True)
        if not _freeze_enabled:
            return Response({'detail': 'Self-service freezing is not enabled for your active package as per studio configuration. For special accommodations, please contact studio administration.', 'code': 'FREEZE_NOT_PERMITTED'}, status=status.HTTP_403_FORBIDDEN)

        freeze_from_str = request.data.get('freeze_from')
        freeze_until_str = request.data.get('freeze_until')
        reason = (request.data.get('reason') or 'Self-service member freeze').strip()

        if not freeze_from_str or not freeze_until_str:
            return Response({'detail': 'Freeze start and end dates are required.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            from_d = datetime.strptime(freeze_from_str[:10], '%Y-%m-%d').date()
            until_d = datetime.strptime(freeze_until_str[:10], '%Y-%m-%d').date()
        except Exception:
            return Response({'detail': 'Invalid date format. Use YYYY-MM-DD.'}, status=status.HTTP_400_BAD_REQUEST)

        today = timezone.now().date()
        if from_d < today:
            return Response({'detail': 'Freeze start date cannot be in the past.'}, status=status.HTTP_400_BAD_REQUEST)
        if until_d <= from_d:
            return Response({'detail': 'Freeze end date must be after start date.'}, status=status.HTTP_400_BAD_REQUEST)

        os_obj = OrganizationSettings.objects.using(alias).first()
        pol_cfg = MembershipLifecycleService.get_policy_config(active_m.organization, db_alias=alias)
        cfg = getattr(os_obj, 'membership_config', {}) or {}
        frz_cfg = cfg.get('freeze_policy', {}) or {}

        min_allowed_freeze = int(
            frz_cfg.get('min_days')
            if frz_cfg.get('min_days') is not None
            else (getattr(pol_cfg, 'freeze_min_days', 3) or 3)
        )
        max_allowed = int(
            frz_cfg.get('max_days')
            if frz_cfg.get('max_days') is not None
            else (getattr(pol_cfg, 'freeze_max_days', None) or getattr(os_obj, 'max_freeze_days_per_year', 60) or 60)
        )
        max_cycles = int(
            frz_cfg.get('max_freezes_per_cycle')
            if frz_cfg.get('max_freezes_per_cycle') is not None
            else (getattr(pol_cfg, 'freeze_max_count_per_cycle', 3) or 3)
        )

        freeze_days = (until_d - from_d).days
        if freeze_days < min_allowed_freeze:
            return Response({'detail': f"Minimum freeze duration is {min_allowed_freeze} days."}, status=status.HTTP_400_BAD_REQUEST)

        if freeze_days > max_allowed:
            return Response({'detail': f"Maximum allowed freeze duration is {max_allowed} days."}, status=status.HTTP_400_BAD_REQUEST)

        past_freezes_count = MembershipFreeze.objects.using(alias).filter(
            membership=active_m,
            status__in=['ACTIVE', 'COMPLETED', 'SCHEDULED'],
        ).count()
        if past_freezes_count >= max_cycles:
            return Response({'detail': f"Maximum allowed freezes ({max_cycles}) reached for this membership cycle."}, status=status.HTTP_400_BAD_REQUEST)

        overlap = MembershipFreeze.objects.using(alias).filter(
            membership=active_m,
            status__in=['SCHEDULED', 'ACTIVE'],
            freeze_from__lte=until_d,
            freeze_until__gte=from_d,
        ).exists()
        if overlap:
            return Response({'detail': 'A freeze window already overlaps with these dates.'}, status=status.HTTP_400_BAD_REQUEST)

        # Dynamic fee from settings and MembershipPolicyConfig
        fixed_fee = Decimal(str(frz_cfg.get('fee_fixed', '0.00')))
        per_day_fee = Decimal(str(frz_cfg.get('fee_per_day', str(getattr(pol_cfg, 'freeze_per_day_fee', '25.00') or '25.00'))))
        tax_pct = Decimal(str(getattr(os_obj, 'tax_rate_pct', 18.0) or '18.0'))

        base_freeze_fee = fixed_fee + (per_day_fee * Decimal(str(freeze_days)))
        tax_amt = round(base_freeze_fee * (tax_pct / Decimal('100.0')), 2)
        total_freeze_fee = base_freeze_fee + tax_amt

        # If zero fee, apply freeze directly!
        if total_freeze_fee <= Decimal('0.00'):
            MembershipLifecycleService.apply_freeze(
                membership=active_m,
                freeze_from=from_d,
                freeze_until=until_d,
                reason_text=reason,
                approved_by_user=user,
                db_alias=alias,
            )
            return Response({
                'detail': f"Membership frozen successfully from {from_d} to {until_d} ({freeze_days} days). End date extended.",
                'status': 'FROZEN',
                'freeze_from': str(from_d),
                'freeze_until': str(until_d),
                'days': freeze_days,
                'new_end_date': str(active_m.end_date) if active_m.end_date else None,
                'requires_payment': False,
            }, status=status.HTTP_200_OK)

        branch = active_m.home_branch

        # Reward coins (app wallet) on the payable total; deducted only once PAID.
        from rest_framework.exceptions import ValidationError as _DRFValErr
        points_to_redeem = request.data.get('points_to_redeem') or request.data.get('points')
        points_redeemed = Decimal('0.00')
        reward_discount = Decimal('0.00')
        if points_to_redeem:
            try:
                points_redeemed, reward_discount, _ = _evaluate_reward_points_redemption(
                    points_to_redeem=points_to_redeem,
                    net_before_points=total_freeze_fee,
                    profile=profile,
                    org=active_m.organization,
                    db_alias=alias,
                )
            except _DRFValErr as ve:
                err_detail = ve.detail if isinstance(ve.detail, dict) else {'detail': str(ve)}
                return Response(err_detail, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                return Response({'detail': f"Coin redemption error: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)
        frz_net_payable = max(Decimal('0.00'), total_freeze_fee - reward_discount)

        metadata_dict = {
            'action_type': 'FREEZE',
            'membership_id': str(active_m.id),
            'freeze_from': str(from_d),
            'freeze_until': str(until_d),
            'days': freeze_days,
            'reason': reason,
            'points_redeemed': str(points_redeemed) if points_redeemed > Decimal('0.00') else None,
            'reward_discount': str(reward_discount) if reward_discount > Decimal('0.00') else None,
        }

        with transaction.atomic(using=alias):
            order_num = f"FRZ-{uuid.uuid4().hex[:8].upper()}"
            order = Order.objects.using(alias).create(
                branch=branch,
                user_profile=profile,
                order_number=order_num,
                order_type='OTHER',
                source='MOBILE_APP',
                status='PENDING_PAYMENT',
                subtotal=base_freeze_fee,
                discount_amount=Decimal('0.00'),
                reward_amount=reward_discount,
                tax_amount=tax_amt,
                total_amount=frz_net_payable,
                currency='INR',
                notes=json.dumps(metadata_dict),
            )
            OrderItem.objects.using(alias).create(
                order=order,
                item_type='PACKAGE',
                item_name_snapshot=f"Membership Freeze: {freeze_days} Days",
                quantity=Decimal('1.00'),
                unit_price_snapshot=base_freeze_fee,
                tax_percent_snapshot=tax_pct,
                tax_amount=tax_amt,
                total_amount=total_freeze_fee,
            )

        amount_paise = RazorpayService.convert_inr_to_paise(frz_net_payable)
        key_id = 'rzp_test_placeholder'
        rzp_order_id = f"order_test_{order.order_number}"

        if RazorpayService.is_configured(db_alias=alias) and amount_paise > 0:
            key_id, _ = RazorpayService.get_credentials(db_alias=alias)
            try:
                rzp_order = RazorpayService.create_order(
                    amount_paise=amount_paise,
                    receipt=order.order_number,
                    currency=order.currency,
                    notes={
                        'internal_order_id': str(order.id),
                        'user_id': str(user.id),
                        'order_number': order.order_number,
                        'order_type': 'FREEZE',
                    },
                    db_alias=alias,
                )
                rzp_order_id = rzp_order['id']
                # Persist the Razorpay order id so the reconciler can recover payments
                # even if the app never calls back to verify (prevents paid-but-stuck orders).
                order.gateway_order_id = rzp_order_id
                order.save(using=alias, update_fields=['gateway_order_id', 'updated_at'])
            except Exception as e:
                logger.error("Razorpay order creation failed for freeze: %s", e)
                rzp_order_id = f"order_test_{order.order_number}"

        return Response({
            'order_id': str(order.id),
            'order_number': order.order_number,
            'razorpay_order_id': rzp_order_id,
            'status': order.status,
            'amount': float(frz_net_payable),
            'coins_redeemed': float(points_redeemed),
            'coins_discount': float(reward_discount),
            'amount_paise': amount_paise,
            'currency': order.currency,
            'razorpay_key_id': key_id,
            'freeze_from': str(from_d),
            'freeze_until': str(until_d),
            'days': freeze_days,
            'detail': f"Freeze order for {freeze_days} days created. Complete payment to activate freeze.",
            'requires_payment': True,
        }, status=status.HTTP_201_CREATED)


class MobileMembershipUnfreezeView(APIView):
    """
    POST /api/v1/mobile/memberships/unfreeze/
    Unfreezes a member's active frozen membership and restores it to ACTIVE status immediately.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from .models_memberships import Membership
        from .services_memberships import MembershipLifecycleService

        frozen_m = (
            Membership.objects.using(alias)
            .filter(user_profile=profile, status='FROZEN')
            .order_by('-created_at')
            .first()
        )
        if not frozen_m:
            frozen_m = (
                Membership.objects.using(alias)
                .filter(user_profile=profile)
                .order_by('-created_at')
                .first()
            )

        if not frozen_m:
            return Response({'detail': 'No membership found to unfreeze.'}, status=status.HTTP_400_BAD_REQUEST)

        reason = (request.data.get('reason') or 'Unfreeze requested by member via mobile app').strip()
        MembershipLifecycleService.unfreeze_membership(
            membership=frozen_m,
            reason_text=reason,
            approved_by_user=user,
            db_alias=alias,
        )
        profile.member_status = 'ACTIVE'
        profile.save(using=alias, update_fields=['member_status'])

        return Response({
            'detail': 'Membership unfreezed successfully and restored to Active status.',
            'status': 'ACTIVE',
            'membership_id': str(frozen_m.id),
        }, status=status.HTTP_200_OK)


class MobileDirectTurnstileOpenView(APIView):
    """
    POST /api/v1/mobile/turnstile/open-direct/
    Staff-only remote gate unlock backed by DB TurnstileDevice & dahua_rpc.
    """
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'bookings'
    required_permission = 'ops.bookings.edit'

    def initial(self, request, *args, **kwargs):
        self.format_kwarg = self.get_format_suffix(**kwargs)
        neg = self.perform_content_negotiation(request)
        request.accepted_renderer, request.accepted_media_type = neg
        version, scheme = self.determine_version(request, *args, **kwargs)
        request.version, request.versioning_scheme = version, scheme
        self.perform_authentication(request)
        _resolve_mobile_tenant_and_db(request)
        self.check_permissions(request)
        self.check_throttles(request)

    def post(self, request):
        from .models_devices import TurnstileDevice
        from .dahua_rpc import open_door

        alias = getattr(request, '_tenant_alias', None) or get_tenant_db_alias() or 'default'
        device_id = request.data.get('device_id')
        branch_id = request.data.get('branch_id')

        qs = TurnstileDevice.objects.using(alias).filter(is_active=True)
        if device_id:
            qs = qs.filter(id=device_id)
        elif branch_id:
            qs = qs.filter(branch_id=branch_id, direction='ENTRY')
        device = qs.first()

        if not device:
            return Response(
                {'success': False, 'error': 'No active TurnstileDevice configured for request.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            ok = open_door(device.base_url, label=f'STAFF_DIRECT:{device.name}')
            if not ok:
                return Response(
                    {'success': False, 'error': f'Terminal {device.name} failed to acknowledge openDoor.'},
                    status=status.HTTP_502_BAD_GATEWAY,
                )
            try:
                from .audit_engine import UnifiedAuditEngine
                from .models_users import TenantUser
                actor_user = getattr(request, 'user', None)
                UnifiedAuditEngine.record_activity(
                    action_code='IOT.DIRECT_UNLOCK',
                    action_category='ACCESS_CONTROL',
                    action_verb='UNLOCKED',
                    module='ACCESS_CONTROL',
                    submodule='TURNSTILE',
                    entity_type='TurnstileDevice',
                    entity_id=str(device.id),
                    entity_name=device.name,
                    actor_user=actor_user if isinstance(actor_user, TenantUser) else None,
                    actor_type='STAFF' if actor_user else 'SYSTEM',
                    request=request,
                    result='SUCCESS',
                    reason='Staff direct turnstile unlock command',
                    event_description=f'Direct unlock command triggered for {device.name}.',
                    source_channel='ADMIN_API',
                    metadata={'device_id': str(device.id), 'branch_id': str(device.branch_id)},
                    db_alias=alias,
                )
            except Exception as audit_err:
                logger.warning('Direct turnstile unlock audit log error: %s', audit_err)
            return Response({'success': True, 'detail': f'Turnstile {device.name} unlocked.'}, status=status.HTTP_200_OK)
        except EnvironmentError as env_err:
            logger.error('Direct turnstile unlock credential error: %s', env_err)
            return Response({'success': False, 'error': str(env_err)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)



class MobilePassportTopupView(APIView):
    """
    POST /api/v1/mobile/memberships/passport-topup/
    Allows an active member whose passport sessions are exhausted to purchase additional passport sessions,
    provided they have active home sessions remaining.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        try:
            quantity = int(request.data.get('quantity', 1) or 1)
        except (ValueError, TypeError):
            quantity = 1

        if quantity <= 0:
            return Response({'error': 'Quantity must be at least 1.', 'code': 'INVALID_QUANTITY'}, status=status.HTTP_400_BAD_REQUEST)

        # 1. Resolve the active membership that carries the passport flow.
        # Passport (cross-branch) lives per-pack and may NOT be on the newest membership, so
        # prefer an active pack that already has a cross-branch entitlement, else one with
        # remaining home sessions, else the newest active pack.
        _today = timezone.now().date()
        _active_mems = list(
            Membership.objects.using(alias)
            .filter(user_profile=profile, status='ACTIVE', end_date__gte=_today)
            .select_related('package', 'package_version')
            .order_by('-created_at')
        )
        active_mem = None
        for _m in _active_mems:
            if _m.entitlements.using(alias).filter(
                status='ACTIVE', entitlement_type__in=['CROSS_BRANCH', 'CROSS_BRANCH_SESSION']
            ).exists():
                active_mem = _m
                break
        if not active_mem:
            for _m in _active_mems:
                _ent_active = _m.entitlements.using(alias).filter(status='ACTIVE')
                _he = _ent_active.filter(entitlement_type='HOME_BRANCH_SESSION').first() or _ent_active.exclude(
                    entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH', 'CREDIT_WALLET']
                ).first()
                if _he and (_he.is_unlimited or (_he.remaining_units or 0) > 0):
                    active_mem = _m
                    break
        if not active_mem:
            active_mem = _active_mems[0] if _active_mems else None
        if not active_mem:
            return Response({
                'error': 'An active membership is required to purchase passport sessions.',
                'code': 'NO_ACTIVE_MEMBERSHIP'
            }, status=status.HTTP_400_BAD_REQUEST)

        # 2. Verify home sessions remain
        ent_qs = active_mem.entitlements.using(alias).filter(status='ACTIVE')
        home_ent = ent_qs.filter(entitlement_type='HOME_BRANCH_SESSION').first() or ent_qs.exclude(
            entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH', 'CREDIT_WALLET']
        ).first()

        if not home_ent or (not home_ent.is_unlimited and (home_ent.remaining_units or 0) <= 0):
            return Response({
                'error': 'No remaining home sessions in your active membership. Please renew or purchase a new pack.',
                'code': 'NO_HOME_SESSIONS_REMAINING'
            }, status=status.HTTP_400_BAD_REQUEST)

        # 2b. Passport top-up is ONLY available once the member's passport (cross-branch)
        # sessions are fully EXHAUSTED, and only within an active membership (the active +
        # non-expired filter above already enforces "within membership"). Passport lives WITHIN
        # the membership -- it cannot be bought after expiry, and not while sessions remain.
        # Aggregate passport balance across ALL active packs (mirrors MobileScheduleView's
        # member_has_passport gate) so a member with passport left on any pack can't top up yet.
        passport_ents_all = []
        for _m in _active_mems:
            passport_ents_all.extend(list(
                _m.entitlements.using(alias).filter(
                    status='ACTIVE', entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH']
                )
            ))
        if not passport_ents_all:
            return Response({
                'error': 'Your membership does not include cross-branch (passport) access. Please contact the studio to add it.',
                'code': 'NO_PASSPORT_ENTITLEMENT'
            }, status=status.HTTP_400_BAD_REQUEST)
        _passport_remaining = 0.0
        for _pe in passport_ents_all:
            if _pe.is_unlimited:
                _passport_remaining = float('inf')
                break
            _passport_remaining += float(_pe.remaining_units or 0)
        if _passport_remaining > 0:
            return Response({
                'error': 'You still have passport (cross-branch) sessions available. You can buy more only once they are fully used.',
                'code': 'PASSPORT_NOT_EXHAUSTED'
            }, status=status.HTTP_400_BAD_REQUEST)

        # 3. Determine price per passport session. Fee precedence mirrors the actions endpoint
        # and the CRM so the member app, the CRM "Buy Passport" modal and the Configuration
        # screen all charge the same amount:
        #   package cross-branch extra_unit_price  (most specific)
        #   > membership_config.passport_config.cost_per_session  (CRM admin knob)
        #   > MembershipPolicyConfig.passport_per_session_fee     (policy default)
        #   > 99.
        from decimal import Decimal
        from .services_memberships import MembershipLifecycleService
        from .models_govern import OrganizationSettings
        _org = getattr(active_mem, 'organization', None)
        _pol_cfg = MembershipLifecycleService.get_policy_config(_org, db_alias=alias)
        _os_obj = None
        if _org:
            _os_obj = OrganizationSettings.objects.using(alias).filter(organization=_org).first()
        _psp_cfg = (getattr(_os_obj, 'membership_config', {}) or {}).get('passport_config', {}) or {}
        _psp_enabled = bool(_psp_cfg.get('is_enabled', getattr(_pol_cfg, 'passport_enabled', True)))
        if not _psp_enabled:
            return Response({
                'error': 'Passport top-up is not available for your membership.',
                'code': 'PASSPORT_DISABLED'
            }, status=status.HTTP_400_BAD_REQUEST)
        _psp_cost = _psp_cfg.get('cost_per_session')
        if _psp_cost not in (None, ''):
            unit_price = Decimal(str(_psp_cost))
        else:
            unit_price = Decimal(str(getattr(_pol_cfg, 'passport_per_session_fee', None) or '99.00'))
        if active_mem.package_version:
            pdef = active_mem.package_version.entitlement_definitions.using(alias).filter(
                entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH']
            ).first()
            if pdef and pdef.extra_unit_price and pdef.extra_unit_price > 0:
                unit_price = pdef.extra_unit_price

        total_price = unit_price * Decimal(str(quantity))

        from django.db import transaction
        from .models_commerce import Order, OrderItem
        from .services_razorpay import RazorpayService

        # Reward coins (app wallet) on the payable total; deducted only once PAID.
        from rest_framework.exceptions import ValidationError as _DRFValErr
        points_to_redeem = request.data.get('points_to_redeem') or request.data.get('points')
        points_redeemed = Decimal('0.00')
        reward_discount = Decimal('0.00')
        if points_to_redeem:
            try:
                points_redeemed, reward_discount, _ = _evaluate_reward_points_redemption(
                    points_to_redeem=points_to_redeem,
                    net_before_points=total_price,
                    profile=profile,
                    org=getattr(active_mem, 'organization', None),
                    db_alias=alias,
                )
            except _DRFValErr as ve:
                err_detail = ve.detail if isinstance(ve.detail, dict) else {'detail': str(ve)}
                return Response(err_detail, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                return Response({'detail': f"Coin redemption error: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)
        psp_net_payable = max(Decimal('0.00'), total_price - reward_discount)

        metadata_dict = {
            'action_type': 'PASSPORT',
            'membership_id': str(active_mem.id),
            'quantity': quantity,
            'unit_price': str(unit_price),
            'points_redeemed': str(points_redeemed) if points_redeemed > Decimal('0.00') else None,
            'reward_discount': str(reward_discount) if reward_discount > Decimal('0.00') else None,
        }
        with transaction.atomic(using=alias):
            order_num = f"PSP-{uuid.uuid4().hex[:8].upper()}"
            order = Order.objects.using(alias).create(
                branch=active_mem.home_branch,
                user_profile=profile,
                order_number=order_num,
                order_type='OTHER',
                source='MOBILE_APP',
                status='PENDING_PAYMENT',
                subtotal=total_price,
                discount_amount=Decimal('0.00'),
                reward_amount=reward_discount,
                tax_amount=Decimal('0.00'),
                total_amount=psp_net_payable,
                currency='INR',
                notes=json.dumps(metadata_dict),
            )
            OrderItem.objects.using(alias).create(
                order=order,
                item_type='PACKAGE',
                item_name_snapshot=f"Passport Sessions x{quantity}",
                quantity=Decimal(str(quantity)),
                unit_price_snapshot=unit_price,
                tax_amount=Decimal('0.00'),
                total_amount=total_price,
            )

        amount_paise = RazorpayService.convert_inr_to_paise(psp_net_payable)
        key_id = 'rzp_test_placeholder'
        rzp_order_id = f"order_test_{order.order_number}"
        if RazorpayService.is_configured(db_alias=alias) and amount_paise > 0:
            key_id, _ = RazorpayService.get_credentials(db_alias=alias)
            try:
                rzp_order = RazorpayService.create_order(
                    amount_paise=amount_paise,
                    receipt=order.order_number,
                    currency=order.currency,
                    notes={'internal_order_id': str(order.id), 'order_type': 'PASSPORT'},
                    db_alias=alias,
                )
                rzp_order_id = rzp_order['id']
                # Persist the Razorpay order id so the reconciler can recover payments
                # even if the app never calls back to verify (prevents paid-but-stuck orders).
                order.gateway_order_id = rzp_order_id
                order.save(using=alias, update_fields=['gateway_order_id', 'updated_at'])
            except Exception as e:
                logger.error("Razorpay passport order creation failed: %s", e)

        return Response({
            'order_id': str(order.id),
            'order_number': order.order_number,
            'razorpay_order_id': rzp_order_id,
            'razorpay_key_id': key_id,
            'amount': float(psp_net_payable),
            'amount_paise': amount_paise,
            'currency': order.currency,
            'coins_redeemed': float(points_redeemed),
            'coins_discount': float(reward_discount),
            'quantity': quantity,
            'unit_price': float(unit_price),
            'requires_payment': True,
            'detail': f"Passport order for {quantity} session(s) created. Complete payment to activate.",
        }, status=status.HTTP_201_CREATED)


class MobileTicketsView(APIView):
    """
    GET, POST /api/v1/mobile/tickets/
    Allows authenticated members to view their tickets and raise new support or passport purchase tickets.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)

        from .models_tickets import SupportTicket
        tickets = (
            SupportTicket.objects.using(alias)
            .filter(user_profile=profile)
            .select_related('branch')
            .order_by('-created_at')
        )
        data = []
        for t in tickets:
            data.append({
                'id': str(t.id),
                'ticket_number': t.ticket_number,
                'category': t.category,
                'category_display': t.get_category_display(),
                'priority': t.priority,
                'status': t.status,
                'subject': t.subject,
                'description': t.description,
                'resolution_notes': t.resolution_notes,
                'branch_name': t.branch.name if t.branch else None,
                'created_at': t.created_at.isoformat(),
                'resolved_at': t.resolved_at.isoformat() if t.resolved_at else None,
            })
        return Response(data, status=status.HTTP_200_OK)

    def post(self, request):
        user = request.user
        alias, tenant = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(user._state, 'db', None) or get_tenant_db_alias() or 'default'
        profile = _get_or_create_user_profile(user, alias)
        org = getattr(user, 'organization', None)
        if not org and tenant:
            from .models_org import Organization
            org = Organization.objects.using(alias).filter(tenant_id=tenant.id).first() or Organization.objects.using(alias).first()

        category = request.data.get('category', 'GENERAL_INQUIRY')
        subject = (request.data.get('subject') or 'Member Support Request').strip()
        description = (request.data.get('description') or '').strip()
        branch_id = request.data.get('branch_id')

        from .models_org import Branch
        branch = None
        if branch_id:
            branch = Branch.objects.using(alias).filter(id=branch_id).first()
        if not branch:
            branch = getattr(profile, 'preferred_branch', None) or getattr(user, 'home_branch', None)

        from .models_tickets import SupportTicket
        import uuid
        date_str = timezone.now().strftime('%Y%m%d')
        unique_tkt_num = f"TKT-{date_str}-{uuid.uuid4().hex[:6].upper()}"

        ticket = SupportTicket.objects.using(alias).create(
            organization=org,
            branch=branch,
            user_profile=profile,
            ticket_number=unique_tkt_num,
            category=category,
            priority=request.data.get('priority', 'MEDIUM'),
            status='OPEN',
            subject=subject,
            description=description,
            metadata=request.data.get('metadata', {}),
        )

        return Response({
            'success': True,
            'message': 'Support ticket submitted successfully.',
            'ticket_id': str(ticket.id),
            'ticket_number': ticket.ticket_number,
            'status': ticket.status,
            'created_at': ticket.created_at.isoformat(),
        }, status=status.HTTP_201_CREATED)


class MobilePricingQuoteView(APIView):
    """
    GET / POST /api/v1/mobile/pricing/quote/ and /api/v1/tenant/pricing/quote/
    Unified Canonical Quotation Brain powered by UnifiedPricingService.
    Pure read-only calculation of catalog price, coupon discount, statutory GST, and final payable.
    """
    permission_classes = [AllowAny]

    def _execute_quote(self, request, params):
        alias, _ = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = getattr(getattr(request, 'user', None), '_state', None)
            alias = getattr(alias, 'db', None) or get_tenant_db_alias() or 'default'

        profile_id = params.get('user_profile_id')
        if not profile_id and request.user and getattr(request.user, 'is_authenticated', False):
            p = UserProfile.objects.using(alias).filter(user=request.user).values_list('id', flat=True).first()
            if p:
                profile_id = str(p)

        from .services_pricing import UnifiedPricingService

        try:
            quote = UnifiedPricingService.calculate_quote(
                order_type=params.get('order_type', 'NEW_MEMBERSHIP'),
                package_id=params.get('package_id'),
                package_version_id=params.get('package_version_id'),
                branch_id=params.get('branch_id'),
                user_profile_id=profile_id,
                lead_id=params.get('lead_id'),
                current_membership_id=params.get('current_membership_id'),
                coupon_code=params.get('coupon_code'),
                db_alias=alias,
            )
            return Response(quote, status=status.HTTP_200_OK)
        except ValidationError as e:
            detail_msg = e.detail if hasattr(e, 'detail') else str(e)
            if isinstance(detail_msg, list):
                detail_msg = str(detail_msg[0])
            return Response({'error': str(detail_msg)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.exception("Quotation error in MobilePricingQuoteView")
            return Response({'error': str(e) or 'Failed to calculate quotation.'}, status=status.HTTP_400_BAD_REQUEST)

    def get(self, request):
        return self._execute_quote(request, request.query_params)

    def post(self, request):
        return self._execute_quote(request, request.data)

