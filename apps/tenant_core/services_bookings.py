import uuid
import re
from typing import Optional, List, Dict, Any, Tuple
from datetime import timedelta
from decimal import Decimal
from django.db import models, transaction
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.db.models import F, Max

from .models_bookings import (
    BookingPolicySet,
    BookingCancellationRule,
    AttendancePolicySet,
    AttendancePenaltyRule,
    MemberAttendanceState,
    AttendancePolicyEvent,
    Booking,
    BookingStatusHistory,
    BookingReschedule,
    BookingCancellation,
    BookingWaitlistEvent,
)
from .models_attendance import AttendanceRecord, AccessEvent, AccessPass
from .models_classes import ClassOccurrence
from .models_crm import UserProfile
from .models_memberships import Membership, MembershipEntitlement
from .services_reliability import record_business_audit, enqueue_outbox_event
from .services_memberships import MembershipLifecycleService
from .context import get_current_tenant_db_alias


# ---------------------------------------------------------------------------
# Trial-per-program helpers
#
# Policy: a person may redeem one free trial PER PROGRAM (e.g. one Pilates trial
# AND one Bootcamp trial), not one trial globally. "Program" is ClassTemplate.program.
# These helpers resolve the program of a class and the set of programs a person has
# already trialed, so every per-person trial gate can be scoped to a single program.
# ---------------------------------------------------------------------------
_TRIAL_DEAD_STATUSES = ['CANCELLED', 'RESCHEDULED', 'DECLINED', 'NO_SHOW']

# Booking stays open until this many minutes AFTER class start (access-control spec §4:
# "Booking remains open until approximately +4 minutes"). Beyond this it is a no-show / late entry.
BOOKING_GRACE_AFTER_START_MIN = 4


def program_id_for_occurrence(occurrence) -> Optional[Any]:
    """Program id for a class occurrence, via its template (None if unavailable)."""
    if occurrence is None:
        return None
    ct = getattr(occurrence, 'class_template', None)
    return getattr(ct, 'program_id', None) if ct is not None else None


def trialed_program_ids(alias, *, user_profile=None, lead=None, email=None, phone=None) -> set:
    """Set of program ids for which this person has already booked/used a trial.

    Looks at member TRIAL Bookings (occurrence -> template -> program) and lead
    TrialBookings (resolved via the booked occurrence's program, falling back to the
    lead's interested_program). Cancelled / rescheduled / declined trials do not count.
    """
    from .models_crm import TrialBooking
    progs = set()
    if user_profile is not None:
        for pid in (
            Booking.objects.using(alias)
            .filter(user_profile=user_profile, booking_type='TRIAL')
            .exclude(status__in=_TRIAL_DEAD_STATUSES)
            .values_list('occurrence__class_template__program_id', flat=True)
        ):
            if pid:
                progs.add(pid)
    tq = None
    if lead is not None:
        tq = TrialBooking.objects.using(alias).filter(lead=lead)
    elif email or phone:
        cond = models.Q(pk__in=[])
        if email:
            cond |= models.Q(lead__email_normalized__iexact=email)
        if phone:
            cond |= models.Q(lead__phone_normalized=phone)
        tq = TrialBooking.objects.using(alias).filter(cond)
    if tq is not None:
        from .models_crm import Lead
        tbs = list(tq.exclude(status__in=_TRIAL_DEAD_STATUSES))
        occ_ids = [t.class_occurrence_id for t in tbs if getattr(t, 'class_occurrence_id', None)]
        occ_prog = dict(
            ClassOccurrence.objects.using(alias)
            .filter(id__in=occ_ids)
            .values_list('id', 'class_template__program_id')
        ) if occ_ids else {}
        lead_ids = [t.lead_id for t in tbs if getattr(t, 'lead_id', None)]
        lead_prog = dict(
            Lead.objects.using(alias).filter(id__in=lead_ids).values_list('id', 'interested_program_id')
        ) if lead_ids else {}
        for t in tbs:
            # Program of a trial = the booked occurrence's program, else the lead's interested program.
            pid = occ_prog.get(getattr(t, 'class_occurrence_id', None)) or lead_prog.get(getattr(t, 'lead_id', None))
            if pid:
                progs.add(pid)
    return progs


def member_program_ids(alias, user_profile) -> set:
    """Programs where this person has ever held a package, regardless of membership status."""
    if user_profile is None:
        return set()
    from django.utils import timezone as _tz
    from .models_memberships import Membership, MembershipPackageHistory

    today = _tz.localdate()
    mems = list(
        Membership.objects.using(alias)
        .filter(user_profile=user_profile)
        .values_list('id', 'program_id', 'package__program_id', 'program__organization_id', 'status', 'end_date')
    )
    pids = {
        pid
        for _, membership_program_id, package_program_id, _, _, _ in mems
        for pid in (membership_program_id, package_program_id)
        if pid
    }
    pids.update(
        pid
        for previous_program_id, next_program_id in (
            MembershipPackageHistory.objects.using(alias)
            .filter(membership__user_profile=user_profile)
            .values_list('from_package__program_id', 'to_package__program_id')
        )
        for pid in (previous_program_id, next_program_id)
        if pid
    )

    # Elite / universal credit packs (CREDIT_WALLET) cover every program, so no free trial anywhere.
    current_mems = [
        membership_id
        for membership_id, _, _, _, status, end_date in mems
        if status in ['ACTIVE', 'PENDING', 'FROZEN'] and end_date >= today
    ]
    if current_mems:
        from .models_memberships import MembershipEntitlement
        elite_orgs = set(
            MembershipEntitlement.objects.using(alias)
            .filter(membership_id__in=current_mems, status='ACTIVE', entitlement_type='CREDIT_WALLET')
            .values_list('membership__program__organization_id', flat=True)
        )
        for org_id in elite_orgs:
            if org_id:
                pids |= trial_enabled_program_ids(alias, org_id)
    return pids


def member_profile_for_lead(alias, lead):
    """The member profile a converted lead became, if any."""
    if lead is None:
        return None
    prof = getattr(lead, 'converted_user_profile', None)
    if prof is not None:
        return prof
    from .models_crm import LeadConversion
    conv = LeadConversion.objects.using(alias).filter(lead=lead, user_profile__isnull=False).select_related('user_profile').first()
    return conv.user_profile if conv else None


def trial_block_reasons(alias, *, user_profile=None, email=None, phone=None) -> dict:
    """{program_id: reason} for programs this person cannot take a free trial in - the same
    rules the trial booking endpoint enforces: TRIAL_ALREADY_USED (a trial in that program,
    any branch) or ALREADY_MEMBER_OF_PROGRAM (holds a membership for it)."""
    out = {}
    for pid in member_program_ids(alias, user_profile):
        out[pid] = 'ALREADY_MEMBER_OF_PROGRAM'
    for pid in trialed_program_ids(alias, user_profile=user_profile, email=email, phone=phone):
        out[pid] = 'TRIAL_ALREADY_USED'
    return out


_TRIAL_PROGRAMS_CACHE = {}
_TRIAL_PROGRAMS_TTL = 60  # seconds - the answer is the same for every lead/member of the org


def trial_enabled_program_ids(alias, organization) -> set:
    """Program ids that currently offer trials (template default cap > 0, or an
    occurrence trial_capacity override > 0 on a class today or later). Used so account-level
    'can book a trial' flags stay true while the person still has an un-trialed program to try.

    Cached per (db, org) for 60s: the CRM lead list called this once PER LEAD and the
    occurrence scan covered every class ever scheduled (~1s each) -> 20 leads took ~20s."""
    import time as _time
    from .models_classes import ClassTemplate
    org_id = getattr(organization, 'id', organization)
    key = (alias, str(org_id))
    hit = _TRIAL_PROGRAMS_CACHE.get(key)
    if hit and _time.monotonic() - hit[0] < _TRIAL_PROGRAMS_TTL:
        return set(hit[1])
    pids = set(
        ClassTemplate.objects.using(alias)
        .filter(organization=organization, default_trial_capacity__gt=0, program__isnull=False)
        .values_list('program_id', flat=True).distinct()
    )
    pids |= set(
        ClassOccurrence.objects.using(alias)
        .filter(class_template__organization=organization, trial_capacity__gt=0,
                class_template__program__isnull=False, occurrence_date__gte=timezone.localdate())
        .values_list('class_template__program_id', flat=True).distinct()
    )
    _TRIAL_PROGRAMS_CACHE[key] = (_time.monotonic(), frozenset(pids))
    return pids


# Maps Booking.booking_source values to the canonical source_channel used in
# the BusinessAuditEvent log.  Any source not listed falls back to 'WEB_ADMIN'.
_BOOKING_SOURCE_TO_AUDIT_CHANNEL = {
    'MOBILE_APP': 'MOBILE_APP',
    'MEMBER_PORTAL': 'MEMBER_PORTAL',
    'FRONT_DESK': 'WEB_ADMIN',
    'WEB': 'WEB_ADMIN',
    'ADMIN_PANEL': 'WEB_ADMIN',
    'ADMIN': 'WEB_ADMIN',
    'STAFF': 'WEB_ADMIN',
    'TURNSTILE_IOT': 'TURNSTILE_IOT',
    'AI_VOICE_AGENT': 'AI_VOICE_AGENT',
    'SYSTEM': 'BACKGROUND_WORKER',
}


class ParqRequiredValidationError(ValidationError):
    """
    Raised when class booking, waitlist entry, or rescheduling is blocked
    because the membership's PAR-Q is pending completion and digital signature.
    """
    def __init__(self, message, code='PARQ_REQUIRED', membership=None, form=None):
        super().__init__(message, code=code)
        self.code = code
        self.membership = membership
        self.form = form


def is_matching_program_category(cat1, cat2, prog1=None, prog2=None) -> bool:
    """
    Robust comparison across ProgramCategory and ClassCategory.
    Matches identical IDs, identical normalized names, and common naming variations
    (e.g., 'Sweat Pilates - Group Classes' vs 'Sweat Pilates').
    """
    if not cat1 or not cat2:
        return True
    if str(getattr(cat1, 'id', '')) == str(getattr(cat2, 'id', '')):
        return True
    n1 = re.sub(r'[^a-z0-9]', '', str(getattr(cat1, 'name', '')).lower())
    n2 = re.sub(r'[^a-z0-9]', '', str(getattr(cat2, 'name', '')).lower())
    if n1 and n2 and (n1 in n2 or n2 in n1):
        return True
    strip_regex = r'(groupclasses|classes|class|group|reformer|sessions|session|sweat)'
    c1 = re.sub(strip_regex, '', n1)
    c2 = re.sub(strip_regex, '', n2)
    if c1 and c2 and (c1 in c2 or c2 in c1):
        return True
    if prog1 and prog2:
        pn1 = re.sub(r'[^a-z0-9]', '', str(getattr(prog1, 'name', '')).lower())
        pn2 = re.sub(r'[^a-z0-9]', '', str(getattr(prog2, 'name', '')).lower())
        if pn1 and pn2 and (pn1 in pn2 or pn2 in pn1):
            return True
        p_c1 = re.sub(strip_regex, '', pn1)
        p_c2 = re.sub(strip_regex, '', pn2)
        if p_c1 and p_c2 and (p_c1 in p_c2 or p_c2 in p_c1):
            return True
    return False


class BookingWaitlistAttendanceService:

    @staticmethod
    def get_package_version_perks(package_version, db_alias: str = None) -> Dict[str, Any]:
        """
        Extracts normalized, DB-driven package perks from PackageVersion.perks_config
        (falling back to active CREDIT_WALLET entitlement configuration).
        Nothing is hardcoded to package names.
        """
        raw: Dict[str, Any] = {}
        if package_version:
            ver_cfg = getattr(package_version, 'perks_config', None)
            if isinstance(ver_cfg, dict):
                raw.update(ver_cfg)
            try:
                alias = db_alias or get_current_tenant_db_alias() or 'default'
                if hasattr(package_version, 'entitlement_definitions'):
                    for ent in package_version.entitlement_definitions.using(alias).filter(
                        entitlement_type='CREDIT_WALLET', status='ACTIVE'
                    ):
                        if isinstance(ent.configuration, dict):
                            for k, v in ent.configuration.items():
                                raw.setdefault(k, v)
            except Exception:
                pass

        return BookingWaitlistAttendanceService._normalize_raw_perks(raw)

    @staticmethod
    def _normalize_raw_perks(raw: Dict[str, Any], fallback: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Normalizes raw perks dict into canonical typed settings without hardcoded plan names."""
        fb = fallback or {}
        cross_mode = str(raw.get('cross_branch_mode') or fb.get('cross_branch_mode') or 'CATALOG_BRANCHES').strip().upper()
        if cross_mode not in ('CATALOG_BRANCHES', 'ALL_BRANCHES', 'HOME_ONLY'):
            cross_mode = 'CATALOG_BRANCHES'

        guest_passes_raw = raw.get('guest_passes_per_month', fb.get('guest_passes_per_month', 0))
        try:
            guest_passes = max(0, int(guest_passes_raw or 0))
        except (TypeError, ValueError):
            guest_passes = 0

        pt_credits_raw = raw.get('pt_credits_per_session', fb.get('pt_credits_per_session', 1))
        try:
            pt_credits = Decimal(str(pt_credits_raw)) if pt_credits_raw is not None else Decimal('1.00')
            if pt_credits <= Decimal('0.00'):
                pt_credits = Decimal('1.00')
        except Exception:
            pt_credits = Decimal('1.00')

        adv_override = None
        if raw.get('advance_booking_days_override') not in (None, ''):
            try:
                parsed_adv = int(raw.get('advance_booking_days_override'))
                if parsed_adv > 0:
                    adv_override = parsed_adv
            except (TypeError, ValueError):
                adv_override = None
        elif 'advance_booking_days_override' not in raw:
            adv_override = fb.get('advance_booking_days_override')

        assessment_credits = None
        if raw.get('assessment_credits') not in (None, ''):
            try:
                parsed_ac = int(raw.get('assessment_credits'))
                if parsed_ac >= 0:
                    assessment_credits = parsed_ac
            except (TypeError, ValueError):
                assessment_credits = None
        elif 'assessment_credits' not in raw:
            assessment_credits = fb.get('assessment_credits')

        return {
            'cross_branch_mode': cross_mode,
            'include_assessments': bool(raw.get('include_assessments', fb.get('include_assessments', False))),
            'assessment_credits': assessment_credits,
            'guest_passes_per_month': guest_passes,
            'pt_enabled': bool(raw.get('pt_enabled', fb.get('pt_enabled', False))),
            'pt_credits_per_session': pt_credits,
            'advance_booking_days_override': adv_override,
        }

    @classmethod
    def get_membership_effective_perks(cls, membership: Optional[Membership], db_alias: str = None) -> Dict[str, Any]:
        """Resolves dynamic perks for a specific Membership from its frozen transition/contract snapshot or package_version."""
        if not membership:
            return cls.get_package_version_perks(None, db_alias=db_alias)
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        pkg_ver = getattr(membership, 'package_version', None)
        perks = cls.get_package_version_perks(pkg_ver, db_alias=alias)
        pkg_ver_id = getattr(membership, 'package_version_id', None) or (getattr(pkg_ver, 'id', None) if pkg_ver else None)

        frozen_raw = None
        try:
            from .models_memberships import MembershipPackageHistory
            hist = (
                MembershipPackageHistory.objects.using(alias)
                .filter(membership=membership, to_package_version_id=pkg_ver_id, change_type='UPGRADE')
                .order_by('-effective_at', '-created_at')
                .first()
            ) if pkg_ver_id else None
            hist_perks = getattr(hist, 'perks_snapshot', None) if hist else None
            if isinstance(hist_perks, dict) and hist_perks:
                frozen_raw = hist_perks
        except Exception:
            pass

        if not frozen_raw:
            try:
                snap = getattr(membership, 'contract_snapshot', None)
                snap_perks = getattr(snap, 'perks_config', None) if snap else None
                snap_ver_id = getattr(snap, 'package_version_id', None) if snap else None
                if (
                    isinstance(snap_perks, dict)
                    and snap_perks
                    and (not pkg_ver_id or snap_ver_id == pkg_ver_id)
                ):
                    frozen_raw = snap_perks
            except Exception:
                pass

        if isinstance(frozen_raw, dict) and frozen_raw:
            merged_res = cls.get_package_version_perks(None, db_alias=alias)
            merged_res.update({k: v for k, v in perks.items()})
            for k, v in cls._normalize_raw_perks(frozen_raw, fallback=perks).items():
                merged_res[k] = v
            return merged_res
        return perks

    @classmethod
    def get_member_guest_pass_summary(
        cls,
        membership: Optional[Membership],
        db_alias: str = None,
    ) -> Dict[str, Any]:
        """Returns current calendar-month guest pass allowance and usage for a membership."""
        if not membership:
            return {'enabled': False, 'limit': 0, 'used': 0, 'remaining': 0}
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        perks = cls.get_membership_effective_perks(membership, db_alias=alias)
        limit = int(perks.get('guest_passes_per_month', 0) or 0)
        if limit <= 0:
            return {'enabled': False, 'limit': 0, 'used': 0, 'remaining': 0}
        org = getattr(membership, 'organization', None) or (membership.package.organization if getattr(membership, 'package', None) else None)
        if org:
            from .models_govern import OrganizationSettings
            org_settings = OrganizationSettings.objects.using(alias).filter(organization=org).first()
            if org_settings and org_settings.allow_guest_passes is False:
                return {'enabled': False, 'limit': 0, 'used': 0, 'remaining': 0}
        now = timezone.now()
        used = Booking.objects.using(alias).filter(
            membership=membership,
            is_guest_pass=True,
            booked_at__year=now.year,
            booked_at__month=now.month,
            status__in=['CONFIRMED', 'RESERVED', 'COMPLETED'],
        ).count()
        return {
            'enabled': True,
            'limit': limit,
            'used': used,
            'remaining': max(0, limit - used),
        }

    @staticmethod
    def get_membership_credit_entitlement(
        membership: Optional[Membership],
        db_alias: str = None,
    ) -> Tuple[bool, Optional[MembershipEntitlement]]:
        """Single source of truth for whether a membership operates as a CREDIT_WALLET (Elite)."""
        if not membership:
            return False, None
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        credit_ent = (
            membership.entitlements.using(alias)
            .filter(status='ACTIVE', entitlement_type='CREDIT_WALLET')
            .first()
        )
        is_credit = bool(
            credit_ent
            and (
                credit_ent.is_unlimited
                or (credit_ent.remaining_units is not None and credit_ent.remaining_units > 0)
                or credit_ent.allocated_units
            )
        )
        return is_credit, credit_ent

    @staticmethod
    def get_occurrence_required_credits(
        occurrence: Optional[ClassOccurrence],
        fallback_program=None,
    ) -> Decimal:
        """
        Single canonical resolver for how many booking credits a class occurrence costs.
        Priority: ProgramCategory.credits -> Program.credits -> ClassCategory.credits -> fallback Program.credits -> 1.00.
        Preserves fractional decimal values (e.g. 0.50, 1.50).
        """
        template = getattr(occurrence, 'class_template', None) if occurrence else None
        occ_program = getattr(template, 'program', None) if template else None
        prog_category = getattr(occ_program, 'category', None) if occ_program else None
        cls_category = getattr(template, 'category', None) if template else None

        raw_credits = None
        for source in (prog_category, occ_program, cls_category, fallback_program):
            val = getattr(source, 'credits', None) if source else None
            if val is not None:
                try:
                    dec_val = Decimal(str(val))
                    if dec_val > Decimal('0.00'):
                        raw_credits = dec_val
                        break
                except Exception:
                    continue

        return raw_credits.quantize(Decimal('0.01')) if raw_credits is not None else Decimal('1.00')

    @classmethod
    def is_membership_branch_permitted(
        cls,
        membership: Membership,
        occurrence: ClassOccurrence,
        db_alias: str = None,
        is_credit_based: Optional[bool] = None,
        has_passport: Optional[bool] = None,
    ) -> Tuple[bool, Optional[str]]:
        """
        Validates branch availability consistently across schedule, eligibility, and booking.
        - Credit-based (Elite): honors dynamic cross_branch_mode + Program/PackageBranchAvailability.
        - Session-based: preserves PackageBranchAvailability with existing passport bypass.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        if not membership or not occurrence or not getattr(occurrence, 'branch_id', None):
            return True, None

        if is_credit_based is None:
            is_credit_based, _ = cls.get_membership_credit_entitlement(membership, db_alias=alias)

        from .models_catalog import PackageBranchAvailability, ProgramBranchAvailability
        pkg = membership.package_version.package if membership.package_version else membership.package
        prog = membership.program or (pkg.program if pkg else None)

        if is_credit_based:
            perks = cls.get_membership_effective_perks(membership, db_alias=alias)
            cross_mode = perks.get('cross_branch_mode', 'CATALOG_BRANCHES')
            if cross_mode == 'ALL_BRANCHES':
                return True, None
            if cross_mode == 'HOME_ONLY':
                if membership.home_branch_id and occurrence.branch_id != membership.home_branch_id:
                    return False, f"Your package is only valid at your home branch ('{membership.home_branch.name}')."
                return True, None

            # CATALOG_BRANCHES: follow PackageBranchAvailability, or fallback to ProgramBranchAvailability
            if pkg:
                pba_qs = PackageBranchAvailability.objects.using(alias).filter(package=pkg)
                if pba_qs.exists():
                    if not pba_qs.filter(branch=occurrence.branch, status='ENABLED').exists():
                        return False, f"Your package is not valid at '{occurrence.branch.name}'."
                    return True, None
            if prog:
                prog_qs = ProgramBranchAvailability.objects.using(alias).filter(program=prog)
                if prog_qs.exists() and not prog_qs.filter(branch=occurrence.branch, is_active=True).exists():
                    return False, f"Your program is not available at '{occurrence.branch.name}'."
            return True, None

        # Non-Elite session-based: preserve exact existing contract
        _is_cross_branch = bool(membership.home_branch_id and occurrence.branch_id != membership.home_branch_id)
        if has_passport is None:
            has_passport = membership.entitlements.using(alias).filter(
                status='ACTIVE',
                entitlement_type__in=['CROSS_BRANCH', 'CROSS_BRANCH_SESSION'],
            ).filter(models.Q(is_unlimited=True) | models.Q(allocated_units__gt=0)).exists()

        # Package branch availability is a SALES/catalog config (where a package can be
        # purchased), not an attendance restriction. Only enforce it for CROSS-branch
        # bookings without a passport; never block a member at their own home branch.
        if pkg and _is_cross_branch and not has_passport:
            pba_qs = PackageBranchAvailability.objects.using(alias).filter(package=pkg)
            if pba_qs.exists() and not pba_qs.filter(branch=occurrence.branch, status='ENABLED').exists():
                return False, f"Your package is not valid at '{occurrence.branch.name}'."
        return True, None

    @classmethod
    def get_effective_advance_booking_days(
        cls,
        organization,
        branch=None,
        membership=None,
        db_alias: Optional[str] = None,
        effective_bp: Optional[Dict[str, Any]] = None,
    ) -> int:
        """
        Single source of truth for the member's allowed advance booking window (in days):
        Package perk `advance_booking_days_override` -> Effective Booking Policy `advance_booking_days_max` -> 14.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        if membership:
            adv_override = cls.get_membership_effective_perks(membership, db_alias=alias).get('advance_booking_days_override')
            if adv_override is not None:
                try:
                    parsed = int(adv_override)
                    if parsed > 0:
                        return parsed
                except (TypeError, ValueError):
                    pass

        if effective_bp is None and organization is not None:
            from .services_booking_policy import BookingPolicyService
            effective_bp = BookingPolicyService.get_effective_policy(organization, branch=branch, db_alias=alias)

        raw_max = (effective_bp or {}).get('advance_booking_days_max')
        try:
            parsed_max = int(raw_max) if raw_max is not None else 14
            return parsed_max if parsed_max > 0 else 14
        except (TypeError, ValueError):
            return 14

    @classmethod
    def _get_booking_consumed_units(
        cls,
        booking: Booking,
        occurrence: Optional[ClassOccurrence] = None,
        db_alias: str = None,
    ) -> Decimal:
        """Reads exact consumed units from ledger, with smart credit-wallet fallback."""
        if getattr(booking, 'is_guest_pass', False) or getattr(booking, 'booking_type', '') == 'GUEST':
            return Decimal('0.00')
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        try:
            from .models_memberships import MembershipEntitlementLedger
            if booking.entitlement_id:
                net_consumed = (
                    MembershipEntitlementLedger.objects.using(alias)
                    .filter(
                        booking_id=booking.id,
                        membership_entitlement_id=booking.entitlement_id,
                    )
                    .filter(
                        models.Q(transaction_type='CONSUMPTION')
                        | models.Q(transaction_type='REVERSAL', reason_code='RESCHEDULE_CREDIT_REFUND')
                    )
                    .aggregate(total=models.Sum('units'))['total']
                )
                if net_consumed is not None and net_consumed < Decimal('0.00'):
                    return abs(Decimal(str(net_consumed)))
        except Exception:
            pass
        if booking.entitlement and booking.entitlement.entitlement_type == 'CREDIT_WALLET':
            return cls.get_occurrence_required_credits(occurrence or getattr(booking, 'occurrence', None))
        return Decimal('1.00')

    @classmethod
    def resolve_booking_policy(cls, occurrence: ClassOccurrence, db_alias: str = None) -> BookingPolicySet:
        """
        Canonical resolution hierarchy:
        1. Occurrence override (occurrence=occurrence)
        2. ClassTemplate (class_template=occurrence.class_template)
        3. Program (program=occurrence.class_template.program)
        4. Branch (branch=occurrence.branch)
        5. Organization default (organization=occurrence.class_template.category.organization)
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        org = occurrence.class_template.category.organization

        # 1. Occurrence override
        policy = BookingPolicySet.objects.using(alias).filter(occurrence=occurrence, status='ACTIVE').first()
        if policy:
            return policy

        # 2. ClassTemplate
        policy = BookingPolicySet.objects.using(alias).filter(class_template=occurrence.class_template, status='ACTIVE').first()
        if policy:
            return policy

        # 3. Program
        if occurrence.class_template.program:
            policy = BookingPolicySet.objects.using(alias).filter(program=occurrence.class_template.program, status='ACTIVE').first()
            if policy:
                return policy

        # 4. Branch
        policy = BookingPolicySet.objects.using(alias).filter(branch=occurrence.branch, status='ACTIVE').first()
        if policy:
            return policy

        # 5. Organization default
        return (
            BookingPolicySet.objects.using(alias).filter(
                organization=org, branch__isnull=True, program__isnull=True,
                class_template__isnull=True, occurrence__isnull=True, status='ACTIVE'
            ).first()
            or BookingPolicySet.objects.using(alias).filter(organization=org, status='ACTIVE').first()
        )

    @classmethod
    def resolve_cancellation_rule(cls, booking: Booking, db_alias: str = None) -> BookingCancellationRule:
        """
        Canonical cancellation rule resolution:
        1. Applied policy set rules
        2. ClassTemplate rule
        3. Program rule
        4. Branch rule
        5. Organization default rule
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        occ = booking.occurrence
        org = occ.class_template.category.organization

        policy = cls.resolve_booking_policy(occ, db_alias=alias)
        if policy:
            rule = BookingCancellationRule.objects.using(alias).filter(booking_policy_set=policy, status='ACTIVE').order_by('priority').first()
            if rule:
                return rule

        rule = BookingCancellationRule.objects.using(alias).filter(class_template=occ.class_template, status='ACTIVE').order_by('priority').first()
        if rule:
            return rule

        if occ.class_template.program:
            rule = BookingCancellationRule.objects.using(alias).filter(program=occ.class_template.program, status='ACTIVE').order_by('priority').first()
            if rule:
                return rule

        rule = BookingCancellationRule.objects.using(alias).filter(branch=booking.branch, status='ACTIVE').order_by('priority').first()
        if rule:
            return rule

        return BookingCancellationRule.objects.using(alias).filter(organization=org, status='ACTIVE').order_by('priority').first()

    @classmethod
    def resolve_attendance_policy(cls, occurrence: ClassOccurrence, db_alias: str = None) -> AttendancePolicySet:
        """
        Canonical attendance policy resolution:
        1. ClassTemplate
        2. Program
        3. Branch
        4. Organization
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        org = occurrence.class_template.category.organization

        policy = AttendancePolicySet.objects.using(alias).filter(class_template=occurrence.class_template, status='ACTIVE').first()
        if policy:
            return policy

        if occurrence.class_template.program:
            policy = AttendancePolicySet.objects.using(alias).filter(program=occurrence.class_template.program, status='ACTIVE').first()
            if policy:
                return policy

        policy = AttendancePolicySet.objects.using(alias).filter(organization=org, status='ACTIVE').first()
        if policy:
            return policy

        # Auto-initialize a default org AttendancePolicySet ONLY when the org has NO policy at
        # all. If an admin has deactivated existing policies, respect that intent and do not
        # resurrect enforcement (also avoids MultipleObjectsReturned when duplicates exist).
        if org and not AttendancePolicySet.objects.using(alias).filter(organization=org).exists():
            policy, created = AttendancePolicySet.objects.using(alias).get_or_create(
                organization=org,
                name=f"{org.name} Standard Attendance Policy",
                defaults={
                    'rule_behavior': 'OPERATIONAL',
                    'normal_max_advance_bookings': 7,
                    'restricted_max_advance_bookings': 1,
                    'restriction_threshold': 2,
                    'reset_on_successful_attendance': True,
                    'no_show_mark_after_minutes': 0,
                    'status': 'ACTIVE',
                }
            )
            if created:
                AttendancePenaltyRule.objects.using(alias).create(
                    attendance_policy_set=policy,
                    rule_code='FIRST_NO_SHOW',
                    base_session_units=Decimal('1.00'),
                    additional_penalty_units=Decimal('0.00'),
                    priority=10,
                    status='ACTIVE',
                )
                AttendancePenaltyRule.objects.using(alias).create(
                    attendance_policy_set=policy,
                    rule_code='CONSECUTIVE_NO_SHOW',
                    base_session_units=Decimal('1.00'),
                    additional_penalty_units=Decimal('0.00'),
                    priority=20,
                    status='ACTIVE',
                )
                AttendancePenaltyRule.objects.using(alias).create(
                    attendance_policy_set=policy,
                    rule_code='RESTRICTED_NO_SHOW',
                    base_session_units=Decimal('1.00'),
                    additional_penalty_units=Decimal('1.00'),
                    priority=30,
                    status='ACTIVE',
                )
            return policy

        return None

    @classmethod
    def can_member_book(cls, user_profile: UserProfile, organization, occurrence: ClassOccurrence = None, db_alias: str = None) -> tuple:
        """
        Asks the attendance / no-show restriction service if the member is permitted to book.
        Returns (is_allowed: bool, reason: str).
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        if occurrence:
            attendance_policy = cls.resolve_attendance_policy(occurrence, db_alias=alias)
        else:
            attendance_policy = AttendancePolicySet.objects.using(alias).filter(
                organization=organization,
                status='ACTIVE'
            ).first()

        if not attendance_policy:
            return True, ""

        member_state = MemberAttendanceState.objects.using(alias).filter(
            user_profile=user_profile,
            attendance_policy_set=attendance_policy,
        ).first()

        if member_state and member_state.booking_mode == 'SINGLE_BOOKING':
            # Dynamic Cooling-Off Expiration Check
            branch = occurrence.branch if occurrence else None
            from .services_booking_policy import BookingPolicyService
            effective_bp = BookingPolicyService.get_effective_policy(organization, branch=branch, db_alias=alias)
            cooling_days = int(
                effective_bp.get('no_show_cooling_off_days')
                or getattr(attendance_policy, 'restriction_duration_days', 7)
                or 7
            )
            now = timezone.now()

            # If cooling-off window has elapsed, auto-restore member to NORMAL mode
            if member_state.restriction_started_at and now > (member_state.restriction_started_at + timedelta(days=cooling_days)):
                member_state.booking_mode = 'NORMAL'
                member_state.consecutive_no_show_count = 0
                normal_max = int(
                    effective_bp.get('max_upcoming_bookings')
                    or getattr(attendance_policy, 'normal_max_advance_bookings', 7)
                    or 7
                )
                member_state.current_max_advance_bookings = normal_max
                member_state.save(using=alias, update_fields=['booking_mode', 'consecutive_no_show_count', 'current_max_advance_bookings', 'updated_at'])

                try:
                    AttendancePolicyEvent.objects.using(alias).create(
                        user_profile=user_profile,
                        attendance_policy_set=attendance_policy,
                        event_type='POLICY_RESET',
                        new_booking_mode='NORMAL',
                        reason=f"No-show restriction cooling-off period ({cooling_days} days) completed; auto-restored to NORMAL",
                        triggered_by_type='SYSTEM',
                        created_at=now
                    )
                except Exception as log_e:
                    logger.warning("Failed to log cooling-off reset event: %s", log_e)
            else:
                active_advance = Booking.objects.using(alias).filter(
                    user_profile=user_profile,
                    status__in=['CONFIRMED', 'RESERVED', 'BOOKED'],
                    occurrence__start_at__gt=now
                ).count()
                max_allowed = member_state.current_max_advance_bookings or int(effective_bp.get('restricted_max_advance_bookings', 1))
                if active_advance >= max_allowed:
                    return (
                        False,
                        f"Booking restricted due to previous no-shows. Maximum active advance bookings allowed: {max_allowed}."
                    )

        return True, ""

    @classmethod
    def resolve_package_class_access(cls, package_version, occurrence: ClassOccurrence, db_alias: str = None) -> dict:
        """
        Validates class access against the member's exact package_version_id and
        the current PackageClassAccessRule implementation.
        Priority hierarchy:
        1. ClassTemplate + Branch
        2. ClassTemplate + Global (branch is null)
        3. ClassCategory + Branch
        4. ClassCategory + Global (branch is null)
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        from .models_classes import PackageClassAccessRule

        if not package_version:
            return {
                'allowed': True,
                'access_type': 'INCLUDED',
                'rule': None,
                'units': Decimal('1.00'),
                'entitlement_type': None
            }

        rules = PackageClassAccessRule.objects.using(alias).filter(
            package_version=package_version,
            status='ACTIVE'
        )

        if not rules.exists():
            # No specific restriction rules defined for this package version
            return {
                'allowed': True,
                'access_type': 'INCLUDED',
                'rule': None,
                'units': Decimal('1.00'),
                'entitlement_type': None
            }

        template = occurrence.class_template
        category = template.category if template else None
        branch = occurrence.branch

        # 1. Template + Branch
        rule = rules.filter(class_template=template, branch=branch).first()
        # 2. Template (all branches)
        if not rule:
            rule = rules.filter(class_template=template, branch__isnull=True).first()
        # 3. Category + Branch
        if not rule and category:
            rule = rules.filter(class_category=category, branch=branch).first()
        # 4. Category (all branches)
        if not rule and category:
            rule = rules.filter(class_category=category, branch__isnull=True).first()

        if not rule:
            tpl_name = template.name if template else 'Unknown'
            return {
                'allowed': False,
                'access_type': 'EXCLUDED',
                'rule': None,
                'reason': f"Class '{tpl_name}' is not included in package version {package_version.version_number}."
            }

        if rule.access_type == 'EXCLUDED':
            tpl_name = template.name if template else 'Unknown'
            return {
                'allowed': False,
                'access_type': 'EXCLUDED',
                'rule': rule,
                'reason': f"Class '{tpl_name}' is explicitly excluded for package version {package_version.version_number}."
            }
        elif rule.access_type in ('ADD_ON', 'PAY_PER_USE'):
            tpl_name = template.name if template else 'Unknown'
            return {
                'allowed': False,
                'access_type': rule.access_type,
                'rule': rule,
                'reason': f"Class '{tpl_name}' requires add-on or pay-per-use payment for package version {package_version.version_number}."
            }

        return {
            'allowed': True,
            'access_type': rule.access_type,
            'rule': rule,
            'units': rule.units_per_booking,
            'entitlement_type': rule.entitlement_type
        }

    @classmethod
    def evaluate_occurrence_eligibility(
        cls,
        occurrence: ClassOccurrence,
        membership: Membership = None,
        user_profile: UserProfile = None,
        db_alias: str = None,
        booking_type: str = 'MEMBER',
        is_staff: bool = False,
    ) -> dict:
        """
        Authoritatively evaluates whether an occurrence is bookable for a specific membership and user.
        Returns:
            {'eligible': bool, 'reason_code': str | None, 'reason_message': str | None}
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        now = timezone.now()

        # 1. Occurrence Lifecycle Status
        if occurrence.status == 'CANCELLED':
            return {
                'eligible': False,
                'reason_code': 'OCCURRENCE_CANCELLED',
                'reason_message': 'This class session is cancelled.',
            }
        if occurrence.status == 'DEACTIVATED':
            return {
                'eligible': False,
                'reason_code': 'OCCURRENCE_DEACTIVATED',
                'reason_message': 'This class session is deactivated.',
            }
        if occurrence.status == 'COMPLETED' and not is_staff:
            return {
                'eligible': False,
                'reason_code': 'OCCURRENCE_COMPLETED',
                'reason_message': 'This class session is already completed.',
            }
        if (occurrence.start_at
                and (occurrence.start_at + timedelta(minutes=BOOKING_GRACE_AFTER_START_MIN)) <= now
                and not is_staff):
            return {
                'eligible': False,
                'reason_code': 'PAST_OCCURRENCE',
                'reason_message': 'This class session has already started or ended.',
            }

        # 2. Program Branch Availability
        from .models_catalog import ProgramBranchAvailability
        if occurrence.class_template and occurrence.class_template.program:
            pba = ProgramBranchAvailability.objects.using(alias).filter(
                program=occurrence.class_template.program,
                branch=occurrence.branch
            ).first()
            if pba and not pba.is_active:
                return {
                    'eligible': False,
                    'reason_code': 'PROGRAM_UNAVAILABLE_AT_BRANCH',
                    'reason_message': f"Program is not permitted at branch '{occurrence.branch.name}'.",
                }

        # 3. Class Branch Availability
        from .models_classes import ClassBranchAvailability
        cba = ClassBranchAvailability.objects.using(alias).filter(
            class_template=occurrence.class_template,
            branch=occurrence.branch
        ).first()
        if cba and cba.status not in ('ACTIVE', 'ENABLED'):
            return {
                'eligible': False,
                'reason_code': 'CLASS_UNAVAILABLE_AT_BRANCH',
                'reason_message': f"Class is not active at branch '{occurrence.branch.name}'.",
            }

        # 4. Membership Specific Validations (if membership provided)
        if membership:
            bp = cls.resolve_booking_policy(occurrence, db_alias=alias)
            parq_enforced = bool(bp.require_parq if bp else (getattr(membership, 'parq_form_id', None) is not None or getattr(membership, 'parq_form', None) is not None))
            if parq_enforced and getattr(membership, 'parq_status', 'PENDING') != 'COMPLETED':
                return {
                    'eligible': False,
                    'reason_code': 'PARQ_REQUIRED',
                    'reason_message': f"A completed and digitally signed PAR-Q is required before booking classes under membership {membership.membership_number}.",
                }
            if membership.legacy_reference and 'PROVISIONAL_CASH_LIMIT_REACHED' in membership.legacy_reference:
                return {
                    'eligible': False,
                    'reason_code': 'PAYMENT_APPROVAL_PENDING_LIMIT_REACHED',
                    'reason_message': 'Cash payment approval is still pending and provisional session limit has been reached.',
                }
            from .services_memberships import MembershipLifecycleService
            MembershipLifecycleService.auto_sync_freeze_status(membership, db_alias=alias)

            occ_date = occurrence.start_at.date() if occurrence.start_at else now.date()
            from .models_memberships import MembershipFreeze
            matching_freeze = MembershipFreeze.objects.using(alias).filter(
                membership=membership,
                status__in=['ACTIVE', 'SCHEDULED'],
                freeze_from__lte=occ_date,
                freeze_until__gte=occ_date,
            ).first()
            if matching_freeze:
                return {
                    'eligible': False,
                    'reason_code': 'MEMBERSHIP_FROZEN',
                    'reason_message': f"Membership is frozen from {matching_freeze.freeze_from} to {matching_freeze.freeze_until}. No class bookings allowed during the freeze window.",
                }

            if membership.status not in ('ACTIVE', 'FROZEN'):
                return {
                    'eligible': False,
                    'reason_code': 'MEMBERSHIP_INACTIVE',
                    'reason_message': f"Selected membership is {membership.status}.",
                }
            if membership.end_date and membership.end_date < occ_date:
                return {
                    'eligible': False,
                    'reason_code': 'MEMBERSHIP_EXPIRED',
                    'reason_message': f"Selected membership expires on {membership.end_date}, before class date {occ_date}.",
                }
            if membership.end_date and occurrence.start_at and membership.end_date < occurrence.start_at.date():
                return {
                    'eligible': False,
                    'reason_code': 'MEMBERSHIP_EXPIRED_ON_DATE',
                    'reason_message': f"Membership will be expired on the class date ({occurrence.start_at.date()}).",
                }
            from .models_memberships import MembershipFreeze
            if occurrence.start_at and MembershipFreeze.objects.using(alias).filter(
                membership=membership,
                status__in=['ACTIVE', 'SCHEDULED'],
                freeze_from__lte=occurrence.start_at.date(),
                freeze_until__gte=occurrence.start_at.date()
            ).exists():
                return {
                    'eligible': False,
                    'reason_code': 'MEMBERSHIP_FROZEN_ON_DATE',
                    'reason_message': 'Class occurs during an active or scheduled membership freeze window.',
                }

            # Resolve if membership is Credit-Based (Elite) vs Session-Based
            ent_qs = membership.entitlements.using(alias).filter(status='ACTIVE')
            is_credit_based, credit_ent = cls.get_membership_credit_entitlement(membership, db_alias=alias)

            # Package / Program Branch Availability (unified across schedule, eligibility, and booking)
            branch_ok, branch_err = cls.is_membership_branch_permitted(
                membership,
                occurrence,
                db_alias=alias,
                is_credit_based=is_credit_based,
            )
            if not branch_ok:
                return {
                    'eligible': False,
                    'reason_code': 'BRANCH_NOT_PERMITTED',
                    'reason_message': branch_err or f"Your package is not valid at '{occurrence.branch.name}'.",
                }

            if is_credit_based:
                # Credit-based membership: Universal access to all classes across all programs
                required_credits = cls.get_occurrence_required_credits(occurrence)

                if not credit_ent or (not credit_ent.is_unlimited and credit_ent.remaining_units < required_credits):
                    return {
                        'eligible': False,
                        'reason_code': 'INSUFFICIENT_CREDITS',
                        'reason_message': f"Insufficient credits. This class requires {required_credits} credits, but you have {credit_ent.remaining_units if credit_ent else 0} remaining.",
                    }
            else:
                # Session-based membership
                # Package Class Access Rule
                if membership.package_version:
                    access_res = cls.resolve_package_class_access(membership.package_version, occurrence, db_alias=alias)
                    if not access_res.get('allowed'):
                        return {
                            'eligible': False,
                            'reason_code': 'PACKAGE_CLASS_EXCLUDED',
                            'reason_message': access_res.get('reason') or "Membership package does not include this class.",
                        }

                is_cross_branch = bool(membership.home_branch and occurrence.branch_id != membership.home_branch_id)
                if is_cross_branch:
                    # Check Central Administration Passport Policy
                    from .models_govern import OrganizationSettings
                    org_settings = OrganizationSettings.objects.using(alias).filter(organization=membership.organization).first()
                    passport_cfg = (org_settings.membership_config or {}).get('passport_config', {}) if org_settings else {}

                    # If passport access is explicitly disabled in Administration
                    if passport_cfg.get('is_enabled') is False or passport_cfg.get('allow_cross_branch_booking') is False:
                        return {
                            'eligible': False,
                            'reason_code': 'PASSPORT_DISABLED',
                            'reason_message': "Cross-branch studio access is currently disabled by administration policy.",
                            'can_raise_ticket': False,
                        }

                    # If administration grants unlimited cross-branch access
                    if passport_cfg.get('is_unlimited_cross') is True:
                        home_ent = ent_qs.filter(entitlement_type='HOME_BRANCH_SESSION').first() or ent_qs.exclude(
                            entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH', 'CREDIT_WALLET']
                        ).first()
                        if home_ent and not home_ent.is_unlimited and home_ent.remaining_units <= 0:
                            return {
                                'eligible': False,
                                'reason_code': 'NO_ENTITLEMENT_REMAINING',
                                'reason_message': 'No remaining session credits in your active pack.',
                            }
                        return {
                            'eligible': True,
                            'can_raise_ticket': False,
                        }

                    passport_ent = ent_qs.filter(
                        models.Q(entitlement_type='CROSS_BRANCH_SESSION') | models.Q(entitlement_type='CROSS_BRANCH')
                    ).first()
                    home_ent = ent_qs.filter(entitlement_type='HOME_BRANCH_SESSION').first() or ent_qs.exclude(
                        entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH', 'CREDIT_WALLET']
                    ).first()

                    # Case A: Package never had passport sessions configured
                    if not passport_ent or (not passport_ent.is_unlimited and (passport_ent.allocated_units is None or passport_ent.allocated_units <= 0)):
                        return {
                            'eligible': False,
                            'reason_code': 'NO_PASSPORT_INCLUDED',
                            'reason_message': "Your package does not include any passport session. Raise a ticket for purchase.",
                            'can_raise_ticket': True,
                        }

                    # Case B: Passport sessions exhausted, check if home sessions remain
                    if not passport_ent.is_unlimited and passport_ent.remaining_units <= 0:
                        home_rem = home_ent.remaining_units if home_ent and not home_ent.is_unlimited else (Decimal('999') if home_ent and home_ent.is_unlimited else Decimal('0'))
                        if home_rem > 0:
                            return {
                                'eligible': False,
                                'reason_code': 'PASSPORT_EXHAUSTED_PURCHASE_ALLOWED',
                                'reason_message': "All passport sessions have been consumed. You can purchase additional passport sessions to book at this branch.",
                                'can_purchase_passport': True,
                            }
                        else:
                            return {
                                'eligible': False,
                                'reason_code': 'NO_ENTITLEMENT_REMAINING',
                                'reason_message': 'No remaining session credits in your active pack. Please renew or purchase a new pack.',
                            }

                    # Case C: Passport sessions available, check home session pool
                    if home_ent and not home_ent.is_unlimited and home_ent.remaining_units <= 0:
                        return {
                            'eligible': False,
                            'reason_code': 'NO_ENTITLEMENT_REMAINING',
                            'reason_message': 'No remaining session credits in your active pack. Please renew or purchase a new pack.',
                        }
                else:
                    # Home branch
                    home_ent = ent_qs.filter(
                        models.Q(is_unlimited=True) | models.Q(allocated_units__gt=models.F('consumed_units')),
                        entitlement_type='HOME_BRANCH_SESSION'
                    ).first() or ent_qs.filter(
                        models.Q(is_unlimited=True) | models.Q(allocated_units__gt=models.F('consumed_units'))
                    ).exclude(entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH', 'CREDIT_WALLET']).first()
                    if not home_ent:
                        return {
                            'eligible': False,
                            'reason_code': 'NO_ENTITLEMENT_REMAINING',
                            'reason_message': 'No remaining session credits in your active pack. Please renew or purchase a new pack.',
                        }

        # 5. User Duplicate Booking Check
        if user_profile:
            has_booking = occurrence.bookings.using(alias).filter(
                user_profile=user_profile,
                status__in=['CONFIRMED', 'RESERVED', 'WAITLISTED']
            ).exists()
            if has_booking:
                return {
                    'eligible': False,
                    'reason_code': 'ALREADY_BOOKED',
                    'reason_message': 'Member already has an active booking or waitlist entry for this class.',
                }

        # 6. Capacity Check
        from .models_crm import TrialBooking
        booked_user_emails = set(
            occurrence.bookings.using(alias).filter(
                status__in=['CONFIRMED', 'RESERVED', 'COMPLETED']
            ).values_list('user_profile__user__email', flat=True)
        )
        trial_qs = TrialBooking.objects.using(alias).filter(
            class_occurrence_id=occurrence.id,
            status__in=['BOOKED', 'CONFIRMED', 'ATTENDED']
        )
        if booked_user_emails:
            trial_qs = trial_qs.exclude(lead__email_normalized__in=booked_user_emails)
        if user_profile and user_profile.user:
            trial_qs = trial_qs.exclude(
                models.Q(lead__email_normalized__iexact=user_profile.user.email) |
                (models.Q(lead__phone_normalized=user_profile.user.phone) if user_profile.user.phone else models.Q(pk=None))
            )
        trial_enrolled = trial_qs.count()
        enrolled_count = occurrence.bookings.using(alias).filter(
            status__in=['CONFIRMED', 'RESERVED', 'COMPLETED']
        ).count() + trial_enrolled

        if booking_type == 'TRIAL':
            effective_trial_cap = (
                occurrence.trial_capacity
                if occurrence.trial_capacity is not None
                else (occurrence.class_template.default_trial_capacity if occurrence.class_template else 0)
            )

            if effective_trial_cap <= 0:
                return {
                    'eligible': False,
                    'reason_code': 'TRIAL_NOT_PERMITTED',
                    'reason_message': 'Trial bookings are not enabled for this session.',
                }

            if enrolled_count >= occurrence.capacity:
                return {
                    'eligible': False,
                    'reason_code': 'TRIAL_CAPACITY_FULL',
                    'reason_message': 'This class session is fully booked. No trial slots available.',
                }

            existing_trials = occurrence.bookings.using(alias).filter(
                booking_type='TRIAL',
                status__in=['CONFIRMED', 'RESERVED', 'COMPLETED']
            ).count() + trial_enrolled

            if existing_trials >= effective_trial_cap:
                return {
                    'eligible': False,
                    'reason_code': 'TRIAL_CAPACITY_FULL',
                    'reason_message': 'Trial capacity reached for this session. This trial session is now full.',
                }
        else:
            if enrolled_count >= occurrence.capacity:
                booking_policy = cls.resolve_booking_policy(occurrence, db_alias=alias) if occurrence else None
                if booking_policy and booking_policy.allow_waitlist is not None:
                    allow_waitlist = booking_policy.allow_waitlist
                elif occurrence.class_template and occurrence.class_template.allow_waitlist is not None:
                    allow_waitlist = occurrence.class_template.allow_waitlist
                else:
                    allow_waitlist = True

                if booking_policy and booking_policy.waitlist_capacity is not None:
                    waitlist_cap = booking_policy.waitlist_capacity
                elif occurrence.waitlist_capacity is not None:
                    waitlist_cap = occurrence.waitlist_capacity
                elif occurrence.class_template and occurrence.class_template.default_waitlist_capacity is not None:
                    waitlist_cap = occurrence.class_template.default_waitlist_capacity
                else:
                    waitlist_cap = 5
                if not allow_waitlist or waitlist_cap <= 0:
                    return {
                        'eligible': False,
                        'reason_code': 'CLASS_FULL',
                        'reason_message': 'Class session is at full capacity.',
                    }
                wl_count = occurrence.bookings.using(alias).filter(status='WAITLISTED').count()
                if wl_count >= waitlist_cap:
                    return {
                        'eligible': False,
                        'reason_code': 'WAITLIST_FULL',
                        'reason_message': 'Class capacity and waitlist are both full.',
                    }

        return {
            'eligible': True,
            'reason_code': None,
            'reason_message': None,
        }

    @classmethod
    def resolve_member_booking_membership(
        cls,
        user_profile: UserProfile,
        occurrence: ClassOccurrence,
        db_alias: str = None,
    ) -> Optional[Membership]:
        """
        Intelligently resolves the most appropriate active membership for a class booking.
        Priority:
        1. Dedicated Session-based membership matching the class occurrence's Program Category (or Program)
           with active sessions remaining (deducts 1 session, preserving flexible Elite credits).
        2. Elite / Universal Credit-based membership (CREDIT_WALLET) with sufficient credits remaining
           to cover the category's required credits.
        3. Any active membership with PackageClassAccessRule permitting this class.
        4. Fallback to any active membership valid on the occurrence date.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        occ_date = occurrence.start_at.date() if occurrence.start_at else timezone.now().date()

        active_memberships = list(
            Membership.objects.using(alias)
            .filter(
                user_profile=user_profile,
                status__in=['ACTIVE', 'FROZEN'],
                end_date__gte=occ_date
            )
            .filter(
                models.Q(start_date__lte=occ_date) | models.Q(start_date__isnull=True)
            )
            .select_related('package', 'package__program', 'package__program__category', 'program', 'program__category', 'home_branch')
            .prefetch_related('entitlements')
            .order_by('end_date', 'start_date')
        )

        if not active_memberships:
            return None

        template = occurrence.class_template
        occ_program = getattr(template, 'program', None) if template else None
        occ_category = getattr(template, 'category', None) or (getattr(occ_program, 'category', None) if occ_program else None)
        occ_cat_id = str(occ_category.id) if occ_category else None
        occ_cat_name = str(getattr(occ_category, 'name', '')).strip().lower() if occ_category else ''
        occ_prog_id = str(occ_program.id) if occ_program else None
        occ_prog_name = str(getattr(occ_program, 'name', '')).strip().lower() if occ_program else ''

        # Determine required credits for elite check via unified resolver
        units_needed = cls.get_occurrence_required_credits(occurrence)

        dedicated_candidates = []
        elite_candidates = []
        fallback_candidates = []

        from .models_memberships import MembershipFreeze
        for mem in active_memberships:
            # Multi-contract isolation: If this specific membership is frozen on occ_date,
            # skip it as a booking candidate so other active/unfrozen contracts can be utilized.
            is_frozen_on_date = (
                mem.status == 'FROZEN'
                or MembershipFreeze.objects.using(alias).filter(
                    membership=mem,
                    status__in=['ACTIVE', 'SCHEDULED'],
                    freeze_from__lte=occ_date,
                    freeze_until__gte=occ_date,
                ).exists()
            )
            if is_frozen_on_date:
                continue

            active_ents = [e for e in mem.entitlements.all() if e.status == 'ACTIVE']
            credit_ent = next((e for e in active_ents if e.entitlement_type == 'CREDIT_WALLET'), None)
            is_elite = bool(credit_ent and (credit_ent.is_unlimited or (credit_ent.remaining_units is not None and credit_ent.remaining_units > 0) or credit_ent.allocated_units))

            if is_elite:
                has_enough = credit_ent.is_unlimited or (credit_ent.remaining_units is not None and credit_ent.remaining_units >= units_needed)
                branch_ok, _ = cls.is_membership_branch_permitted(mem, occurrence, db_alias=alias, is_credit_based=True)
                if has_enough and branch_ok:
                    elite_candidates.append(mem)
                else:
                    fallback_candidates.append(mem)
                continue

            # Dedicated session-based membership
            mem_prog = mem.program or (mem.package.program if mem.package else None)
            mem_cat = getattr(mem_prog, 'category', None) if mem_prog else None
            mem_cat_id = str(mem_cat.id) if mem_cat else None
            mem_cat_name = str(getattr(mem_cat, 'name', '')).strip().lower() if mem_cat else ''
            mem_prog_id = str(mem_prog.id) if mem_prog else None
            mem_prog_name = str(getattr(mem_prog, 'name', '')).strip().lower() if mem_prog else ''

            # Check remaining sessions. Every booking consumes a BASE home session (a cross-branch
            # booking dual-deducts 1 passport + 1 home), so a pack with 0 home sessions is unbookable
            # even if it still holds leftover passport/cross credits. Count ONLY the base home pool
            # here; the passport pool is validated separately below for cross-branch occurrences.
            base_session_ents = [e for e in active_ents if e.entitlement_type in ['HOME_BRANCH_SESSION', 'CLASS_SESSION']]
            has_sessions = any(
                (e.is_unlimited or (e.remaining_units is not None and e.remaining_units > 0) or (e.allocated_units and e.allocated_units > (e.consumed_units or 0)))
                for e in base_session_ents
            )

            is_cat_match = is_matching_program_category(mem_cat, occ_category, mem_prog, occ_program)
            is_cross_occ = bool(mem.home_branch_id and getattr(occurrence, 'branch_id', None) and occurrence.branch_id != mem.home_branch_id)
            passport_ent = next((e for e in active_ents if e.entitlement_type in ['CROSS_BRANCH_SESSION', 'CROSS_BRANCH']), None)
            has_valid_passport = bool(passport_ent and (passport_ent.is_unlimited or (passport_ent.remaining_units is not None and passport_ent.remaining_units > 0)))
            cross_branch_usable = (not is_cross_occ) or has_valid_passport

            if is_cat_match and has_sessions and cross_branch_usable:
                dedicated_candidates.append(mem)
            else:
                fallback_candidates.append(mem)

        # Prefer a pack whose HOME branch matches the class branch, so the booking uses a
        # HOME session (no passport needed) instead of being treated as cross-branch. Without
        # this, a member holding two valid packs (e.g. a Goregaon pack and an Andheri pack) could
        # get the wrong-branch pack picked and fail with a false "no passport" / wrong-pack error.
        occ_branch_id = str(occurrence.branch_id) if getattr(occurrence, 'branch_id', None) else None
        def _branch_rank(m):
            return 0 if (occ_branch_id and str(getattr(m, 'home_branch_id', '')) == occ_branch_id) else 1

        # 1. Dedicated category pack matching occurrence first (preserves flexible Elite credits);
        #    home-branch match wins, then soonest expiry (end_date order is preserved as the tiebreak).
        if dedicated_candidates:
            dedicated_candidates.sort(key=_branch_rank)
            return dedicated_candidates[0]

        # 2. Elite Universal Credit Pack fallback
        if elite_candidates:
            elite_candidates.sort(key=_branch_rank)
            return elite_candidates[0]

        # 3. Fallback to general active membership (also prefer home-branch match)
        if fallback_candidates:
            fallback_candidates.sort(key=_branch_rank)
            return fallback_candidates[0]

        return active_memberships[0]


    @classmethod
    def create_booking(
        cls,
        user_profile: UserProfile,
        occurrence: ClassOccurrence,
        booking_type: str = 'MEMBER',
        booking_source: str = 'WEB',
        membership: Membership = None,
        created_by_user=None,
        payment_status: str = 'PAID',
        confirmation_status: str = 'CONFIRMED',
        initial_status: str = None,
        guest_name: Optional[str] = None,
        guest_phone: Optional[str] = None,
        db_alias: str = None,
    ) -> Booking:
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        with transaction.atomic(using=alias):
            # 1. Validate Member profile and account active
            today = timezone.now().date()
            live_membership = (
                membership
                if membership and membership.status == 'ACTIVE' and membership.end_date >= today
                else Membership.objects.using(alias).filter(
                    user_profile=user_profile,
                    status='ACTIVE',
                    end_date__gte=today,
                ).order_by('-end_date').first()
            )
            if live_membership and user_profile.member_status != 'ACTIVE':
                user_profile.member_status = 'ACTIVE'
                user_profile.save(using=alias, update_fields=['member_status', 'updated_at'])
            if user_profile.member_status != 'ACTIVE':
                raise ValidationError("Member profile is not active.")
            if user_profile.user and user_profile.user.status != 'ACTIVE':
                raise ValidationError("User account is not active.")

            organization = (
                occurrence.class_template.category.organization
                if (occurrence.class_template and occurrence.class_template.category and occurrence.class_template.category.organization)
                else (occurrence.class_template.organization if (occurrence.class_template and occurrence.class_template.organization) else (occurrence.branch.organization if occurrence.branch else None))
            )
            branch = occurrence.branch

            # Lock occurrence to serialize concurrent booking and capacity allocation
            occurrence = ClassOccurrence.objects.using(alias).select_for_update().get(id=occurrence.id)

            # Validate occurrence lifecycle and class start/end boundaries
            if occurrence.status in ('CANCELLED', 'DEACTIVATED'):
                raise ValidationError(f"Cannot book a class occurrence that is {occurrence.status.lower()}.")

            now = timezone.now()
            effective_end_at = occurrence.end_at
            if not effective_end_at and occurrence.start_at:
                duration = occurrence.class_template.default_duration_minutes if occurrence.class_template else 50
                effective_end_at = occurrence.start_at + timedelta(minutes=duration)

            is_staff_override = bool(
                (created_by_user and (getattr(created_by_user, 'is_staff', False) or getattr(created_by_user, 'is_superuser', False)))
                or booking_source in ('ADMIN', 'FRONT_DESK', 'SALES_REP', 'TRAINER')
            )

            if not is_staff_override:
                if occurrence.status == 'COMPLETED':
                    raise ValidationError("Cannot book a class occurrence that is completed.")
                if effective_end_at and effective_end_at <= now:
                    raise ValidationError("Cannot book a class occurrence that has already ended.")
                if occurrence.start_at and (occurrence.start_at + timedelta(minutes=BOOKING_GRACE_AFTER_START_MIN)) <= now:
                    raise ValidationError("Cannot book a class occurrence that has already started.")

            # 2. Prevent duplicate active booking (guest passes allow a member to bring a distinct guest)
            if booking_type == 'GUEST':
                if not guest_name or not str(guest_name).strip():
                    raise ValidationError("Guest name is required for a guest pass booking.", code="GUEST_NAME_REQUIRED")
                if guest_phone:
                    dup_guest = Booking.objects.using(alias).filter(
                        user_profile=user_profile,
                        occurrence=occurrence,
                        is_guest_pass=True,
                        guest_phone=str(guest_phone).strip(),
                        status__in=['RESERVED', 'WAITLISTED', 'CONFIRMED'],
                    ).first()
                    if dup_guest:
                        raise ValidationError(
                            f"Guest with phone '{guest_phone}' already has an active booking ({dup_guest.booking_number}) for this class.",
                            code="DUPLICATE_GUEST_BOOKING",
                        )
            else:
                existing = Booking.objects.using(alias).filter(
                    user_profile=user_profile,
                    occurrence=occurrence,
                    status__in=['RESERVED', 'WAITLISTED', 'CONFIRMED']
                ).first()
                if existing:
                    raise ValidationError(f"User already has an active booking ({existing.booking_number}) for this class occurrence.")

            # 3. Check Attendance / No-Show restrictions via restriction service (staff/admin bypasses restriction)
            if not is_staff_override:
                can_book, restriction_reason = cls.can_member_book(user_profile, organization, occurrence=occurrence, db_alias=alias)
                if not can_book:
                    raise ValidationError(restriction_reason)

            # 4. Resolve Configurable Booking Policy & Hierarchy
            from .services_booking_policy import BookingPolicyService
            effective_bp = BookingPolicyService.get_effective_policy(organization, branch=branch, db_alias=alias)
            booking_policy = cls.resolve_booking_policy(occurrence, db_alias=alias)

            if not is_staff_override:
                now = timezone.now()
                # Check max upcoming bookings dynamically (respects configured UI value, e.g. 10)
                configured_max = effective_bp.get('max_upcoming_bookings')
                if configured_max:
                    max_upcoming = int(configured_max)
                elif booking_policy and booking_policy.max_upcoming_bookings:
                    max_upcoming = int(booking_policy.max_upcoming_bookings)
                else:
                    max_upcoming = 7

                if booking_type != 'GUEST':
                    upcoming_count = Booking.objects.using(alias).filter(
                        user_profile=user_profile,
                        status__in=['CONFIRMED', 'RESERVED', 'BOOKED'],
                        occurrence__start_at__gt=now,
                    ).exclude(is_guest_pass=True).count()
                    if upcoming_count >= max_upcoming:
                        raise ValidationError(f"Maximum upcoming bookings ({max_upcoming}) exceeded.")

                # Check booking window from policy hierarchy if configured
                if booking_policy:
                    diff_minutes = int((occurrence.start_at - now).total_seconds() / 60)
                    if booking_policy.booking_open_minutes_before and diff_minutes > booking_policy.booking_open_minutes_before:
                        raise ValidationError("Booking window has not opened yet for this class occurrence.")
                    if booking_policy.booking_close_minutes_before and diff_minutes < booking_policy.booking_close_minutes_before:
                        raise ValidationError("Booking window has closed for this class occurrence.")

                    # Check trial allowed
                    if booking_type == 'TRIAL':
                        if not booking_policy.allow_trial:
                            raise ValidationError("Trial bookings are not permitted by organization policy.")
                        if booking_policy.max_trial_bookings:
                            # Trial cap is per-program: only count prior trials in the same
                            # program as the class being booked (one Pilates + one Bootcamp, etc.).
                            _prog_id = program_id_for_occurrence(occurrence)
                            trials_used = Booking.objects.using(alias).filter(
                                user_profile=user_profile,
                                booking_type='TRIAL',
                                occurrence__class_template__program_id=_prog_id,
                            ).count()
                            if trials_used >= booking_policy.max_trial_bookings:
                                raise ValidationError(f"Maximum trial bookings ({booking_policy.max_trial_bookings}) exceeded.")

                # Check permitted booking types. TRIAL is governed by its own dedicated gates
                # (allow_trial / max_trial_bookings above, plus trial-capacity and 1-trial checks in
                # the trial view), so it is exempt from this session-type list — otherwise a policy
                # whose allowed_booking_types omits 'TRIAL' silently blocks all free-trial bookings.
                allowed_types = effective_bp.get('allowed_booking_types')
                if allowed_types and booking_type not in ('TRIAL', 'GUEST'):
                    # Normalize types: A member booking an occurrence/class is permitted under 'CLASS' or 'MEMBER'
                    normalized_type = 'CLASS' if booking_type in ['CLASS', 'MEMBER'] else booking_type
                    normalized_allowed = {'CLASS' if t in ['CLASS', 'MEMBER'] else t for t in allowed_types}
                    if normalized_type not in normalized_allowed:
                        raise ValidationError(f"Booking type '{booking_type}' is not permitted by current booking policy.")

                # Check advance booking window limit dynamically from package perk override -> effective_bp -> 14 days
                # using the branch's local timezone so midnight UTC differences never block valid advance dates.
                target_mem_for_window = membership or (cls.resolve_member_booking_membership(user_profile, occurrence, db_alias=alias) if booking_type in ('MEMBER', 'GUEST') else None)
                adv_days_max = cls.get_effective_advance_booking_days(
                    organization=organization,
                    branch=branch,
                    membership=target_mem_for_window,
                    db_alias=alias,
                    effective_bp=effective_bp,
                )
                tz_name = getattr(branch, 'timezone', None) or 'Asia/Kolkata'
                try:
                    import zoneinfo
                    branch_tz = zoneinfo.ZoneInfo(tz_name)
                except Exception:
                    import pytz
                    branch_tz = pytz.timezone(tz_name)
                local_today = now.astimezone(branch_tz).date()
                occ_local_date = (
                    occurrence.start_at.astimezone(branch_tz).date()
                    if occurrence.start_at
                    else occurrence.occurrence_date
                )
                if adv_days_max and occ_local_date:
                    max_allowed_date = local_today + timedelta(days=int(adv_days_max))
                    if occ_local_date > max_allowed_date:
                        raise ValidationError(
                            f"Advance bookings beyond {adv_days_max} days are not permitted.",
                            code="ADVANCE_WINDOW_EXCEEDED",
                        )

            # 5. Member validation & Package Class Access
            units_to_consume = Decimal('1.00')
            ent_type_filter = None
            if booking_type == 'MEMBER':
                occ_date = occurrence.start_at.date() if occurrence.start_at else timezone.now().date()
                if not membership:
                    membership = cls.resolve_member_booking_membership(user_profile, occurrence, db_alias=alias)

                if not membership:
                    raise ValidationError("Active membership required for member class booking.")

                from .services_memberships import MembershipLifecycleService
                MembershipLifecycleService.auto_sync_freeze_status(membership, db_alias=alias)

                from .models_memberships import MembershipFreeze
                matching_freeze = MembershipFreeze.objects.using(alias).filter(
                    membership=membership,
                    status__in=['ACTIVE', 'SCHEDULED'],
                    freeze_from__lte=occ_date,
                    freeze_until__gte=occ_date,
                ).first()
                if matching_freeze:
                    pkg_title = membership.package.name if (membership and membership.package) else "Membership"
                    raise ValidationError(
                        f"Membership '{pkg_title}' is frozen from {matching_freeze.freeze_from} to {matching_freeze.freeze_until}. "
                        "No class bookings allowed under this membership during the freeze window."
                    )

                if membership.status not in ('ACTIVE', 'FROZEN'):
                    raise ValidationError(f"Membership is in '{membership.status}' status (must be ACTIVE).")

                if membership.start_date and membership.start_date > occ_date:
                    raise ValidationError(
                        f"Your '{membership.package.name if membership.package else 'membership'}' pack starts on {membership.start_date} and cannot be used for a class on {occ_date}.",
                        code="MEMBERSHIP_NOT_STARTED"
                    )

                if membership.end_date < occ_date:
                    raise ValidationError(f"Membership expires on {membership.end_date}, before class date {occ_date}.")

                if occurrence.start_at and membership.end_date < occurrence.start_at.date():
                    raise ValidationError(f"Membership expires on {membership.end_date}, before the class date {occurrence.start_at.date()}.")

                from .models_memberships import MembershipFreeze
                if occurrence.start_at and MembershipFreeze.objects.using(alias).filter(
                    membership=membership,
                    status__in=['ACTIVE', 'SCHEDULED'],
                    freeze_from__lte=occurrence.start_at.date(),
                    freeze_until__gte=occurrence.start_at.date()
                ).exists():
                    raise ValidationError("Cannot book class occurring during an active or scheduled membership freeze window.")

                # Gate: Verify PAR-Q completed and digitally signed for this specific membership
                parq_enforced = bool(booking_policy.require_parq if booking_policy else (getattr(membership, 'parq_form_id', None) is not None or getattr(membership, 'parq_form', None) is not None))
                if parq_enforced and getattr(membership, 'parq_status', 'PENDING') != 'COMPLETED':
                    if not membership.parq_form:
                        from .models_crm import IntakeForm
                        org = (
                            getattr(membership.purchase_branch, 'organization', None)
                            or getattr(membership.home_branch, 'organization', None)
                            or getattr(membership.package, 'organization', None)
                        )
                        dyn_form = None
                        if org:
                            if membership.program:
                                dyn_form = IntakeForm.objects.using(alias).filter(
                                    organization=org, assigned_programs=membership.program, form_type='PAR_Q', status='ACTIVE'
                                ).first()
                            if not dyn_form:
                                dyn_form = IntakeForm.objects.using(alias).filter(
                                    organization=org, is_default_for_all_programs=True, form_type='PAR_Q', status='ACTIVE'
                                ).first()
                        if not dyn_form:
                            dyn_form = IntakeForm.objects.using(alias).filter(
                                form_type='PAR_Q', status='ACTIVE', is_default_for_all_programs=True
                            ).first() or IntakeForm.objects.using(alias).filter(
                                form_type='PAR_Q', status='ACTIVE'
                            ).first()
                        if dyn_form:
                            membership.parq_form = dyn_form
                            try:
                                membership.save(update_fields=['parq_form'], using=alias)
                            except Exception:
                                pass
                        else:
                            raise ParqRequiredValidationError(
                                "No active PAR-Q form is configured for this program or organization. Please contact gym administration before booking.",
                                code='PARQ_CONFIG_ERROR',
                                membership=membership,
                                form=None
                            )
                    raise ParqRequiredValidationError(
                        f"A completed and digitally signed PAR-Q is required before booking classes under membership {membership.membership_number}.",
                        code='PARQ_REQUIRED',
                        membership=membership,
                        form=membership.parq_form
                    )

                # Check if membership is Credit-Based (Elite) vs Session-Based
                ent_qs = membership.entitlements.using(alias).filter(status='ACTIVE')
                is_credit_based, credit_ent = cls.get_membership_credit_entitlement(membership, db_alias=alias)

                branch_ok, branch_err = cls.is_membership_branch_permitted(
                    membership,
                    occurrence,
                    db_alias=alias,
                    is_credit_based=is_credit_based,
                )
                if not branch_ok:
                    raise ValidationError(
                        branch_err or f"Your package is not valid at '{occurrence.branch.name}'.",
                        code="BRANCH_NOT_PERMITTED"
                    )

                if is_credit_based:
                    units_to_consume = cls.get_occurrence_required_credits(occurrence)
                    ent_type_filter = 'CREDIT_WALLET'
                else:
                    # Validate dedicated pack category match (only Elite has universal cross-category privileges)
                    template = occurrence.class_template
                    occ_program = getattr(template, 'program', None) if template else None
                    occ_category = getattr(template, 'category', None) or (getattr(occ_program, 'category', None) if occ_program else None)
                    mem_prog = membership.program or (membership.package.program if membership.package else None)
                    mem_category = getattr(mem_prog, 'category', None) if mem_prog else None

                    if mem_category and occ_category and not is_matching_program_category(mem_category, occ_category, mem_prog, occ_program):
                        # Allow if explicit PackageClassAccessRule grants cross-category access
                        access_res = cls.resolve_package_class_access(membership.package_version, occurrence, db_alias=alias)
                        if not access_res.get('allowed', False) or not access_res.get('rule'):
                            raise ValidationError(
                                f"Your '{membership.package.name if membership.package else 'membership'}' pack belongs to '{mem_category.name}' and cannot be used for '{occ_category.name}' classes. Only Elite packages have cross-category booking privileges.",
                                code="CATEGORY_MISMATCH"
                            )

                    # Validate PackageClassAccessRule against member's package_version
                    access_res = cls.resolve_package_class_access(membership.package_version, occurrence, db_alias=alias)
                    if not access_res['allowed']:
                        raise ValidationError(access_res['reason'])

                    units_to_consume = access_res.get('units') or Decimal('1.00')
                    ent_type_filter = access_res.get('entitlement_type')
            elif booking_type == 'GUEST':
                occ_date = occurrence.start_at.date() if occurrence.start_at else timezone.now().date()
                if not membership:
                    active_mems = (
                        Membership.objects.using(alias)
                        .filter(user_profile=user_profile, status='ACTIVE', end_date__gte=occ_date)
                        .filter(models.Q(start_date__lte=occ_date) | models.Q(start_date__isnull=True))
                        .select_related('package_version', 'package', 'program', 'home_branch')
                        .order_by('end_date', '-created_at')
                    )
                    for cand_m in active_mems:
                        if cls.get_membership_effective_perks(cand_m, db_alias=alias).get('guest_passes_per_month', 0) > 0:
                            membership = cand_m
                            break
                    if not membership:
                        membership = active_mems.first()
                if not membership:
                    raise ValidationError("Active membership required to redeem a guest pass.", code="NO_ACTIVE_MEMBERSHIP")

                from .models_govern import OrganizationSettings
                org_settings = OrganizationSettings.objects.using(alias).filter(organization=organization).first() if organization else None
                if org_settings and org_settings.allow_guest_passes is False:
                    raise ValidationError("Guest passes are disabled by studio configuration.", code="GUEST_PASS_DISABLED")

                perks = cls.get_membership_effective_perks(membership, db_alias=alias)
                monthly_limit = int(perks.get('guest_passes_per_month', 0) or 0)
                if monthly_limit <= 0:
                    raise ValidationError("Guest passes are not enabled for your current package.", code="GUEST_PASS_NOT_ENABLED")

                is_credit_based, _ = cls.get_membership_credit_entitlement(membership, db_alias=alias)
                branch_ok, branch_err = cls.is_membership_branch_permitted(
                    membership, occurrence, db_alias=alias, is_credit_based=is_credit_based
                )
                if not branch_ok:
                    raise ValidationError(branch_err or f"Guest pass is not valid at '{occurrence.branch.name}'.", code="BRANCH_NOT_PERMITTED")

                used_this_month = Booking.objects.using(alias).filter(
                    membership=membership,
                    is_guest_pass=True,
                    booked_at__year=now.year,
                    booked_at__month=now.month,
                    status__in=['CONFIRMED', 'RESERVED', 'COMPLETED'],
                ).count()
                if used_this_month >= monthly_limit:
                    raise ValidationError(
                        f"Monthly guest pass allowance ({monthly_limit}) already used for this month.",
                        code="GUEST_PASS_LIMIT_REACHED",
                    )

            # Generate unique booking number
            booking_number = f"BK-{timezone.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"

            # 6. Check Occurrence Capacity dynamically (shared across members and trials)
            enrolled_count = Booking.objects.using(alias).filter(
                occurrence=occurrence,
                status__in=['CONFIRMED', 'RESERVED', 'COMPLETED']
            ).count()
            from .models_crm import TrialBooking
            user_email = user_profile.user.email if (user_profile and user_profile.user) else None
            user_phone = user_profile.user.phone if (user_profile and user_profile.user) else None
            booked_user_emails = set(
                Booking.objects.using(alias).filter(
                    occurrence=occurrence,
                    status__in=['CONFIRMED', 'RESERVED', 'COMPLETED']
                ).values_list('user_profile__user__email', flat=True)
            )
            trial_qs = TrialBooking.objects.using(alias).filter(
                class_occurrence_id=occurrence.id,
                status__in=['BOOKED', 'CONFIRMED', 'ATTENDED']
            )
            if booked_user_emails:
                trial_qs = trial_qs.exclude(lead__email_normalized__in=booked_user_emails)
            if user_email or user_phone:
                trial_qs = trial_qs.exclude(
                    models.Q(lead__email_normalized__iexact=user_email) |
                    (models.Q(lead__phone_normalized=user_phone) if user_phone else models.Q(pk=None))
                )
            trial_enrolled = trial_qs.count()
            total_enrolled = enrolled_count + trial_enrolled
            is_capacity_available = total_enrolled < occurrence.capacity

            effective_trial_cap = (
                occurrence.trial_capacity
                if occurrence.trial_capacity is not None
                else (occurrence.class_template.default_trial_capacity if occurrence.class_template else 0)
            )

            if booking_type == 'TRIAL':
                if effective_trial_cap <= 0:
                    raise ValidationError("Trial bookings are not enabled for this session.")
                existing_trials = Booking.objects.using(alias).filter(
                    occurrence=occurrence,
                    booking_type='TRIAL',
                    status__in=['CONFIRMED', 'RESERVED', 'COMPLETED']
                ).count() + trial_enrolled
                if existing_trials >= effective_trial_cap:
                    is_capacity_available = False

            if is_capacity_available:
                entitlement = None
                if booking_type == 'MEMBER':
                    ent_qs = membership.entitlements.using(alias).filter(status='ACTIVE')
                    credit_ent = ent_qs.filter(entitlement_type='CREDIT_WALLET').first()
                    is_credit_based = bool(credit_ent and (credit_ent.is_unlimited or (credit_ent.remaining_units and credit_ent.remaining_units > 0) or credit_ent.allocated_units))

                    if is_credit_based:
                        if not credit_ent or (not credit_ent.is_unlimited and credit_ent.remaining_units < units_to_consume):
                            avail = credit_ent.remaining_units if credit_ent else Decimal('0.00')
                            raise ValidationError(
                                f"Insufficient credits. This class requires {units_to_consume} credits, but you have {avail} remaining.",
                                code="INSUFFICIENT_CREDITS"
                            )
                        cls_title = occurrence.class_template.name if (occurrence and occurrence.class_template) else "Class"
                        consumption_ledger = MembershipLifecycleService.consume_entitlement(
                            membership=membership,
                            entitlement_type='CREDIT_WALLET',
                            units=units_to_consume,
                            reason_text=f"Elite credit deduction ({units_to_consume} credits for {cls_title})",
                            created_by_user=created_by_user,
                            db_alias=alias,
                        )
                        entitlement = credit_ent
                    else:
                        is_cross_branch = bool(membership.home_branch and occurrence.branch_id != membership.home_branch_id)
                        if is_cross_branch:
                            # Check Central Administration Passport Policy
                            from .models_govern import OrganizationSettings
                            org_settings = OrganizationSettings.objects.using(alias).filter(organization=membership.organization).first()
                            passport_cfg = (org_settings.membership_config or {}).get('passport_config', {}) if org_settings else {}

                            if passport_cfg.get('is_enabled') is False or passport_cfg.get('allow_cross_branch_booking') is False:
                                raise ValidationError("Cross-branch studio access is currently disabled by administration policy.", code="PASSPORT_DISABLED")

                            # NOTE: cross-branch access here is authorized by the member's PASSPORT (CROSS_BRANCH)
                            # entitlement, validated just below. PackageBranchAvailability governs sales/catalog
                            # availability (which branch a package is sold at), NOT passport usage - so it must not
                            # block a passport booking (it was stranding 400+ members whose package enables only
                            # their home branch while granting passport sessions).

                            passport_ent = ent_qs.filter(
                                models.Q(entitlement_type='CROSS_BRANCH_SESSION') | models.Q(entitlement_type='CROSS_BRANCH')
                            ).first()
                            home_ent = ent_qs.filter(entitlement_type='HOME_BRANCH_SESSION').first() or ent_qs.exclude(
                                entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH', 'CREDIT_WALLET']
                            ).first()

                            # Case A: Package never had passport sessions configured
                            if not passport_ent or (not passport_ent.is_unlimited and (passport_ent.allocated_units is None or passport_ent.allocated_units <= 0)):
                                raise ValidationError(
                                    "Your package does not include any passport session. Raise a ticket for purchase.",
                                    code="NO_PASSPORT_INCLUDED"
                                )

                            # Case B: Passport sessions exhausted, check if home sessions remain
                            if not passport_ent.is_unlimited and passport_ent.remaining_units <= 0:
                                home_rem = home_ent.remaining_units if home_ent and not home_ent.is_unlimited else (Decimal('999') if home_ent and home_ent.is_unlimited else Decimal('0'))
                                if home_rem > 0:
                                    raise ValidationError(
                                        "All passport sessions have been consumed. You can purchase additional passport sessions to book at this branch.",
                                        code="PASSPORT_EXHAUSTED_PURCHASE_ALLOWED"
                                    )
                                else:
                                    raise ValidationError(
                                        "No remaining session credits in your active pack. Please renew or purchase a new pack.",
                                        code="ZERO_CREDITS_REMAINING"
                                    )

                            # Case C: Passport sessions available, check home session pool
                            if home_ent and not home_ent.is_unlimited and home_ent.remaining_units <= 0:
                                raise ValidationError(
                                    "No remaining session credits in your active pack. Please renew or purchase a new pack.",
                                    code="ZERO_CREDITS_REMAINING"
                                )

                            # DUAL DEDUCTION: Deduct from passport AND deduct from home pool
                            cls_title = occurrence.class_template.name if (occurrence and occurrence.class_template) else "Class"
                            consumption_ledger = MembershipLifecycleService.consume_entitlement(
                                membership=membership,
                                entitlement_type=passport_ent.entitlement_type,
                                units=units_to_consume,
                                reason_text=f"Passport session reservation ({cls_title} at {occurrence.branch.name})",
                                created_by_user=created_by_user,
                                db_alias=alias,
                            )
                            if home_ent and not home_ent.is_unlimited:
                                MembershipLifecycleService.consume_entitlement(
                                    membership=membership,
                                    entitlement_type=home_ent.entitlement_type,
                                    units=units_to_consume,
                                    reason_text=f"Home session pool reservation for cross-branch booking ({cls_title})",
                                    created_by_user=created_by_user,
                                    db_alias=alias,
                                )
                            entitlement = passport_ent
                        else:
                            # Home branch booking
                            home_ent = ent_qs.filter(
                                models.Q(is_unlimited=True) | models.Q(allocated_units__gt=models.F('consumed_units')),
                                entitlement_type='HOME_BRANCH_SESSION'
                            ).first() or ent_qs.filter(
                                models.Q(is_unlimited=True) | models.Q(allocated_units__gt=models.F('consumed_units'))
                            ).exclude(entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH', 'CREDIT_WALLET']).first()

                            if not home_ent:
                                raise ValidationError(
                                    "No remaining session credits in your active pack. Please renew or purchase a new pack.",
                                    code="ZERO_CREDITS_REMAINING"
                                )

                            cls_title = occurrence.class_template.name if (occurrence and occurrence.class_template) else "Class"
                            consumption_ledger = MembershipLifecycleService.consume_entitlement(
                                membership=membership,
                                entitlement_type=home_ent.entitlement_type,
                                units=units_to_consume,
                                reason_text=f"Class booking reservation ({cls_title})",
                                created_by_user=created_by_user,
                                db_alias=alias,
                            )
                            entitlement = home_ent

                resolved_status = initial_status or ('CONFIRMED' if confirmation_status == 'CONFIRMED' else 'RESERVED')
                booking = Booking.objects.using(alias).create(
                    booking_number=booking_number,
                    user_profile=user_profile,
                    membership=membership,
                    entitlement=entitlement,
                    occurrence=occurrence,
                    branch=branch,
                    booking_type=booking_type,
                    booking_source=booking_source,
                    status=resolved_status,
                    payment_status=payment_status,
                    confirmation_status=confirmation_status,
                    confirmed_at=timezone.now() if confirmation_status == 'CONFIRMED' else None,
                    is_guest_pass=(booking_type == 'GUEST'),
                    guest_name=str(guest_name).strip() if guest_name else None,
                    guest_phone=str(guest_phone).strip() if guest_phone else None,
                    booked_at=timezone.now(),
                    created_by_user=created_by_user,
                )

                if entitlement and 'consumption_ledger' in locals() and consumption_ledger:
                    consumption_ledger.booking_id = booking.id
                    consumption_ledger.save(using=alias, update_fields=['booking_id'])

                BookingStatusHistory.objects.using(alias).create(
                    booking=booking,
                    from_status=None,
                    to_status=resolved_status,
                    reason_code='INITIAL_BOOKING',
                    reason_text=f'{resolved_status} booking created with session entitlement allocation',
                    changed_by_user=created_by_user,
                    changed_at=timezone.now()
                )

                record_business_audit(
                    organization=organization,
                    module='BOOKINGS',
                    action_code='BOOKING_CONFIRMED',
                    entity_type='Booking',
                    entity_id=booking.id,
                    branch=branch,
                    actor_user=created_by_user,
                    source_channel=_BOOKING_SOURCE_TO_AUDIT_CHANNEL.get(booking_source, 'WEB_ADMIN'),
                    metadata={'booking_number': booking_number, 'occurrence_id': str(occurrence.id)},
                    db_alias=alias,
                )

                enqueue_outbox_event(
                    organization=organization,
                    event_type='BOOKING_CONFIRMED',
                    aggregate_type='Booking',
                    aggregate_id=booking.id,
                    payload={'booking_number': booking_number, 'user_id': str(user_profile.id), 'occurrence_id': str(occurrence.id)},
                    db_alias=alias,
                )

                return booking

            else:
                # Capacity is full: evaluate waitlist. WAITLIST CONSUMES ZERO ENTITLEMENT.
                if booking_type == 'GUEST':
                    raise ValidationError("This class session is currently full. Guest passes require an open spot.", code="CLASS_FULL")
                if booking_type == 'TRIAL':
                    raise ValidationError("Trial capacity reached for this session. This trial session is now full. Please select another slot.")

                if booking_policy and booking_policy.allow_waitlist is not None:
                    allow_waitlist = booking_policy.allow_waitlist
                elif occurrence.class_template and occurrence.class_template.allow_waitlist is not None:
                    allow_waitlist = occurrence.class_template.allow_waitlist
                else:
                    allow_waitlist = True

                if booking_policy and booking_policy.waitlist_capacity is not None:
                    waitlist_cap = booking_policy.waitlist_capacity
                elif occurrence.waitlist_capacity is not None:
                    waitlist_cap = occurrence.waitlist_capacity
                elif occurrence.class_template and occurrence.class_template.default_waitlist_capacity is not None:
                    waitlist_cap = occurrence.class_template.default_waitlist_capacity
                else:
                    waitlist_cap = 20

                current_waitlist_count = Booking.objects.using(alias).filter(occurrence=occurrence, status='WAITLISTED').count()
                if not allow_waitlist or current_waitlist_count >= waitlist_cap:
                    raise ValidationError("Class occurrence capacity and waitlist are completely full. No further bookings accepted.")

                next_position = current_waitlist_count + 1

                booking = Booking.objects.using(alias).create(
                    booking_number=booking_number,
                    user_profile=user_profile,
                    membership=membership,
                    entitlement=None,
                    occurrence=occurrence,
                    branch=branch,
                    booking_type=booking_type,
                    booking_source=booking_source,
                    status='WAITLISTED',
                    waitlist_position=next_position,
                    booked_at=timezone.now(),
                    created_by_user=created_by_user,
                )

                BookingStatusHistory.objects.using(alias).create(
                    booking=booking,
                    from_status=None,
                    to_status='WAITLISTED',
                    reason_code='WAITLIST_JOINED',
                    reason_text=f'Joined waitlist at position {next_position}',
                    changed_by_user=created_by_user,
                    changed_at=timezone.now()
                )

                BookingWaitlistEvent.objects.using(alias).create(
                    booking=booking,
                    occurrence=occurrence,
                    event_type='JOINED',
                    new_position=next_position,
                    reason='Class capacity full at booking time',
                    triggered_by_type='USER' if created_by_user else 'SYSTEM',
                    triggered_by_user=created_by_user,
                    created_at=timezone.now()
                )

                return booking

    @classmethod
    def cancel_booking(
        cls,
        booking: Booking,
        cancelled_by_user=None,
        reason_code: str = 'MEMBER_REQUEST',
        reason_text: str = '',
        db_alias: str = None,
    ) -> BookingCancellation:
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        with transaction.atomic(using=alias):
            # Lock booking to prevent concurrent state transitions
            booking = Booking.objects.using(alias).select_for_update().get(id=booking.id)
            if booking.status not in ['CONFIRMED', 'WAITLISTED', 'RESERVED']:
                raise ValidationError(f"Cannot cancel booking in status '{booking.status}'.")

            occurrence = booking.occurrence
            organization = occurrence.class_template.category.organization
            branch = booking.branch
            now = timezone.now()

            diff_minutes = int((occurrence.start_at - now).total_seconds() / 60)
            old_status = booking.status

            # Evaluate cancellation policy and cutoffs via BookingPolicyService
            from .services_booking_policy import BookingPolicyService
            applied_rule = cls.resolve_cancellation_rule(booking, db_alias=alias)

            policy_eval = BookingPolicyService.validate_member_cancellation(booking, cancelled_by_user=cancelled_by_user, db_alias=alias)
            within_cutoff = not policy_eval['is_late']
            session_action = policy_eval['session_action']
            treated_as_no_show = policy_eval['treated_as_no_show']
            # Refund the ACTUAL units this booking consumed on its linked entitlement (with credit-wallet fallback).
            session_units = cls._get_booking_consumed_units(booking, occurrence=occurrence, db_alias=alias)

            # If an explicit BookingCancellationRule exists, it overrides default policy
            if applied_rule:
                if applied_rule.min_minutes_before is not None:
                    within_cutoff = diff_minutes >= applied_rule.min_minutes_before
                session_action = applied_rule.session_action
                if applied_rule.cancellation_type == 'TREATED_AS_NO_SHOW':
                    treated_as_no_show = True

            # If cancelled by admin/system due to class cancellation, always restore member credits without penalty
            if reason_code in ['CLASS_CANCELLED_BY_ADMIN', 'CLASS_DEACTIVATED', 'ADMIN_CLASS_CANCELLED']:
                within_cutoff = True
                treated_as_no_show = False
                session_action = 'RESTORE'

            # If auto-cancelled due to non-payment, never consume membership credits
            if reason_code == 'AUTO_CANCELLED_UNPAID' or getattr(booking, 'payment_status', 'PAID') in ['UNPAID', 'PENDING']:
                session_action = 'NO_ACTION'

            if old_status in ['CONFIRMED', 'RESERVED']:
                # Restore entitlement if configured and was consumed
                if session_action == 'RESTORE' and booking.membership and booking.entitlement:
                    MembershipLifecycleService.reverse_entitlement(
                        membership=booking.membership,
                        entitlement_type=booking.entitlement.entitlement_type,
                        units=session_units,
                        booking_id=booking.id,
                        reason_text=f"Cancellation refund ({reason_code})",
                        created_by_user=cancelled_by_user,
                        db_alias=alias,
                    )
                    # If it was a dual-deducted cross-branch booking, also restore the home session unit!
                    if booking.entitlement.entitlement_type in ['CROSS_BRANCH_SESSION', 'CROSS_BRANCH']:
                        home_ent = booking.membership.entitlements.using(alias).filter(
                            entitlement_type='HOME_BRANCH_SESSION'
                        ).first()
                        if home_ent and not home_ent.is_unlimited:
                            MembershipLifecycleService.reverse_entitlement(
                                membership=booking.membership,
                                entitlement_type=home_ent.entitlement_type,
                                units=session_units,
                                booking_id=booking.id,
                                reason_text=f"Home session pool restoration for cross-branch cancellation ({reason_code})",
                                created_by_user=cancelled_by_user,
                                db_alias=alias,
                            )

            elif old_status == 'WAITLISTED':
                session_action = 'NO_ACTION'
                session_units = Decimal('0.00')

                BookingWaitlistEvent.objects.using(alias).create(
                    booking=booking,
                    occurrence=occurrence,
                    event_type='MANUALLY_CANCELLED',
                    old_position=booking.waitlist_position,
                    reason=reason_text or reason_code,
                    triggered_by_type='USER' if cancelled_by_user else 'SYSTEM',
                    triggered_by_user=cancelled_by_user,
                    created_at=now
                )

                # Re-index subsequent waitlist positions
                subsequent = Booking.objects.using(alias).filter(
                    occurrence=occurrence,
                    status='WAITLISTED',
                    waitlist_position__gt=booking.waitlist_position
                ).order_by('waitlist_position')
                for sub in subsequent:
                    old_p = sub.waitlist_position
                    new_p = old_p - 1
                    sub.waitlist_position = new_p
                    sub.save(using=alias, update_fields=['waitlist_position'])
                    BookingWaitlistEvent.objects.using(alias).create(
                        booking=sub,
                        occurrence=occurrence,
                        event_type='POSITION_CHANGED',
                        old_position=old_p,
                        new_position=new_p,
                        reason='Preceding waitlist member cancelled',
                        triggered_by_type='SYSTEM',
                        created_at=now
                    )

            booking.status = 'CANCELLED'
            booking.cancelled_at = now
            booking.save(using=alias, update_fields=['status', 'cancelled_at', 'updated_at'])

            # Revoke any active AccessPass so a cancelled booking cannot scan at the turnstile
            cancelled_pass_count = AccessPass.objects.using(alias).filter(
                booking=booking,
                status__in=['ACTIVE', 'CONSUMED_ENTERED'],
            ).update(status='CANCELLED', updated_at=now)
            if cancelled_pass_count:
                def _purge_cancelled_pass_from_terminals():
                    from django.conf import settings as _settings
                    from .services_access_control import generate_booking_qr_token, purge_qr_from_branch_terminals
                    token = generate_booking_qr_token(str(booking.id), _settings.SECRET_KEY)
                    purge_qr_from_branch_terminals(token, branch_id=branch.id, db_alias=alias)
                transaction.on_commit(_purge_cancelled_pass_from_terminals, using=alias)

            cancellation_record = BookingCancellation.objects.using(alias).create(
                booking=booking,
                cancelled_by_user=cancelled_by_user,
                reason_code=reason_code,
                reason_text=reason_text,
                minutes_before_class=diff_minutes,
                booking_cancellation_rule=applied_rule,
                treated_as_no_show=treated_as_no_show,
                session_action_applied=session_action,
                session_units_applied=session_units,
                within_cutoff=within_cutoff,
                cancelled_at=now,
                created_at=now
            )

            BookingStatusHistory.objects.using(alias).create(
                booking=booking,
                from_status=old_status,
                to_status='CANCELLED',
                reason_code=reason_code,
                reason_text=reason_text,
                changed_by_user=cancelled_by_user,
                changed_at=now
            )

            record_business_audit(
                organization=organization,
                module='BOOKINGS',
                action_code='BOOKING_CANCELLED',
                entity_type='Booking',
                entity_id=booking.id,
                branch=branch,
                actor_user=cancelled_by_user,
                source_channel=_BOOKING_SOURCE_TO_AUDIT_CHANNEL.get(getattr(booking, 'booking_source', None), 'WEB_ADMIN'),
                metadata={'reason_code': reason_code, 'minutes_before_class': diff_minutes},
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=organization,
                event_type='BOOKING_CANCELLED',
                aggregate_type='Booking',
                aggregate_id=booking.id,
                payload={'booking_id': str(booking.id), 'reason_code': reason_code},
                db_alias=alias,
            )

            # Auto-promote top of waitlist after cancellation is committed in occurrence
            if old_status in ['CONFIRMED', 'RESERVED']:
                cls.auto_promote_from_waitlist(occurrence, db_alias=alias)

            return cancellation_record

    @classmethod
    def auto_promote_from_waitlist(cls, occurrence: ClassOccurrence, db_alias: str = None) -> Booking:
        """
        Safely auto-promotes the next eligible waitlisted member.
        Revalidates: member active, membership active, package access, entitlement availability,
        attendance/no-show restrictions, and occurrence capacity atomically.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        with transaction.atomic(using=alias):
            occurrence = ClassOccurrence.objects.using(alias).select_for_update().get(id=occurrence.id)

            # Policy resolution & promotion cutoff check
            policy = cls.resolve_booking_policy(occurrence, db_alias=alias)
            if policy:
                if not policy.auto_waitlist_promotion:
                    return None
                if policy.waitlist_close_minutes_before:
                    diff_minutes = (occurrence.start_at - timezone.now()).total_seconds() / 60
                    if diff_minutes < policy.waitlist_close_minutes_before:
                        return None

            from .models_crm import TrialBooking
            trial_enrolled = TrialBooking.objects.using(alias).filter(
                class_occurrence_id=occurrence.id,
                status__in=['BOOKED', 'CONFIRMED', 'ATTENDED']
            ).count()
            enrolled_count = Booking.objects.using(alias).filter(
                occurrence=occurrence,
                status__in=['CONFIRMED', 'RESERVED', 'COMPLETED']
            ).count() + trial_enrolled

            if enrolled_count >= occurrence.capacity:
                return None

            candidates = list(Booking.objects.using(alias).select_for_update().filter(
                occurrence=occurrence,
                status='WAITLISTED'
            ).order_by('waitlist_position', 'booked_at'))

            organization = occurrence.class_template.category.organization

            for candidate in candidates:
                cand_prof = candidate.user_profile
                # 1. Revalidate member active
                if cand_prof.member_status != 'ACTIVE' or (cand_prof.user and cand_prof.user.status != 'ACTIVE'):
                    candidate.status = 'CANCELLED'
                    candidate.waitlist_position = None
                    candidate.save(using=alias, update_fields=['status', 'waitlist_position', 'updated_at'])
                    BookingWaitlistEvent.objects.using(alias).create(
                        booking=candidate,
                        occurrence=occurrence,
                        event_type='AUTO_CANCELLED',
                        reason='Member profile or user account is no longer active at promotion time',
                        triggered_by_type='SYSTEM',
                        created_at=timezone.now()
                    )
                    continue

                # 2. Revalidate attendance restriction
                can_book, restriction_reason = cls.can_member_book(cand_prof, organization, occurrence=occurrence, db_alias=alias)
                if not can_book:
                    candidate.status = 'CANCELLED'
                    candidate.waitlist_position = None
                    candidate.save(using=alias, update_fields=['status', 'waitlist_position', 'updated_at'])
                    BookingWaitlistEvent.objects.using(alias).create(
                        booking=candidate,
                        occurrence=occurrence,
                        event_type='AUTO_CANCELLED',
                        reason=f'Promotion blocked by attendance restriction: {restriction_reason}',
                        triggered_by_type='SYSTEM',
                        created_at=timezone.now()
                    )
                    continue

                # 3. Revalidate membership & entitlement if MEMBER booking
                membership = candidate.membership
                entitlement = None
                if candidate.booking_type == 'MEMBER':
                    occ_d = occurrence.start_at.date() if occurrence.start_at else timezone.now().date()
                    if not membership or membership.status != 'ACTIVE' or membership.end_date < occ_d or (membership.start_date and membership.start_date > occ_d):
                        membership = cls.resolve_member_booking_membership(cand_prof, occurrence, db_alias=alias)

                    if not membership:
                        candidate.status = 'CANCELLED'
                        candidate.waitlist_position = None
                        candidate.save(using=alias, update_fields=['status', 'waitlist_position', 'updated_at'])
                        BookingWaitlistEvent.objects.using(alias).create(
                            booking=candidate,
                            occurrence=occurrence,
                            event_type='AUTO_CANCELLED',
                            reason='No active membership found at promotion time',
                            triggered_by_type='SYSTEM',
                            created_at=timezone.now()
                        )
                        continue

                    if occurrence.start_at and membership.end_date < occurrence.start_at.date():
                        candidate.status = 'CANCELLED'
                        candidate.waitlist_position = None
                        candidate.save(using=alias, update_fields=['status', 'waitlist_position', 'updated_at'])
                        BookingWaitlistEvent.objects.using(alias).create(
                            booking=candidate,
                            occurrence=occurrence,
                            event_type='AUTO_CANCELLED',
                            reason=f"Membership expired before class occurrence date ({occurrence.start_at.date()})",
                            triggered_by_type='SYSTEM',
                            created_at=timezone.now()
                        )
                        continue

                    from .models_memberships import MembershipFreeze
                    if occurrence.start_at and MembershipFreeze.objects.using(alias).filter(
                        membership=membership,
                        status__in=['ACTIVE', 'SCHEDULED'],
                        freeze_from__lte=occurrence.start_at.date(),
                        freeze_until__gte=occurrence.start_at.date()
                    ).exists():
                        candidate.status = 'CANCELLED'
                        candidate.waitlist_position = None
                        candidate.save(using=alias, update_fields=['status', 'waitlist_position', 'updated_at'])
                        BookingWaitlistEvent.objects.using(alias).create(
                            booking=candidate,
                            occurrence=occurrence,
                            event_type='AUTO_CANCELLED',
                            reason='Promotion blocked: class occurs during membership freeze window',
                            triggered_by_type='SYSTEM',
                            created_at=timezone.now()
                        )
                        continue

                    # Revalidate PAR-Q requirement at promotion time if required by policy
                    bp = cls.resolve_booking_policy(occurrence, db_alias=alias)
                    parq_enforced = bool(bp.require_parq if bp else (getattr(membership, 'parq_form_id', None) is not None or getattr(membership, 'parq_form', None) is not None))
                    if parq_enforced and getattr(membership, 'parq_status', 'PENDING') != 'COMPLETED':
                        candidate.status = 'CANCELLED'
                        candidate.waitlist_position = None
                        candidate.save(using=alias, update_fields=['status', 'waitlist_position', 'updated_at'])
                        BookingWaitlistEvent.objects.using(alias).create(
                            booking=candidate,
                            occurrence=occurrence,
                            event_type='AUTO_CANCELLED',
                            reason='Promotion blocked: PAR-Q form is pending completion and signature',
                            triggered_by_type='SYSTEM',
                            created_at=timezone.now()
                        )
                        continue

                    ent_qs = membership.entitlements.using(alias).filter(status='ACTIVE')
                    is_credit_based, credit_ent = cls.get_membership_credit_entitlement(membership, db_alias=alias)

                    branch_ok, branch_err = cls.is_membership_branch_permitted(
                        membership,
                        occurrence,
                        db_alias=alias,
                        is_credit_based=is_credit_based,
                    )
                    if not branch_ok:
                        candidate.status = 'CANCELLED'
                        candidate.waitlist_position = None
                        candidate.save(using=alias, update_fields=['status', 'waitlist_position', 'updated_at'])
                        BookingWaitlistEvent.objects.using(alias).create(
                            booking=candidate,
                            occurrence=occurrence,
                            event_type='AUTO_CANCELLED',
                            reason=branch_err or 'Promotion blocked: branch not enabled for membership package',
                            triggered_by_type='SYSTEM',
                            created_at=timezone.now()
                        )
                        continue

                    if is_credit_based:
                        units_to_consume = cls.get_occurrence_required_credits(occurrence)

                        if not credit_ent or (not credit_ent.is_unlimited and credit_ent.remaining_units < units_to_consume):
                            candidate.status = 'CANCELLED'
                            candidate.waitlist_position = None
                            candidate.save(using=alias, update_fields=['status', 'waitlist_position', 'updated_at'])
                            continue

                        MembershipLifecycleService.consume_entitlement(
                            membership=membership,
                            entitlement_type='CREDIT_WALLET',
                            units=units_to_consume,
                            booking_id=candidate.id,
                            reason_text=f"Promoted from waitlist to confirmed ({units_to_consume} credits)",
                            created_by_user=None,
                            db_alias=alias,
                        )
                        entitlement = credit_ent
                    else:
                        # Package class access check for session-based packs
                        access_res = cls.resolve_package_class_access(membership.package_version, occurrence, db_alias=alias)
                        if not access_res['allowed']:
                            candidate.status = 'CANCELLED'
                            candidate.waitlist_position = None
                            candidate.save(using=alias, update_fields=['status', 'waitlist_position', 'updated_at'])
                            BookingWaitlistEvent.objects.using(alias).create(
                                booking=candidate,
                                occurrence=occurrence,
                                event_type='AUTO_CANCELLED',
                                reason=f"Promotion blocked by package class access: {access_res.get('reason')}",
                                triggered_by_type='SYSTEM',
                                created_at=timezone.now()
                            )
                            continue

                        units_to_consume = access_res.get('units') or Decimal('1.00')
                        ent_type_filter = access_res.get('entitlement_type')
                        is_cross_branch = bool(membership.home_branch and occurrence.branch_id != membership.home_branch_id)
                        passport_ent = ent_qs.filter(
                            models.Q(entitlement_type='CROSS_BRANCH_SESSION') | models.Q(entitlement_type='CROSS_BRANCH')
                        ).first()
                        home_ent = ent_qs.filter(entitlement_type='HOME_BRANCH_SESSION').first() or ent_qs.exclude(
                            entitlement_type__in=['CROSS_BRANCH_SESSION', 'CROSS_BRANCH', 'CREDIT_WALLET']
                        ).first()

                        if is_cross_branch:
                            if not passport_ent or (not passport_ent.is_unlimited and passport_ent.remaining_units <= 0):
                                candidate.status = 'CANCELLED'
                                candidate.waitlist_position = None
                                candidate.save(using=alias, update_fields=['status', 'waitlist_position', 'updated_at'])
                                continue
                            if home_ent and not home_ent.is_unlimited and home_ent.remaining_units <= 0:
                                candidate.status = 'CANCELLED'
                                candidate.waitlist_position = None
                                candidate.save(using=alias, update_fields=['status', 'waitlist_position', 'updated_at'])
                                continue

                            MembershipLifecycleService.consume_entitlement(
                                membership=membership,
                                entitlement_type=passport_ent.entitlement_type,
                                units=units_to_consume,
                                booking_id=candidate.id,
                                reason_text="Promoted from waitlist to confirmed (passport)",
                                created_by_user=None,
                                db_alias=alias,
                            )
                            if home_ent and not home_ent.is_unlimited:
                                MembershipLifecycleService.consume_entitlement(
                                    membership=membership,
                                    entitlement_type=home_ent.entitlement_type,
                                    units=units_to_consume,
                                    booking_id=candidate.id,
                                    reason_text="Promoted from waitlist to confirmed (home pool)",
                                    created_by_user=None,
                                    db_alias=alias,
                                )
                            entitlement = passport_ent
                        else:
                            if not home_ent or (not home_ent.is_unlimited and home_ent.remaining_units <= 0):
                                candidate.status = 'CANCELLED'
                                candidate.waitlist_position = None
                                candidate.save(using=alias, update_fields=['status', 'waitlist_position', 'updated_at'])
                                continue

                            MembershipLifecycleService.consume_entitlement(
                                membership=membership,
                                entitlement_type=home_ent.entitlement_type,
                                units=units_to_consume,
                                booking_id=candidate.id,
                                reason_text="Promoted from waitlist to confirmed (sessions)",
                                created_by_user=None,
                                db_alias=alias,
                            )
                            entitlement = home_ent

                # Candidate is verified and eligible! Confirm booking:
                old_position = candidate.waitlist_position
                candidate.status = 'CONFIRMED'
                candidate.waitlist_position = None
                candidate.membership = membership
                candidate.entitlement = entitlement
                candidate.save(using=alias)

                BookingWaitlistEvent.objects.using(alias).create(
                    booking=candidate,
                    occurrence=occurrence,
                    event_type='PROMOTED',
                    old_position=old_position,
                    new_position=None,
                    reason='Auto-promoted from waitlist into open class spot',
                    triggered_by_type='SYSTEM',
                    created_at=timezone.now()
                )

                BookingStatusHistory.objects.using(alias).create(
                    booking=candidate,
                    from_status='WAITLISTED',
                    to_status='CONFIRMED',
                    reason_code='AUTO_PROMOTION',
                    reason_text='Promoted into open slot after seat opened',
                    changed_by_user=None,
                    changed_at=timezone.now()
                )

                # Re-index remaining waitlisted bookings
                remaining = Booking.objects.using(alias).filter(
                    occurrence=occurrence,
                    status='WAITLISTED'
                ).order_by('waitlist_position', 'booked_at')
                for idx, b in enumerate(remaining, start=1):
                    if b.waitlist_position != idx:
                        b.waitlist_position = idx
                        b.save(using=alias, update_fields=['waitlist_position'])

                record_business_audit(
                    organization=organization,
                    module='BOOKINGS',
                    action_code='WAITLIST_PROMOTED',
                    entity_type='Booking',
                    entity_id=candidate.id,
                    branch=candidate.branch,
                    actor_user=None,
                    source_channel='BACKGROUND_WORKER',
                    metadata={'booking_number': candidate.booking_number, 'occurrence_id': str(occurrence.id)},
                    db_alias=alias,
                )

                return candidate

            # Re-index remaining waitlisted if cancellations happened
            remaining = Booking.objects.using(alias).filter(
                occurrence=occurrence,
                status='WAITLISTED'
            ).order_by('waitlist_position', 'booked_at')
            for idx, b in enumerate(remaining, start=1):
                if b.waitlist_position != idx:
                    b.waitlist_position = idx
                    b.save(using=alias, update_fields=['waitlist_position'])

            return None

    @classmethod
    def reschedule_booking(
        cls,
        booking: Booking,
        to_occurrence: ClassOccurrence,
        rescheduled_by_user=None,
        reason_code: str = 'MEMBER_REQUEST',
        reason_text: str = '',
        db_alias: str = None,
    ) -> Booking:
        """
        Atomically reschedules a confirmed/reserved booking to a new class occurrence.
        All-or-nothing: Locks booking, old occurrence, and new occurrence.
        Retains already consumed session entitlement (zero double-consumption).
        Frees old occurrence seat and auto-promotes old occurrence waitlist.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        with transaction.atomic(using=alias):
            # 1. Lock current booking
            booking = Booking.objects.using(alias).select_for_update().get(id=booking.id)
            if booking.status not in ['CONFIRMED', 'RESERVED']:
                raise ValidationError(f"Only confirmed or reserved bookings can be rescheduled. Current status: '{booking.status}'.")

            from_occurrence = booking.occurrence
            if from_occurrence.id == to_occurrence.id:
                raise ValidationError("Cannot reschedule to the exact same class occurrence.")

            # 2. Lock both occurrences deterministically
            occ_ids = sorted([from_occurrence.id, to_occurrence.id])
            locked_occs = {
                o.id: o for o in ClassOccurrence.objects.using(alias).select_for_update().filter(id__in=occ_ids)
            }
            from_occ_locked = locked_occs[from_occurrence.id]
            to_occ_locked = locked_occs[to_occurrence.id]

            # 3. Validate new occurrence
            if to_occ_locked.start_at <= timezone.now():
                raise ValidationError("Cannot reschedule to a past class occurrence.")

            if not from_occ_locked.class_template.allow_reschedule:
                raise ValidationError("Rescheduling is not permitted for this class.")

            if not to_occ_locked.class_template.allow_reschedule:
                raise ValidationError("Rescheduling is not permitted for the target class.")

            is_guest_booking = bool(getattr(booking, 'is_guest_pass', False) or booking.booking_type == 'GUEST')

            # Check duplicate on target occurrence (guest passes may coexist with the member's own seat)
            if is_guest_booking:
                guest_phone_clean = (getattr(booking, 'guest_phone', None) or '').strip()
                if guest_phone_clean:
                    existing_target = Booking.objects.using(alias).filter(
                        user_profile=booking.user_profile,
                        occurrence=to_occ_locked,
                        is_guest_pass=True,
                        guest_phone=guest_phone_clean,
                        status__in=['RESERVED', 'WAITLISTED', 'CONFIRMED'],
                    ).exclude(id=booking.id).first()
                    if existing_target:
                        raise ValidationError(
                            f"Guest with phone '{guest_phone_clean}' already has an active booking ({existing_target.booking_number}) for target class occurrence.",
                            code="DUPLICATE_GUEST_BOOKING",
                        )
            else:
                existing_target = Booking.objects.using(alias).filter(
                    user_profile=booking.user_profile,
                    occurrence=to_occ_locked,
                    status__in=['RESERVED', 'WAITLISTED', 'CONFIRMED'],
                ).exclude(is_guest_pass=True).first()
                if existing_target:
                    raise ValidationError(f"User already has an active booking ({existing_target.booking_number}) for target class occurrence.")

            # Check capacity on target occurrence
            enrolled_target = Booking.objects.using(alias).filter(
                occurrence=to_occ_locked,
                status__in=['CONFIRMED', 'RESERVED', 'COMPLETED']
            ).count()
            if enrolled_target >= to_occ_locked.capacity:
                raise ValidationError("Target class occurrence capacity is full; cannot reschedule to a full class.")

            # 4. Check policy max_reschedules and cutoffs via BookingPolicyService
            from .services_booking_policy import BookingPolicyService
            BookingPolicyService.validate_member_reschedule(booking, to_occ_locked, rescheduled_by_user=rescheduled_by_user, db_alias=alias)

            organization = to_occ_locked.class_template.category.organization
            policy = BookingPolicySet.objects.using(alias).filter(organization=organization, status='ACTIVE').first()
            if policy and policy.max_reschedules:
                prior_reschedules = BookingReschedule.objects.using(alias).filter(booking=booking).count()
                if prior_reschedules >= policy.max_reschedules:
                    raise ValidationError(f"Maximum allowed reschedules ({policy.max_reschedules}) reached for this booking.")

            # 5. Check Package Class Access & Configurable Reschedule Credit Adjustment
            if booking.membership:
                parq_enforced = bool(policy.require_parq if policy else (getattr(booking.membership, 'parq_form_id', None) is not None or getattr(booking.membership, 'parq_form', None) is not None))
                if parq_enforced and getattr(booking.membership, 'parq_status', 'PENDING') != 'COMPLETED':
                    raise ParqRequiredValidationError(
                        f"A completed and digitally signed PAR-Q is required before rescheduling under membership {booking.membership.membership_number}.",
                        code='PARQ_REQUIRED',
                        membership=booking.membership,
                        form=booking.membership.parq_form
                    )

                is_credit_based, credit_ent = cls.get_membership_credit_entitlement(booking.membership, db_alias=alias)
                branch_ok, branch_err = cls.is_membership_branch_permitted(
                    booking.membership,
                    to_occ_locked,
                    db_alias=alias,
                    is_credit_based=is_credit_based,
                )
                if not branch_ok:
                    raise ValidationError(branch_err or f"Your package is not valid at '{to_occ_locked.branch.name}'.", code="BRANCH_NOT_PERMITTED")

                if is_guest_booking:
                    # Complimentary guest passes never deduct/refund wallet credits or require member class-access rules.
                    pass
                elif is_credit_based:
                    effective_bp = BookingPolicyService.get_effective_policy(organization, branch=to_occ_locked.branch, db_alias=alias)
                    diff_mode = str(effective_bp.get('reschedule_credit_diff_mode') or 'ADJUST_DIFFERENCE').strip().upper()
                    old_units = cls._get_booking_consumed_units(booking, occurrence=from_occ_locked, db_alias=alias)
                    new_units = cls.get_occurrence_required_credits(to_occ_locked)

                    if old_units != new_units and credit_ent:
                        if diff_mode == 'BLOCK_MISMATCH':
                            raise ValidationError(
                                f"Rescheduling between classes with different credit costs ({old_units} vs {new_units} credits) is disabled by studio policy.",
                                code="RESCHEDULE_CREDIT_MISMATCH",
                            )
                        elif diff_mode == 'ADJUST_DIFFERENCE':
                            cls_title = to_occ_locked.class_template.name if to_occ_locked.class_template else "Class"
                            if new_units > old_units:
                                extra_units = (new_units - old_units).quantize(Decimal('0.01'))
                                if not credit_ent.is_unlimited and (credit_ent.remaining_units or Decimal('0.00')) < extra_units:
                                    raise ValidationError(
                                        f"Insufficient credits for reschedule. Target class requires {extra_units} extra credits ({new_units} total vs {old_units} paid).",
                                        code="INSUFFICIENT_CREDITS",
                                    )
                                MembershipLifecycleService.consume_entitlement(
                                    membership=booking.membership,
                                    entitlement_type='CREDIT_WALLET',
                                    units=extra_units,
                                    booking_id=booking.id,
                                    reason_text=f"Reschedule credit top-up ({old_units} -> {new_units} for {cls_title})",
                                    created_by_user=rescheduled_by_user,
                                    db_alias=alias,
                                )
                            else:
                                refund_units = (old_units - new_units).quantize(Decimal('0.01'))
                                MembershipLifecycleService.reverse_entitlement(
                                    membership=booking.membership,
                                    entitlement_type='CREDIT_WALLET',
                                    units=refund_units,
                                    booking_id=booking.id,
                                    reason_text=f"Reschedule excess credit refund ({old_units} -> {new_units} for {cls_title})",
                                    created_by_user=rescheduled_by_user,
                                    db_alias=alias,
                                    reason_code='RESCHEDULE_CREDIT_REFUND',
                                )
                else:
                    access_res = cls.resolve_package_class_access(booking.membership.package_version, to_occ_locked, db_alias=alias)
                    if not access_res['allowed']:
                        raise ValidationError(f"Target class is not accessible under current package version: {access_res.get('reason')}")

            # 6. Create BookingReschedule audit
            reschedule_count = BookingReschedule.objects.using(alias).filter(booking=booking).count() + 1
            BookingReschedule.objects.using(alias).create(
                booking=booking,
                from_occurrence=from_occ_locked,
                to_occurrence=to_occ_locked,
                reschedule_number=reschedule_count,
                reason_code=reason_code,
                reason_text=reason_text,
                rescheduled_by_user=rescheduled_by_user,
                rescheduled_at=timezone.now(),
            )

            # 7. Update Booking pointer & branch (entitlement retained without double consumption)
            booking.occurrence = to_occ_locked
            booking.branch = to_occ_locked.branch
            booking.save(using=alias, update_fields=['occurrence', 'branch', 'updated_at'])

            # 7A. Keep existing AccessPass synchronized with rescheduled slot & branch
            existing_pass = AccessPass.objects.using(alias).filter(booking=booking).first()
            if existing_pass and existing_pass.status not in ('CONSUMED_EXITED', 'CANCELLED'):
                from .services_booking_policy import BookingPolicyService as _BPS
                _pol = _BPS.get_effective_policy(organization, branch=to_occ_locked.branch, db_alias=alias)
                _act_mins = int(_pol.get('qr_activation_minutes_before_class', 20) or 20)
                _dur = (
                    to_occ_locked.class_template.default_duration_minutes
                    if (to_occ_locked.class_template and to_occ_locked.class_template.default_duration_minutes)
                    else 50
                )
                _end_at = to_occ_locked.end_at or (to_occ_locked.start_at + timedelta(minutes=_dur))
                existing_pass.branch = to_occ_locked.branch
                existing_pass.valid_from = to_occ_locked.start_at - timedelta(minutes=_act_mins)
                existing_pass.valid_until = _end_at + timedelta(minutes=60)
                if existing_pass.status == 'EXPIRED':
                    existing_pass.status = 'ACTIVE'
                existing_pass.updated_at = timezone.now()
                existing_pass.save(using=alias, update_fields=['branch', 'valid_from', 'valid_until', 'status', 'updated_at'])

                if from_occ_locked.branch_id != to_occ_locked.branch_id:
                    _old_branch_id = from_occ_locked.branch_id
                    def _purge_old_branch_terminals():
                        from django.conf import settings as _settings
                        from .services_access_control import generate_booking_qr_token, purge_qr_from_branch_terminals
                        token = generate_booking_qr_token(str(booking.id), _settings.SECRET_KEY)
                        purge_qr_from_branch_terminals(token, branch_id=_old_branch_id, db_alias=alias)
                    transaction.on_commit(_purge_old_branch_terminals, using=alias)

            # 7B. Sync CRM TrialBooking if this is a trial session
            if booking.booking_type == 'TRIAL':
                from .models_crm import TrialBooking
                tb = TrialBooking.objects.using(alias).filter(
                    class_occurrence_id=from_occ_locked.id
                ).filter(
                    models.Q(user_profile=booking.user_profile) |
                    models.Q(lead__email_normalized__iexact=rescheduled_by_user.email if rescheduled_by_user else '') |
                    (models.Q(lead__phone_normalized=rescheduled_by_user.phone) if rescheduled_by_user and rescheduled_by_user.phone else models.Q(pk=None))
                ).first()
                if not tb:
                    tb = TrialBooking.objects.using(alias).filter(
                        models.Q(user_profile=booking.user_profile) |
                        models.Q(lead__email_normalized__iexact=rescheduled_by_user.email if rescheduled_by_user else '')
                    ).order_by('-created_at').first()
                if tb:
                    tb.class_occurrence_id = to_occ_locked.id
                    tb.scheduled_start = to_occ_locked.start_at
                    tb.scheduled_end = to_occ_locked.end_at
                    tb.branch = to_occ_locked.branch
                    tb.status = 'CONFIRMED'
                    tb.confirmation_status = 'CONFIRMED'
                    tb.save(using=alias, update_fields=['class_occurrence_id', 'scheduled_start', 'scheduled_end', 'branch', 'status', 'confirmation_status', 'updated_at'])

            # 8. Record Status History
            BookingStatusHistory.objects.using(alias).create(
                booking=booking,
                from_status=booking.status,
                to_status=booking.status,
                reason_code=reason_code or 'RESCHEDULED',
                reason_text=f"Rescheduled to {to_occ_locked.class_template.name} ({to_occ_locked.occurrence_date} {to_occ_locked.start_at.strftime('%H:%M')}). {reason_text}".strip(),
                changed_by_user=rescheduled_by_user,
                changed_at=timezone.now()
            )

            record_business_audit(
                organization=organization,
                module='BOOKINGS',
                action_code='BOOKING_RESCHEDULED',
                entity_type='Booking',
                entity_id=booking.id,
                branch=to_occ_locked.branch,
                actor_user=rescheduled_by_user,
                source_channel=_BOOKING_SOURCE_TO_AUDIT_CHANNEL.get(getattr(booking, 'booking_source', None), 'WEB_ADMIN'),
                metadata={
                    'from_occurrence_id': str(from_occ_locked.id),
                    'to_occurrence_id': str(to_occ_locked.id),
                    'reschedule_number': reschedule_count
                },
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=organization,
                event_type='BOOKING_RESCHEDULED',
                aggregate_type='Booking',
                aggregate_id=booking.id,
                payload={'booking_id': str(booking.id), 'to_occurrence_id': str(to_occ_locked.id)},
                db_alias=alias,
            )

            # 9. Free seat on old occurrence: auto-promote any waitlisted members on old occurrence
            cls.auto_promote_from_waitlist(from_occ_locked, db_alias=alias)

            return booking

    @classmethod
    def record_attendance(
        cls,
        booking: Booking,
        status: str = 'PRESENT',
        check_in_method: str = 'QR',
        marked_by_user=None,
        latitude=None,
        longitude=None,
        accuracy=None,
        distance_meters=None,
        face_verified: bool = False,
        liveness_score=None,
        liveness_method: str = '',
        selfie_image: str = '',
        challenges_passed=None,
        db_alias: str = None,
    ) -> AttendanceRecord:
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        with transaction.atomic(using=alias):
            user_profile = booking.user_profile
            branch = booking.branch
            occurrence = booking.occurrence
            now = timezone.now()
            organization = occurrence.class_template.category.organization

            # Geofence distance calculation & validation
            computed_distance = distance_meters
            if computed_distance is None and latitude is not None and longitude is not None and branch.latitude is not None and branch.longitude is not None:
                import math
                try:
                    R = 6371000  # Earth radius in meters
                    phi1 = math.radians(float(branch.latitude))
                    phi2 = math.radians(float(latitude))
                    delta_phi = math.radians(float(latitude) - float(branch.latitude))
                    delta_lambda = math.radians(float(longitude) - float(branch.longitude))
                    a = math.sin(delta_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
                    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
                    computed_distance = round(R * c, 1)
                except Exception:
                    computed_distance = None

            is_within_geofence = True
            if computed_distance is not None and branch.geofence_radius_meters:
                if computed_distance > branch.geofence_radius_meters:
                    is_within_geofence = False
                    if branch.geofence_enforcement == 'STRICT':
                        raise ValidationError(
                            f"Geofence validation failed: You are {int(computed_distance)}m away from {branch.name}. "
                            f"Attendance check-in is restricted to within {branch.geofence_radius_meters}m."
                        )

            record = AttendanceRecord.objects.using(alias).filter(booking=booking).first()
            if not record:
                record = AttendanceRecord.objects.using(alias).create(
                    booking=booking,
                    user_profile=user_profile,
                    branch=branch,
                    occurrence=occurrence,
                    status=status,
                    check_in_status='SUCCESSFUL' if status in ['PRESENT', 'LATE'] else 'FAILED',
                    check_in_method=check_in_method,
                    check_in_at=now if status in ['PRESENT', 'LATE'] else None,
                    marked_by_user=marked_by_user,
                    trainer_latitude=latitude,
                    trainer_longitude=longitude,
                    trainer_accuracy_meters=accuracy,
                    is_within_geofence=is_within_geofence,
                    geofence_distance_meters=computed_distance,
                    face_verified=face_verified,
                    liveness_score=liveness_score,
                    liveness_method=liveness_method or ('FACE_LIVENESS' if face_verified else ''),
                    trainer_selfie_url=selfie_image or '',
                    liveness_challenges_passed=challenges_passed or [],
                )
            else:
                record.status = status
                record.check_in_status = 'SUCCESSFUL' if status in ['PRESENT', 'LATE'] else 'FAILED'
                record.check_in_method = check_in_method
                if status in ['PRESENT', 'LATE']:
                    record.check_in_at = now
                record.marked_by_user = marked_by_user
                if latitude is not None:
                    record.trainer_latitude = latitude
                if longitude is not None:
                    record.trainer_longitude = longitude
                if accuracy is not None:
                    record.trainer_accuracy_meters = accuracy
                record.is_within_geofence = is_within_geofence
                if computed_distance is not None:
                    record.geofence_distance_meters = computed_distance
                if face_verified:
                    record.face_verified = True
                if liveness_score is not None:
                    record.liveness_score = liveness_score
                if liveness_method:
                    record.liveness_method = liveness_method
                if selfie_image:
                    record.trainer_selfie_url = selfie_image
                if challenges_passed:
                    record.liveness_challenges_passed = challenges_passed
                record.save(using=alias)

            # Update booking lifecycle
            old_booking_status = booking.status
            if status in ['PRESENT', 'LATE']:
                booking.status = 'COMPLETED'
                booking.completed_at = now
                booking.save(using=alias, update_fields=['status', 'completed_at', 'updated_at'])

                # Reconcile entitlement session consumption if not already debited
                if booking.membership:
                    from .models_memberships import MembershipEntitlementLedger
                    has_consumption = MembershipEntitlementLedger.objects.using(alias).filter(
                        booking_id=booking.id,
                        transaction_type='CONSUMPTION'
                    ).exists()
                    if not has_consumption:
                        ent = booking.entitlement or MembershipEntitlement.objects.using(alias).filter(
                            membership=booking.membership,
                            status='ACTIVE'
                        ).first()
                        if ent:
                            try:
                                cls_name = occurrence.class_template.name if (occurrence and occurrence.class_template) else "Class"
                                deduct_units = (
                                    cls.get_occurrence_required_credits(occurrence)
                                    if ent.entitlement_type == 'CREDIT_WALLET'
                                    else Decimal('1.00')
                                )
                                ledger = MembershipLifecycleService.consume_entitlement(
                                    membership=booking.membership,
                                    entitlement_type=ent.entitlement_type,
                                    units=deduct_units,
                                    booking_id=booking.id,
                                    reason_text=f"Class attendance deduction ({cls_name})",
                                    created_by_user=marked_by_user,
                                    db_alias=alias,
                                )
                                if not booking.entitlement:
                                    booking.entitlement = ent
                                    booking.save(using=alias, update_fields=['entitlement', 'updated_at'])
                            except Exception as e:
                                logger.warning(f"Failed to reconcile attendance entitlement consumption: {e}")

                # Handle attendance policy & state reset
                policy = AttendancePolicySet.objects.using(alias).filter(organization=organization, status='ACTIVE').first()
                if policy:
                    member_state = MemberAttendanceState.objects.using(alias).filter(
                        user_profile=user_profile,
                        attendance_policy_set=policy
                    ).first()
                    if member_state:
                        if policy.reset_on_successful_attendance:
                            member_state.consecutive_no_show_count = 0
                            member_state.booking_mode = 'NORMAL'
                            member_state.current_max_advance_bookings = policy.normal_max_advance_bookings
                            member_state.last_successful_attendance_at = now
                            member_state.save(using=alias)

                            AttendancePolicyEvent.objects.using(alias).create(
                                user_profile=user_profile,
                                booking=booking,
                                attendance_record=record,
                                attendance_policy_set=policy,
                                event_type='SUCCESSFUL_ATTENDANCE',
                                new_booking_mode='NORMAL',
                                reason='Successful attendance completed; restrictions reset',
                                triggered_by_type='SYSTEM',
                                created_at=now
                            )

            elif status == 'NO_SHOW':
                booking.status = 'NO_SHOW'
                booking.save(using=alias, update_fields=['status', 'updated_at'])

                policy = cls.resolve_attendance_policy(occurrence, db_alias=alias)
                if policy:
                    member_state = MemberAttendanceState.objects.using(alias).filter(
                        user_profile=user_profile,
                        attendance_policy_set=policy
                    ).first()
                    if not member_state:
                        member_state = MemberAttendanceState.objects.using(alias).create(
                            user_profile=user_profile,
                            attendance_policy_set=policy,
                            current_max_advance_bookings=policy.normal_max_advance_bookings,
                            booking_mode='NORMAL',
                        )
                    member_state.consecutive_no_show_count += 1
                    member_state.active_no_show_count += 1
                    member_state.last_no_show_at = now

                    # Evaluate AttendancePenaltyRule for entitlement deduction / restoration
                    penalty_rule = AttendancePenaltyRule.objects.using(alias).filter(
                        attendance_policy_set=policy,
                        status='ACTIVE'
                    ).order_by('priority').first()

                    if penalty_rule:
                        if penalty_rule.additional_penalty_units and penalty_rule.additional_penalty_units > 0 and booking.membership and booking.entitlement:
                            MembershipLifecycleService.consume_entitlement(
                                membership=booking.membership,
                                entitlement_type=booking.entitlement.entitlement_type,
                                units=penalty_rule.additional_penalty_units,
                                reason_text=f"No-show policy penalty deduction ({penalty_rule.rule_code})",
                                created_by_user=marked_by_user,
                                db_alias=alias,
                            )
                        if penalty_rule.restore_booked_session and booking.membership and booking.entitlement:
                            restore_units = cls._get_booking_consumed_units(booking, occurrence=occurrence, db_alias=alias)
                            MembershipLifecycleService.reverse_entitlement(
                                membership=booking.membership,
                                entitlement_type=booking.entitlement.entitlement_type,
                                units=restore_units,
                                booking_id=booking.id,
                                reason_text="No-show session restored per policy rule",
                                created_by_user=marked_by_user,
                                db_alias=alias,
                            )

                        AttendancePolicyEvent.objects.using(alias).create(
                            user_profile=user_profile,
                            booking=booking,
                            attendance_record=record,
                            attendance_policy_set=policy,
                            attendance_penalty_rule=penalty_rule,
                            event_type='PENALTY_APPLIED',
                            no_show_sequence=member_state.consecutive_no_show_count,
                            sessions_deducted=penalty_rule.additional_penalty_units or Decimal('0.00'),
                            reason=f"No-show penalty rule '{penalty_rule.rule_code}' applied",
                            triggered_by_type='SYSTEM',
                            created_at=now
                        )

                    # Evaluate restriction threshold
                    if member_state.consecutive_no_show_count >= policy.restriction_threshold:
                        old_mode = member_state.booking_mode
                        member_state.booking_mode = 'SINGLE_BOOKING'
                        member_state.current_max_advance_bookings = policy.restricted_max_advance_bookings
                        member_state.restriction_started_at = now
                        member_state.restriction_reason = f"Exceeded {policy.restriction_threshold} consecutive no-shows"

                        AttendancePolicyEvent.objects.using(alias).create(
                            user_profile=user_profile,
                            booking=booking,
                            attendance_record=record,
                            attendance_policy_set=policy,
                            event_type='RESTRICTION_ACTIVATED',
                            no_show_sequence=member_state.consecutive_no_show_count,
                            old_booking_mode=old_mode,
                            new_booking_mode='SINGLE_BOOKING',
                            reason=member_state.restriction_reason,
                            triggered_by_type='SYSTEM',
                            created_at=now
                        )

                    member_state.save(using=alias)

            BookingStatusHistory.objects.using(alias).create(
                booking=booking,
                from_status=old_booking_status,
                to_status=booking.status,
                reason_code=f'ATTENDANCE_{status}',
                reason_text=f'Attendance recorded as {status} via {check_in_method}',
                changed_by_user=marked_by_user,
                changed_at=now
            )

            # Comprehensive Activity & Audit Log
            try:
                from .audit_engine import UnifiedAuditEngine
                member_user = user_profile.user if user_profile else None
                member_name = f"{user_profile.first_name_snapshot or ''} {user_profile.last_name_snapshot or ''}".strip() or (member_user.email if member_user else 'Member')
                cls_title = occurrence.class_template.name if (occurrence and occurrence.class_template) else "Class"
                UnifiedAuditEngine.record_activity(
                    action_code=f'OPERATIONS.ATTENDANCE_{status}',
                    action_category='OPERATIONS',
                    action_verb='CHECKED_IN' if status == 'PRESENT' else status,
                    module='CLASSES',
                    submodule='ATTENDANCE',
                    entity_type='AttendanceRecord',
                    entity_id=str(record.id),
                    entity_name=f"{cls_title} ({member_name})",
                    actor_user=marked_by_user,
                    actor_type='STAFF' if marked_by_user else 'SYSTEM',
                    branch=branch,
                    organization=organization,
                    before_state={'booking_status': old_booking_status},
                    after_state={'booking_status': booking.status, 'attendance_status': status, 'method': check_in_method},
                    reason=f"Attendance recorded as {status} via {check_in_method}",
                    event_description=f"Attendance recorded as {status} for member {member_name} in '{cls_title}' via {check_in_method}.",
                    metadata={
                        'booking_id': str(booking.id),
                        'occurrence_id': str(occurrence.id) if occurrence else None,
                        'check_in_method': check_in_method,
                    },
                    db_alias=alias,
                )
            except Exception as log_err:
                logger.warning(f"Failed to record attendance audit log: {log_err}")

            return record

    @classmethod
    def log_access_event(
        cls,
        user_profile: Optional[UserProfile] = None,
        branch = None,
        event_type: str = 'ENTRY',
        device_reference: str = None,
        booking: Booking = None,
        trial_booking = None,
        provider_reference: str = None,
        event_id: uuid.UUID = None,
        scanned_at = None,
        direction: str = None,
        reconciliation_status: str = 'NORMAL',
        token_hash: str = None,
        db_alias: str = None,
    ) -> AccessEvent:
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        dir_value = direction or ('EXIT' if event_type == 'EXIT' else 'ENTRY')

        with transaction.atomic(using=alias):
            now = timezone.now()
            scan_time = scanned_at or now

            # 1. Idempotency Check: if event_id is supplied and already recorded, return immediately
            if event_id:
                existing_event = AccessEvent.objects.using(alias).filter(id=event_id).first()
                if existing_event:
                    return existing_event

            # 2. Resolve booking if not explicitly provided
            if not booking and not trial_booking and user_profile:
                today = scan_time.date() if hasattr(scan_time, 'date') else now.date()
                booking = Booking.objects.using(alias).filter(
                    user_profile=user_profile,
                    branch=branch,
                    status='CONFIRMED',
                    occurrence__start_at__date=today
                ).first()

            # 3. Single-Use and Anti-Replay Check for ENTRY
            effective_event_type = event_type
            effective_reconciliation = reconciliation_status

            if dir_value == 'ENTRY' and effective_event_type == 'ENTRY':
                if booking:
                    already_present = AttendanceRecord.objects.using(alias).filter(
                        booking=booking,
                        status__in=['PRESENT', 'LATE', 'LATE_SHOW', 'ATTENDED']
                    ).exists()
                    if already_present:
                        effective_event_type = 'DENIED'
                        effective_reconciliation = 'REPLAY_ATTEMPT'
                elif trial_booking:
                    already_entered = (
                        trial_booking.status == 'ATTENDED'
                        or AccessEvent.objects.using(alias).filter(
                            trial_booking=trial_booking,
                            event_type='ENTRY',
                        ).exists()
                    )
                    if already_entered:
                        effective_event_type = 'DENIED'
                        effective_reconciliation = 'REPLAY_ATTEMPT'

            event_kwargs = {
                'user_profile': user_profile,
                'booking': booking,
                'trial_booking': trial_booking,
                'branch': branch,
                'event_type': effective_event_type,
                'direction': dir_value,
                'reconciliation_status': effective_reconciliation,
                'token_hash': token_hash,
                'device_reference': device_reference,
                'provider_reference': provider_reference,
                'event_at': scan_time,
                'created_at': now,
            }
            if event_id:
                event_kwargs['id'] = event_id

            event = AccessEvent.objects.using(alias).create(**event_kwargs)

            # 4. Handle ENTRY Auto-Attendance
            if dir_value == 'ENTRY' and effective_event_type == 'ENTRY':
                if booking:
                    occ = booking.occurrence
                    start_time = occ.start_at if occ else None
                    end_time = occ.end_at if occ else None

                    att_status = 'PRESENT'
                    if start_time and end_time:
                        from .services_booking_policy import BookingPolicyService
                        org = (
                            (occ.branch.organization if occ and occ.branch else None)
                            or (booking.branch.organization if booking and booking.branch else None)
                            or getattr(user_profile, 'organization', None)
                        )
                        eff_policy = (
                            BookingPolicyService.get_effective_policy(org, branch=occ.branch if occ else None, db_alias=alias)
                            if org else {}
                        )

                        grace_mins = eff_policy.get('qr_scan_grace_period_minutes')
                        if grace_mins is None:
                            booking_policy = cls.resolve_booking_policy(occ, db_alias=alias) if occ else None
                            grace_mins = (
                                booking_policy.late_entry_minutes
                                if (booking_policy and booking_policy.late_entry_minutes is not None)
                                else 15
                            )
                        else:
                            grace_mins = int(grace_mins)

                        grace_threshold = start_time + timedelta(minutes=grace_mins)
                        if scan_time <= grace_threshold:
                            att_status = 'PRESENT'
                        elif scan_time <= end_time:
                            att_status = 'LATE'
                        else:
                            att_status = 'LATE_SHOW'

                    cls.record_attendance(
                        booking=booking,
                        status=att_status,
                        check_in_method='QR' if (token_hash or (provider_reference or '').lower().find('qr') >= 0) else 'ACCESS_DEVICE',
                        db_alias=alias,
                    )
                    # Mark local AccessPass consumed if one exists
                    AccessPass.objects.using(alias).filter(booking=booking, status='ACTIVE').update(
                        status='CONSUMED_ENTERED',
                        consumed_at=scan_time,
                        updated_at=now
                    )
                    # Also sync linked CRM TrialBooking if mobile-claimed trial
                    if booking.booking_type == 'TRIAL' and booking.occurrence_id:
                        try:
                            from .models_crm import TrialBooking
                            from .services_crm import CRMLeadService
                            linked_trial = (
                                TrialBooking.objects.using(alias)
                                .filter(
                                    class_occurrence_id=booking.occurrence_id,
                                    user_profile=booking.user_profile,
                                    status__in=['BOOKED', 'CONFIRMED'],
                                )
                                .exclude(confirmation_status__in=['CANCELLED', 'DECLINED'])
                                .order_by('-created_at')
                                .first()
                            )
                            if linked_trial:
                                CRMLeadService.mark_trial_attended(
                                    trial=linked_trial,
                                    notes="Checked in via turnstile QR pass",
                                    allow_override=True,
                                    skip_window_validation=True,
                                    db_alias=alias,
                                )
                        except Exception as trial_sync_err:
                            logger.warning("Could not mark linked TrialBooking attended for booking %s: %s", booking.id, trial_sync_err)
                elif trial_booking:
                    if trial_booking.status in ('BOOKED', 'CONFIRMED'):
                        from .services_crm import CRMLeadService
                        CRMLeadService.mark_trial_attended(
                            trial=trial_booking,
                            notes="Checked in via turnstile QR pass",
                            allow_override=True,
                            skip_window_validation=True,
                            db_alias=alias,
                        )
                    AccessPass.objects.using(alias).filter(trial_booking=trial_booking, status='ACTIVE').update(
                        status='CONSUMED_ENTERED',
                        consumed_at=scan_time,
                        updated_at=now
                    )

            # 5. Handle EXIT Auto-Checkout
            elif dir_value == 'EXIT' and effective_event_type == 'EXIT':
                if user_profile:
                    att_record = AttendanceRecord.objects.using(alias).filter(
                        user_profile=user_profile,
                        branch=branch,
                        status__in=['PRESENT', 'LATE'],
                        check_out_at__isnull=True,
                    ).order_by('-check_in_at').first()

                    if att_record:
                        att_record.check_out_at = scan_time
                        att_record.attendance_completed = True
                        att_record.completion_verified_at = now
                        att_record.updated_at = now
                        att_record.save(
                            update_fields=['check_out_at', 'attendance_completed', 'completion_verified_at', 'updated_at'],
                            using=alias
                        )

                if booking:
                    AccessPass.objects.using(alias).filter(booking=booking).exclude(status='CONSUMED_EXITED').update(
                        status='CONSUMED_EXITED',
                        updated_at=now
                    )
                if trial_booking:
                    AccessPass.objects.using(alias).filter(trial_booking=trial_booking).exclude(status='CONSUMED_EXITED').update(
                        status='CONSUMED_EXITED',
                        updated_at=now
                    )

            # Turnstile IoT Activity & Audit Log
            try:
                from .audit_engine import UnifiedAuditEngine
                member_user = user_profile.user if user_profile else None
                if user_profile:
                    member_name = f"{user_profile.first_name_snapshot or ''} {user_profile.last_name_snapshot or ''}".strip() or (member_user.email if member_user else 'Member')
                elif trial_booking and getattr(trial_booking, 'lead', None):
                    lead = trial_booking.lead
                    member_name = f"{lead.first_name or ''} {lead.last_name or ''}".strip() or lead.email or lead.phone or 'Trial Guest'
                else:
                    member_name = 'Guest'
                is_denied = effective_event_type == 'DENIED'
                UnifiedAuditEngine.record_activity(
                    action_code='IOT.PUNCH_DENIED' if is_denied else f'IOT.PUNCH_{dir_value}',
                    action_category='ACCESS_CONTROL',
                    action_verb='DENIED' if is_denied else dir_value,
                    module='ACCESS_CONTROL',
                    submodule='TURNSTILE',
                    entity_type='AccessEvent',
                    entity_id=str(event.id),
                    entity_name=f"Turnstile {dir_value} ({member_name})",
                    actor_type='IOT_DEVICE',
                    actor_name=device_reference or 'Turnstile Device',
                    actor_role='Turnstile Reader',
                    branch=branch,
                    result='FAILURE' if is_denied else 'SUCCESS',
                    error_code=effective_reconciliation if is_denied else '',
                    error_message=f"Access denied: {effective_reconciliation}" if is_denied else '',
                    reason=f"Turnstile {dir_value} attempt",
                    event_description=(
                        f"Turnstile device '{device_reference or 'Hardware Reader'}' DENIED {dir_value} entry for member {member_name}. Reason: {effective_reconciliation}."
                        if is_denied else
                        f"Turnstile device '{device_reference or 'Hardware Reader'}' GRANTED {dir_value} punch for member {member_name} at {branch.name if branch else 'Branch'}."
                    ),
                    metadata={
                        'direction': dir_value,
                        'device_reference': device_reference,
                        'provider_reference': provider_reference,
                        'reconciliation_status': effective_reconciliation,
                    },
                    source_channel='TURNSTILE_IOT',
                    db_alias=alias,
                )
            except Exception as log_err:
                logger.warning(f"Failed to record access event audit log: {log_err}")

            return event

    @classmethod
    def reconcile_past_occurrences_attendance(
        cls,
        branch=None,
        target_date=None,
        occurrence_id=None,
        user_profile=None,
        db_alias: str = None,
        include_trials: bool = True,
        sync_legacy: bool = True,
    ) -> dict:
        """
        Automated Attendance Lifecycle & Reconciliation:
        Evaluates past class occurrences where the session has ended (occurrence.end_at <= now).
        Calculates and applies attendance policies, criteria, and discipline rules:
        - If a member checked in: synchronizes booking status to COMPLETED/ATTENDED.
        - If a member NEVER checked in and class has ended:
          * Automatically marks booking as NO_SHOW.
          * Creates AttendanceRecord(status='NO_SHOW', check_in_status='NOT_ATTEMPTED', check_in_method='SYSTEM').
          * Evaluates AttendancePenaltyRule and updates MemberAttendanceState.
          * Applies restrictions (SINGLE_BOOKING) if restriction_threshold reached.
          * Logs AttendancePolicyEvent and BookingStatusHistory.
        - Synchronizes un-attended past TrialBookings to NO_SHOW.
        """
        alias = db_alias or get_current_tenant_db_alias() or 'default'
        now = timezone.now()

        bookings_qs = (
            Booking.objects.using(alias)
            .filter(
                occurrence__end_at__lte=now,
                status__in=['CONFIRMED', 'RESERVED'],
            )
            .select_related(
                'occurrence',
                'occurrence__class_template',
                'occurrence__class_template__category__organization',
                'branch',
                'user_profile',
                'membership',
                'entitlement',
            )
        )

        if branch:
            if isinstance(branch, (str, uuid.UUID)):
                bookings_qs = bookings_qs.filter(branch_id=branch)
            else:
                bookings_qs = bookings_qs.filter(branch=branch)

        if occurrence_id:
            bookings_qs = bookings_qs.filter(occurrence_id=occurrence_id)

        if user_profile:
            bookings_qs = bookings_qs.filter(user_profile=user_profile)

        if target_date:
            bookings_qs = bookings_qs.filter(occurrence__occurrence_date=target_date)

        reconciled_no_show = 0
        reconciled_attended = 0
        _synced_member_uids = set()  # no-show: refresh each member's legacy check-ins at most once per run

        for b in list(bookings_qs):
            occ = b.occurrence
            if not occ or not occ.end_at:
                continue

            policy = cls.resolve_attendance_policy(occ, db_alias=alias)
            grace_mins = policy.no_show_mark_after_minutes if policy else 0
            cutoff_time = occ.end_at + timedelta(minutes=grace_mins)

            if now < cutoff_time:
                continue

            # Check if an attendance record exists
            att = AttendanceRecord.objects.using(alias).filter(booking=b).first()
            if att and att.check_in_status == 'SUCCESSFUL':
                if b.status != 'COMPLETED':
                    b.status = 'COMPLETED'
                    b.completed_at = att.check_in_at or now
                    b.save(using=alias, update_fields=['status', 'completed_at', 'updated_at'])
                reconciled_attended += 1
            else:
                # SYNC-BEFORE-NO-SHOW: the member may have physically checked in (legacy
                # 'attended' flag) while their check-in has not yet synced into reos. Pull their
                # legacy check-ins (at most once per member per run) and re-check, so a member
                # who actually attended is never falsely marked NO_SHOW. Falls back to NO_SHOW on
                # any sync failure (no worse than before).
                try:
                    _ref = (getattr(b.user_profile, 'legacy_reference', None) or '') if sync_legacy else ''
                    if _ref.startswith('user:'):
                        _luid = int(_ref.split(':', 1)[1])
                        if _luid not in _synced_member_uids:
                            _synced_member_uids.add(_luid)
                            from .services_legacy_live_sync import sync_member_attendance_from_legacy
                            sync_member_attendance_from_legacy(_luid, alias)
                            att = AttendanceRecord.objects.using(alias).filter(booking=b).first()
                except Exception:
                    pass

                if att and att.check_in_status == 'SUCCESSFUL':
                    if b.status != 'COMPLETED':
                        b.status = 'COMPLETED'
                        b.completed_at = att.check_in_at or now
                        b.save(using=alias, update_fields=['status', 'completed_at', 'updated_at'])
                    reconciled_attended += 1
                elif policy is not None:
                    # Only auto-mark NO_SHOW when an ACTIVE attendance policy exists (enforcement
                    # ON). When enforcement is paused (no active policy), we do NOT create a
                    # NO_SHOW: reos-native app bookings currently have no reliable attendance
                    # capture, so blindly marking them absent produces false no-shows (whole
                    # classes marked absent). Leave the booking untouched until enforcement is
                    # re-enabled with working attendance capture.
                    cls.record_attendance(
                        booking=b,
                        status='NO_SHOW',
                        check_in_method='SYSTEM',
                        db_alias=alias,
                    )
                    reconciled_no_show += 1

        if not include_trials:
            return {
                'reconciled_no_show': reconciled_no_show,
                'reconciled_attended': reconciled_attended,
            }

        # Reconcile un-attended past TrialBookings
        from .models_crm import TrialBooking
        from .services_crm import CRMLeadService

        trials_qs = (
            TrialBooking.objects.using(alias)
            .filter(
                scheduled_end__lte=now,
                status__in=['BOOKED', 'CONFIRMED'],
            )
            .select_related('branch', 'lead')
        )
        if branch:
            if isinstance(branch, (str, uuid.UUID)):
                trials_qs = trials_qs.filter(branch_id=branch)
            else:
                trials_qs = trials_qs.filter(branch=branch)

        for t in list(trials_qs):
            try:
                CRMLeadService.mark_trial_no_show(trial=t, actor_user=None, db_alias=alias)
                reconciled_no_show += 1
            except Exception:
                pass

        return {
            'reconciled_no_show': reconciled_no_show,
            'reconciled_attended': reconciled_attended,
        }


BookingAttendanceService = BookingWaitlistAttendanceService
BookingService = BookingWaitlistAttendanceService

