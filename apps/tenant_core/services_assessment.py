"""
apps/tenant_core/services_assessment.py — Core Business Service for Assessment & Transformation Engine.

Key Rules & Capabilities:
1. Gated Access: Only members with an active ASSESSMENT entitlement or package credit can access assessments.
2. Dynamic Catalog Recommendation: Recommends real active programs & packages from the SWEAT database.
3. Realistic Scientific Progression: Delegates metabolic & safety calculations to dedicated sub-services.
4. Manual Admin Approval Gate: Coach/Admin explicitly approves; updates sign-off timestamps and due dates.
"""

import uuid
import logging
from datetime import timedelta
from decimal import Decimal
from typing import Dict, Any, Optional, List
from django.db import transaction, models
from django.utils import timezone
from django.core.exceptions import ValidationError

from .models_assessment import MemberAssessment, AssessmentTestProgression
from .models_catalog import Program, Package, PackageVersion, PackagePrice
from .models_memberships import Membership, MembershipEntitlement
from .models_crm import UserProfile
from .models_org import Organization, Branch
from .models_users import TenantUser
from .services_reliability import record_business_audit
from .services_assessment_screening import evaluate_safety_readiness
from .services_assessment_metrics import calculate_metabolic_nutrition_plan, calculate_bmi
from .services_assessment_capability import evaluate_capability_matrix
from .services_assessment_progress import compare_assessments, approve_progression

logger = logging.getLogger(__name__)


def _get_alias(db_alias=None, obj=None):
    from config.routers import get_tenant_db_alias, set_tenant_db_alias
    if db_alias:
        set_tenant_db_alias(db_alias)
        return db_alias
    tenant_alias = get_tenant_db_alias()
    if tenant_alias:
        return tenant_alias
    if obj and getattr(obj, '_state', None) and getattr(obj._state, 'db', None):
        target = obj._state.db
        set_tenant_db_alias(target)
        return target
    return 'default'


class AssessmentEngineService:
    @classmethod
    def check_member_eligibility(
        cls, user_profile: UserProfile, branch_id: Optional[str] = None, db_alias: Optional[str] = None
    ) -> Dict[str, Any]:
        alias = _get_alias(db_alias, user_profile)
        now = timezone.now()

        entitlements = (
            MembershipEntitlement.objects.using(alias)
            .filter(
                membership__user_profile=user_profile,
                membership__status='ACTIVE',
                status='ACTIVE',
                entitlement_type__in=['ASSESSMENT', 'ASSESSMENT_SESSION'],
            )
            .filter(models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=now))
            .select_related('membership', 'membership__package')
        )
        for ent in entitlements:
            if ent.is_unlimited or (ent.allocated_units and (ent.allocated_units - ent.consumed_units) > 0):
                remaining = None if ent.is_unlimited else float(ent.allocated_units - ent.consumed_units)
                return {
                    'eligible': True,
                    'entitlement_id': str(ent.id),
                    'membership_id': str(ent.membership_id),
                    'package_name': ent.membership.package.name if ent.membership and ent.membership.package else 'Assessment Pack',
                    'remaining_credits': remaining,
                    'is_unlimited': ent.is_unlimited,
                }

        from .services_bookings import BookingWaitlistAttendanceService
        from .models_assessment import MemberAssessment

        active_memberships = (
            Membership.objects.using(alias)
            .filter(user_profile=user_profile, status='ACTIVE', end_date__gte=now.date())
            .filter(models.Q(start_date__lte=now.date()) | models.Q(start_date__isnull=True))
            .select_related('package', 'package_version')
            .order_by('end_date', '-created_at')
        )
        exhausted_reason = None
        for mb in active_memberships:
            perks = BookingWaitlistAttendanceService.get_membership_effective_perks(mb, db_alias=alias)
            if perks.get('include_assessments'):
                limit = perks.get('assessment_credits')
                if limit is None or int(limit) == 0:
                    return {
                        'eligible': True,
                        'entitlement_id': None,
                        'membership_id': str(mb.id),
                        'package_name': mb.package.name if mb.package else 'Elite Membership',
                        'remaining_credits': None,
                        'is_unlimited': True,
                    }
                used_count = MemberAssessment.objects.using(alias).filter(
                    user_profile=user_profile,
                    membership=mb,
                ).exclude(status='CANCELLED').count()
                rem_count = max(0, int(limit) - used_count)
                if rem_count > 0:
                    return {
                        'eligible': True,
                        'entitlement_id': None,
                        'membership_id': str(mb.id),
                        'package_name': mb.package.name if mb.package else 'Elite Membership',
                        'remaining_credits': rem_count,
                        'is_unlimited': False,
                    }
                exhausted_reason = (
                    f"All {int(limit)} included assessment(s) under '{mb.package.name if mb.package else 'your membership'}' have been used."
                )

            pkg_name = (mb.package.name or '').lower()
            if any(term in pkg_name for term in ['transformation', 'vip', 'annual', '365', 'assessment']):
                return {
                    'eligible': True,
                    'entitlement_id': None,
                    'membership_id': str(mb.id),
                    'package_name': mb.package.name,
                    'remaining_credits': 1,
                    'is_unlimited': False,
                }

        if exhausted_reason:
            return {
                'eligible': False,
                'code': 'ASSESSMENT_QUOTA_EXHAUSTED',
                'reason': exhausted_reason,
                'remaining_credits': 0,
            }

        return {
            'eligible': False,
            'reason': 'No active assessment credit found. Please purchase an assessment package.',
            'remaining_credits': 0,
        }

    @classmethod
    def match_system_packages(
        cls,
        organization: Organization,
        branch: Optional[Branch] = None,
        goal: str = 'FAT_LOSS',
        timeline_months: int = 6,
        weekly_frequency: int = 3,
        db_alias: Optional[str] = None,
        preferred_training_style: str = 'PILATES',
        screening_outcome: str = 'CLEARED',
        training_experience: str = 'BEGINNER',
        perceived_barrier: str = '',
        member_confidence_score: Optional[int] = None,
        readiness_stage: str = '',
        capability_matrix: Optional[Dict[str, str]] = None,
        goal_discovery_answers: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .services_assessment_recommendation import (
            build_requirement_profile,
            recommend_packages_for_inputs,
        )

        alias = _get_alias(db_alias, organization)
        profile = build_requirement_profile(
            target_goal=goal,
            preferred_training_style=preferred_training_style,
            weekly_frequency_days=weekly_frequency,
            target_timeline_months=timeline_months,
            training_experience=training_experience,
            perceived_barrier=perceived_barrier,
            member_confidence_score=member_confidence_score,
            readiness_stage=readiness_stage,
            screening_outcome=screening_outcome,
            capability_matrix=capability_matrix,
            goal_discovery_answers=goal_discovery_answers,
        )
        return recommend_packages_for_inputs(
            organization=organization,
            branch=branch,
            profile=profile,
            db_alias=alias,
        )

    @classmethod
    def calculate_metabolic_nutrition_plan(cls, **kwargs) -> Dict[str, Any]:
        return calculate_metabolic_nutrition_plan(**kwargs)

    @classmethod
    def calculate_capability_matrix(cls, tests_payload: Dict[str, Any]) -> Dict[str, str]:
        """
        Section 13 capability matrix.

        Delegates to `services_assessment_capability`, which evaluates all seven domains and
        reports NOT_ASSESSED where no usable data exists. Mobility, cardiovascular and
        functional movement used to be hardcoded here to flattering constants because nothing
        collected them; they are now driven by the battery like every other domain.
        """
        return evaluate_capability_matrix(tests_payload)

    # NOTE: `calculate_computer_vision_metrics` used to live here and returned fixed
    # constants (posture 84.50, shoulder tilt 1.8°, a body-fat figure derived from BMI) that
    # were presented to members as scan results. It has been removed rather than deprecated,
    # so nothing can call it by accident. Real posture geometry now comes from
    # `services_body_scan.BodyScanService`, which measures angles from detected joints and
    # returns nothing at all when a capture is unusable.

    @classmethod
    @transaction.atomic
    def approve_and_dispatch(
        cls,
        assessment: MemberAssessment,
        reviewer_user: TenantUser,
        coach_notes: Optional[str] = None,
        member_acknowledgement_name: Optional[str] = None,
        coach_sign_off_name: Optional[str] = None,
        agreed_first_milestone: Optional[str] = None,
        goal_review_date=None,
        workout_prescription: Optional[str] = None,
        diet_prescription: Optional[str] = None,
        reassessment_interval_weeks: int = 6,
        send_whatsapp: bool = False,
        db_alias: Optional[str] = None,
    ) -> MemberAssessment:
        alias = _get_alias(db_alias, assessment)
        now = timezone.now()

        user_type = getattr(reviewer_user, 'user_type', None)
        is_staff = getattr(reviewer_user, 'is_staff', False)
        if user_type == 'MEMBER' and not is_staff:
            raise ValidationError("Permission Denied: Only coaches or admins can approve assessments.")

        assessment.status = 'APPROVED'
        assessment.reviewed_by_user = reviewer_user
        assessment.reviewed_at = now
        assessment.coach_signed_off_at = now
        assessment.coach_signed_off_by = reviewer_user
        assessment.reassessment_interval_weeks = reassessment_interval_weeks
        assessment.reassessment_due_date = now.date() + timedelta(weeks=reassessment_interval_weeks)

        if assessment.commitment_summary and assessment.commitment_status in ('DRAFT', 'APPROVED'):
            from .services_assessment_commitment import (
                compute_commitment_source_hash,
                resolve_package_entitlements,
            )

            entitlements = resolve_package_entitlements(assessment, db_alias=alias)
            summary = dict(assessment.commitment_summary)
            milestones = dict(summary.get('progress_milestones') or {})
            milestones['reassessment_due_date'] = assessment.reassessment_due_date.isoformat()
            milestones['reassessment_interval_weeks'] = reassessment_interval_weeks
            summary['progress_milestones'] = milestones
            summary['source_hash'] = compute_commitment_source_hash(assessment, entitlements, db_alias=alias)
            assessment.commitment_summary = summary

        if coach_notes:
            assessment.coach_notes = coach_notes.strip()

        # Section 16: typed confirmations, each stamped at the moment of sign-off.
        if coach_sign_off_name:
            assessment.coach_sign_off_name = coach_sign_off_name.strip()[:150]
        if member_acknowledgement_name:
            assessment.member_acknowledgement_name = member_acknowledgement_name.strip()[:150]
            assessment.member_acknowledged_at = now
        if agreed_first_milestone:
            assessment.agreed_first_milestone = agreed_first_milestone.strip()[:255]
        if goal_review_date:
            assessment.goal_review_date = goal_review_date
        if workout_prescription:
            assessment.workout_prescription = workout_prescription.strip()
        if diet_prescription:
            assessment.diet_prescription = diet_prescription.strip()

        phone = assessment.member_phone or (
            assessment.user_profile.user.phone if assessment.user_profile and getattr(assessment.user_profile, 'user', None) else None
        )
        if send_whatsapp and phone:
            try:
                from .communication.whatsapp_gupshup import GupshupWhatsAppAdapter
                adapter = GupshupWhatsAppAdapter(organization=assessment.organization, db_alias=alias)
                msg = f"Hi {assessment.member_name or 'Member'}! Your SWEAT Assessment has been approved! Goal: {assessment.get_target_goal_display()}"
                res = adapter.send_text_message(destination_phone=phone, message_text=msg)
                assessment.whatsapp_dispatch_status = 'SENT' if res.get('success') else 'FAILED'
                assessment.whatsapp_dispatched_at = now
            except Exception as e:
                logger.error("WhatsApp dispatch error: %s", str(e), exc_info=True)
                assessment.whatsapp_dispatch_status = 'FAILED'

        assessment.save(using=alias)

        if assessment.assessment_entitlement:
            ent = assessment.assessment_entitlement
            if not ent.is_unlimited and ent.allocated_units:
                ent.consumed_units = (ent.consumed_units or Decimal('0.00')) + Decimal('1.00')
                if ent.consumed_units >= ent.allocated_units:
                    ent.status = 'EXHAUSTED'
                ent.save(using=alias, update_fields=['consumed_units', 'status', 'updated_at'])

        record_business_audit(
            organization=assessment.organization,
            module='core',
            action_code='ASSESSMENT_APPROVED',
            entity_type='MemberAssessment',
            entity_id=assessment.id,
            actor_user=reviewer_user,
            event_description=f"Approved assessment for {assessment.member_name}",
            after_data={'status': assessment.status, 'reassessment_due_date': assessment.reassessment_due_date.isoformat()},
            db_alias=alias,
        )
        return assessment
