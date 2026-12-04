"""
apps/tenant_core/views_assessment.py — REST API ViewSets & Endpoints for Functional Assessment Module.

Endpoints:
1. GET  /api/v1/mobile/assessment/eligibility/     — Member checks if assessment is eligible
2. POST /api/v1/tenant/assessments/               — Coach starts intake & health screening
3. GET  /api/v1/tenant/assessments/<id>/          — Detail view with all 17-section assessment data
4. PATCH /api/v1/tenant/assessments/<id>/         — Saves vitals, movement tests, and coach notes
5. POST /api/v1/tenant/assessments/<id>/capture/  — Uploads baseline photos (zero fake CV constants)
6. POST /api/v1/tenant/assessments/<id>/approve-and-send/ — Coach approval gate (RBAC enforced)
7. GET  /api/v1/tenant/assessments/<id>/comparison/ — Longitudinal like-for-like comparison
8. POST /api/v1/tenant/assessments/pair/          — Connects Studio TV Display Screen (mirror mode)
9. CRUD /api/v1/tenant/assessment-progressions/   — Exercise progression tracking & approval
"""

import logging
import uuid
from datetime import date
from decimal import Decimal
from typing import Optional

from django.conf import settings as djsettings
from django.db.models import Q
from rest_framework import status, viewsets
from rest_framework.pagination import PageNumberPagination
from rest_framework.decorators import action
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.throttling import SimpleRateThrottle
from django.utils import timezone

from config.routers import get_tenant_db_alias
from .models_assessment import MemberAssessment, AssessmentTestProgression
from .models_org import Organization, Branch
from .models_crm import UserProfile, Lead, LeadSource
from .models_catalog import Package
from .serializers_assessment import (
    MemberAssessmentDetailSerializer, MemberAssessmentWriteSerializer,
    AssessmentApprovalSerializer, AssessmentTestProgressionSerializer,
    ProgressionApprovalSerializer, AssessmentLeadIntakeSerializer,
    TimelineEstimatePreviewSerializer,
    NutritionPlanReviewSerializer, NutritionOnboardingLifecycleSerializer,
)
from .permissions import RequireActiveTenantAndOrg, TenantRBACPermission
from .services_assessment import AssessmentEngineService
from .services_crm import CRMLeadService
from .services_assessment_screening import evaluate_safety_readiness
from .services_assessment_metrics import calculate_metabolic_nutrition_plan
from .services_assessment_progress import compare_assessments, approve_progression


logger = logging.getLogger(__name__)


def _resolve_db_and_org(request):
    alias = get_tenant_db_alias() or 'default'
    return alias, Organization.objects.using(alias).first()


def _image_url(field) -> Optional[str]:
    """Returns a stored image's URL, or None when the field is empty or unreadable."""
    if not field:
        return None
    try:
        return field.url
    except Exception:
        return None


def _derive_age(dob) -> Optional[int]:
    """Whole years between a date of birth and today."""
    if not dob:
        return None
    today = date.today()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def _scan_provider_ready() -> bool:
    """True when the configured body-scan provider can actually run on this server."""
    try:
        from .services_body_scan import get_scan_client
        return bool(get_scan_client().is_configured)
    except Exception:
        logger.warning("Could not determine body scan provider readiness.", exc_info=True)
        return False


class AssessmentEligibilityMobileView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        alias, org = _resolve_db_and_org(request)
        profile = UserProfile.objects.using(alias).filter(user=request.user).first()
        if not profile:
            return Response({'eligible': True, 'reason': 'Assessment unlocked for studio trial.', 'remaining_credits': 1})
        branch_id = request.query_params.get('branch_id')
        return Response(AssessmentEngineService.check_member_eligibility(user_profile=profile, branch_id=branch_id, db_alias=alias))


class AssessmentPagination(PageNumberPagination):
    """Server-side paging for the assessment register."""
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 200


class AssessmentSessionViewSet(viewsets.ModelViewSet):
    # Assessments hold health screening answers, body measurements and photographs, and the
    # register makes them enumerable, so access is tenant-scoped and branch-scoped.
    #
    # NOT yet enforced by TenantRBACPermission: the finer-grained codes below exist in
    # rbac_defaults but are not provisioned to any role in a live tenant — verified against
    # this database, where not even performance.assessments.view is attached to a role.
    # Turning the engine on now would deny every trainer and front-desk user and leave only
    # org admins (who pass via the super-admin bypass) able to run an assessment.
    #
    # Enforcement is behind ASSESSMENT_RBAC_ENFORCED, which defaults to off. A tenant that
    # has not yet had these codes granted would otherwise deny every trainer and front-desk
    # user the moment this deployed, leaving only org admins via the super-admin bypass.
    #
    # To turn it on for a tenant:
    #     python manage.py sync_tenant_catalog --tenant=<slug>
    #     python manage.py provision_assessment_rbac --tenant=<slug>
    # confirm a trainer can still open and save an assessment, then set
    # ASSESSMENT_RBAC_ENFORCED=True.
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        if getattr(self, 'action', None) == 'my_report':
            return [IsAuthenticated()]
        if getattr(djsettings, 'ASSESSMENT_RBAC_ENFORCED', False):
            return [IsAuthenticated(), TenantRBACPermission()]
        return [IsAuthenticated()]
    required_module = 'performance'
    required_submodule = 'assessments'
    action_permission_map = {
        'list': 'performance.assessments.view',
        'retrieve': 'performance.assessments.view',
        'scan_status_view': 'performance.assessments.view',
        'comparison': 'performance.assessments.view',
        'test_library': 'performance.assessments.view',
        'estimate_timeline': 'performance.assessments.view',
        'food_search': 'performance.assessments.view',
        'recommendations': 'performance.assessments.view',
        'transformation_status_view': 'performance.assessments.view',
        'transformation': 'performance.assessments.edit',
        'transformation_review': 'performance.assessments.edit',
        'create': 'performance.assessments.create',
        'register_lead': 'performance.assessments.create',
        'update': 'performance.assessments.edit',
        'partial_update': 'performance.assessments.edit',
        'capture_photos': 'performance.assessments.edit',
        'rescan': 'performance.assessments.edit',
        'generate_nutrition': 'performance.assessments.edit',
        'nutrition_lifecycle': 'performance.assessments.edit',
        'sales_outcome': 'performance.assessments.edit',
        'select_package': 'performance.assessments.edit',
        'generate_commitment': 'performance.assessments.edit',
        'commitment_event': 'performance.assessments.edit',
        'review_nutrition': 'performance.assessments.approve',
        'review_commitment': 'performance.assessments.approve',
        'approve_and_send': 'performance.assessments.approve',
    }
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    serializer_class = MemberAssessmentDetailSerializer
    pagination_class = AssessmentPagination

    # Status groupings the register filters by. `needs_review` is the approval inbox: the
    # queue a coach or admin has to clear, which has no other entry point in the product.
    OPEN_STATUSES = ('DRAFT', 'TESTING')
    REVIEW_STATUSES = ('PENDING_REVIEW',)

    def get_queryset(self):
        return self._filtered_queryset(self.request.query_params)

    def _filtered_queryset(self, params, apply_status_filters: bool = True):
        """
        The register queryset.

        Split out from `get_queryset` so the filter-chip counts can be computed under the
        same visibility rules with the status filters lifted, without mutating the request.
        """
        alias, org = _resolve_db_and_org(self.request)
        qs = MemberAssessment.objects.using(alias).filter(organization=org).select_related(
            'branch', 'user_profile', 'conducted_by_trainer', 'recommended_package',
        )

        user = self.request.user
        if getattr(user, 'user_type', None) == 'MEMBER':
            # A member only ever sees their own approved assessments.
            return qs.filter(user_profile__user=user, status='APPROVED').order_by('-created_at')

        # Branch scope: honour the staff member's permitted branches before any explicit filter.
        try:
            from .views_crm import get_user_effective_branch_ids
            permitted = get_user_effective_branch_ids(user, alias)
            if permitted is not None:
                qs = qs.filter(branch_id__in=list(permitted))
        except Exception:
            logger.warning("Could not resolve permitted branches for the assessment register.", exc_info=True)

        branch_id = (params.get('branch_id') or params.get('branch') or '').strip()
        if branch_id and branch_id.lower() not in ('all', 'any'):
            qs = qs.filter(branch_id=branch_id)

        if apply_status_filters:
            bucket = (params.get('bucket') or '').strip().lower()
            if bucket == 'needs_review':
                qs = qs.filter(status__in=self.REVIEW_STATUSES)
            elif bucket == 'in_progress':
                qs = qs.filter(status__in=self.OPEN_STATUSES)
            elif bucket == 'approved':
                qs = qs.filter(status='APPROVED')

            status_param = (params.get('status') or '').strip().upper()
            if status_param and status_param not in ('ALL', 'ANY'):
                qs = qs.filter(status__in=[v.strip() for v in status_param.split(',') if v.strip()])

        scan_status = (params.get('scan_status') or '').strip().upper()
        if scan_status and scan_status not in ('ALL', 'ANY'):
            qs = qs.filter(scan_status__in=[v.strip() for v in scan_status.split(',') if v.strip()])

        assessment_type = (params.get('assessment_type') or '').strip().upper()
        if assessment_type and assessment_type not in ('ALL', 'ANY'):
            qs = qs.filter(assessment_type=assessment_type)

        trainer_id = (params.get('conducted_by') or params.get('trainer_id') or '').strip()
        if trainer_id:
            qs = qs.filter(conducted_by_trainer_id=trainer_id)

        user_profile_id = (params.get('user_profile_id') or '').strip()
        if user_profile_id:
            qs = qs.filter(user_profile_id=user_profile_id)

        date_from = (params.get('date_from') or params.get('start_date') or '').strip()
        date_to = (params.get('date_to') or params.get('end_date') or '').strip()
        if date_from:
            qs = qs.filter(created_at__date__gte=date_from)
        if date_to:
            qs = qs.filter(created_at__date__lte=date_to)

        search = (params.get('search') or params.get('q') or '').strip()
        if search:
            qs = qs.filter(
                Q(member_name__icontains=search)
                | Q(member_phone__icontains=search)
                | Q(user_profile__first_name_snapshot__icontains=search)
                | Q(user_profile__last_name_snapshot__icontains=search)
                | Q(user_profile__member_number__icontains=search)
            )

        ordering = (params.get('ordering') or '-created_at').strip()
        allowed_ordering = {
            'created_at', '-created_at', 'updated_at', '-updated_at',
            'member_name', '-member_name', 'status', '-status',
        }
        if ordering not in allowed_ordering:
            ordering = '-created_at'

        return qs.order_by(ordering, '-id')

    def list(self, request, *args, **kwargs):
        """
        GET /api/v1/tenant/assessments/

        The assessment register: newest first, paged server-side, with search and filters.
        Rows are deliberately compact — the full seventeen-section payload is only built on
        retrieve, so listing a thousand assessments does not mean a thousand detail builds.
        """
        queryset = self.filter_queryset(self.get_queryset())

        page = self.paginate_queryset(queryset)
        rows = [self._serialize_row(item) for item in (page if page is not None else queryset[:200])]

        if page is None:
            return Response({'count': len(rows), 'results': rows, 'summary': self._register_summary(request)})

        response = self.get_paginated_response(rows)
        if isinstance(response.data, dict):
            response.data['summary'] = self._register_summary(request)
        return response

    def _register_summary(self, request) -> dict:
        """Counts for the register's filter chips, under the same visibility rules."""
        try:
            scoped = self._filtered_queryset(request.query_params, apply_status_filters=False)
            return {
                'total': scoped.count(),
                'in_progress': scoped.filter(status__in=self.OPEN_STATUSES).count(),
                'needs_review': scoped.filter(status__in=self.REVIEW_STATUSES).count(),
                'approved': scoped.filter(status='APPROVED').count(),
                'scan_failed': scoped.filter(scan_status__in=('FAILED', 'PARTIAL')).count(),
            }
        except Exception:
            logger.warning("Assessment register summary failed.", exc_info=True)
            return {}

    def _serialize_row(self, instance: MemberAssessment) -> dict:
        """One register row. Compact by design; `retrieve` returns the whole assessment."""
        from .security_utils import mask_phone_if_restricted

        member_name = instance.member_name
        if not member_name and instance.user_profile:
            member_name = (
                f"{getattr(instance.user_profile, 'first_name_snapshot', '') or ''} "
                f"{getattr(instance.user_profile, 'last_name_snapshot', '') or ''}"
            ).strip()

        trainer = instance.conducted_by_trainer
        trainer_name = None
        if trainer:
            trainer_name = f"{trainer.first_name or ''} {trainer.last_name or ''}".strip() or trainer.email

        captured = sum(1 for f in (
            instance.photo_front, instance.photo_back,
            instance.photo_side_left, instance.photo_side_right or instance.photo_side,
        ) if f)

        return {
            'id': str(instance.id),
            'member_name': member_name or 'Guest',
            'member_phone': mask_phone_if_restricted(getattr(self, 'request', None), instance.member_phone),
            'member_id': str(instance.user_profile_id) if instance.user_profile_id else None,
            'membership_id': str(instance.membership_id) if instance.membership_id else None,
            'lead_id': str(instance.lead_id) if instance.lead_id else None,
            'previous_assessment_id': str(instance.previous_assessment_id) if instance.previous_assessment_id else None,
            'assessment_type': instance.assessment_type,
            'assessment_type_display': instance.get_assessment_type_display(),
            'status': instance.status,
            'status_display': instance.get_status_display(),
            'screening_outcome': instance.screening_outcome,
            'scan_status': instance.scan_status,
            'captures_taken': captured,
            'posture_score': float(instance.posture_score) if instance.posture_score is not None else None,
            'branch': {'id': str(instance.branch_id), 'name': instance.branch.name} if instance.branch_id else None,
            'conducted_by': trainer_name,
            'recommended_package': instance.recommended_package.name if instance.recommended_package else None,
            'reviewed_at': instance.reviewed_at.isoformat() if instance.reviewed_at else None,
            'reassessment_due_date': instance.reassessment_due_date.isoformat() if instance.reassessment_due_date else None,
            'created_at': instance.created_at.isoformat() if instance.created_at else None,
            'updated_at': instance.updated_at.isoformat() if instance.updated_at else None,
        }

    @staticmethod
    def _member_has_completed_initial(alias: str, org, user_profile, exclude_id=None) -> bool:
        """Return True if the member already has an APPROVED first baseline (INITIAL) assessment."""
        if not user_profile:
            return False
        qs = MemberAssessment.objects.using(alias).filter(
            organization=org,
            user_profile=user_profile,
            assessment_type='INITIAL',
            status='APPROVED',
        )
        if exclude_id:
            qs = qs.exclude(id=exclude_id)
        return qs.exists()

    def create(self, request, *args, **kwargs):
        alias, org = _resolve_db_and_org(request)
        write_ser = MemberAssessmentWriteSerializer(data=request.data)
        write_ser.is_valid(raise_exception=True)
        val = write_ser.validated_data

        user_profile = None
        if val.get('user_profile_id'):
            user_profile = UserProfile.objects.using(alias).filter(id=val['user_profile_id']).first()
        elif getattr(request.user, 'user_type', None) == 'MEMBER':
            user_profile = UserProfile.objects.using(alias).filter(user=request.user).first()

        if val.get('assessment_type', 'INITIAL') == 'INITIAL' and self._member_has_completed_initial(alias, org, user_profile):
            return Response(
                {
                    'error': (
                        'This member has already completed their first baseline assessment test. '
                        'Only reassessment or progress check assessments are allowed.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        linked_membership_id = None
        linked_entitlement_id = None
        if user_profile:
            elig = AssessmentEngineService.check_member_eligibility(
                user_profile=user_profile,
                branch_id=str(val['branch_id']) if val.get('branch_id') else None,
                db_alias=alias,
            )
            if elig.get('eligible'):
                linked_membership_id = elig.get('membership_id')
                linked_entitlement_id = elig.get('entitlement_id')
            else:
                caller_is_member = (
                    getattr(request.user, 'user_type', None) == 'MEMBER'
                    and not getattr(request.user, 'is_staff', False)
                )
                if elig.get('code') == 'ASSESSMENT_QUOTA_EXHAUSTED' or caller_is_member:
                    msg = elig.get('reason') or 'No active assessment allowance available.'
                    return Response(
                        {
                            'error': msg,
                            'detail': msg,
                            'code': elig.get('code') or 'ASSESSMENT_NOT_ELIGIBLE',
                            'remaining_credits': elig.get('remaining_credits', 0),
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        user_name = ''
        user_phone = ''
        if user_profile and getattr(user_profile, 'user', None):
            user_name = f"{user_profile.user.first_name} {user_profile.user.last_name}".strip()
            user_phone = user_profile.user.phone or ''
        name = val.get('member_name') or user_name
        phone = val.get('member_phone') or user_phone

        branch = None
        if val.get('branch_id'):
            branch = Branch.objects.using(alias).filter(id=val['branch_id']).first()
        if not branch and user_profile:
            branch = user_profile.preferred_branch
        if not branch:
            branch = Branch.objects.using(alias).filter(organization=org, status='ACTIVE').first()

        prev_assessment = MemberAssessment.objects.using(alias).filter(id=val['previous_assessment_id']).first() if val.get('previous_assessment_id') else None
        lead = Lead.objects.using(alias).filter(id=val['lead_id'], organization=org).first() if val.get('lead_id') else None

        # Safety Gate Evaluation
        health_screening = val.get('health_screening') or {}
        gate_res = evaluate_safety_readiness(health_screening, user_profile)
        initial_status = gate_res['recommended_status'] if not gate_res['cleared_for_testing'] else 'DRAFT'

        # Real Metabolic Calculations
        ht, wt = val.get('measured_height_cm'), val.get('measured_weight_kg')
        goal = val.get('target_goal', 'POSTURE_ALIGNMENT')
        act = val.get('current_activity_level', 'MODERATELY_ACTIVE')
        calc_bmi, rmr, tdee, target_cal, macros = None, None, None, None, {}
        if ht and wt:
            calc_bmi = Decimal(str(round(float(wt) / ((float(ht) / 100.0) ** 2), 1)))
            plan = calculate_metabolic_nutrition_plan(weight_kg=float(wt), height_cm=float(ht), user_profile=user_profile, activity_level=act, goal=goal)
            rmr, tdee, target_cal, macros = plan['rmr_kcal'], plan['tdee_kcal'], plan['daily_calorie_target'], plan['macros']

        func_tests = val.get('functional_tests_payload') or {}
        cap_matrix = AssessmentEngineService.calculate_capability_matrix(func_tests)
        timeline_m = int(val.get('target_timeline_months', 3))
        freq = int(val.get('weekly_frequency_days', 3))
        from .services_assessment_recommendation import (
            _snapshot_from_result,
            check_package_eligibility,
        )

        match_res = AssessmentEngineService.match_system_packages(
            organization=org, branch=branch, goal=goal, timeline_months=timeline_m, weekly_frequency=freq,
            preferred_training_style=val.get('preferred_training_style', 'PILATES'),
            screening_outcome=gate_res.get('screening_outcome', 'CLEARED'),
            training_experience=val.get('training_experience', 'BEGINNER'),
            perceived_barrier=val.get('perceived_barrier', ''),
            member_confidence_score=val.get('member_confidence_score'),
            readiness_stage=val.get('readiness_stage', ''),
            capability_matrix=cap_matrix,
            goal_discovery_answers=val.get('goal_discovery_answers') or {},
            db_alias=alias,
        )
        rec_pkg = match_res.get('recommended_package')
        rec_ver = match_res.get('recommended_package_version')
        rec_reason = match_res.get('recommendation_reason')
        pkg_mode = 'AUTO' if rec_pkg else 'NONE'
        pkg_selected_by = None
        pkg_selected_at = None
        if val.get('package_id'):
            custom_pkg = Package.objects.using(alias).select_related('program').filter(id=val['package_id'], organization=org).first()
            ok, err, custom_ver, custom_ent = check_package_eligibility(
                custom_pkg, organization=org, branch=branch, screening_outcome=gate_res.get('screening_outcome', 'CLEARED'), db_alias=alias
            )
            if not ok:
                return Response({'error': err or 'Selected package is not eligible.'}, status=status.HTTP_400_BAD_REQUEST)
            rec_pkg, rec_ver = custom_pkg, custom_ver
            rec_reason = f"Selected by coach: {(custom_ent or {}).get('package_name') or custom_pkg.name}."
            pkg_mode = 'MANUAL'
            pkg_selected_by = request.user
            pkg_selected_at = timezone.now()

        trainer = request.user if getattr(request.user, 'user_type', None) != 'MEMBER' else None

        # Section 1 demographics. When the coach picked a member from the directory, these
        # come from that profile rather than from the request, because the profile is the
        # authoritative record. Mifflin-St Jeor takes both, so a wrong value here moves the
        # calorie target by hundreds of kilocalories.
        dob = getattr(user_profile, 'date_of_birth', None) if user_profile else None
        if not dob and val.get('member_date_of_birth'):
            dob = val['member_date_of_birth']
        sex = (getattr(user_profile, 'gender', '') if user_profile else '') or val.get('member_sex') or ''
        sex = str(sex).strip().upper()
        if sex in ('F', 'WOMAN'):
            sex = 'FEMALE'
        elif sex in ('M', 'MAN'):
            sex = 'MALE'
        if sex not in ('FEMALE', 'MALE', 'OTHER', 'UNDISCLOSED'):
            sex = ''
        age = _derive_age(dob) if dob else None

        assessment = MemberAssessment.objects.using(alias).create(
            organization=org, branch=branch, user_profile=user_profile, lead=lead,
            membership_id=linked_membership_id, assessment_entitlement_id=linked_entitlement_id,
            previous_assessment=prev_assessment,
            member_date_of_birth=dob or None, member_age_years=age, member_sex=sex,
            member_name=name, member_phone=phone, conducted_by_trainer=trainer, assessment_type=val.get('assessment_type', 'INITIAL'),
            training_experience=val.get('training_experience', 'BEGINNER'), current_activity_level=act,
            preferred_training_style=val.get('preferred_training_style', 'PILATES'), target_goal=goal,
            stated_goal_outcome=val.get('stated_goal_outcome', ''), target_timeline_months=timeline_m,
            target_timeline_weeks=val.get('target_timeline_weeks', timeline_m * 4), weekly_frequency_days=freq,
            perceived_barrier=val.get('perceived_barrier', ''), member_confidence_score=int(val.get('member_confidence_score', 8)),
            user_notes=val.get('user_notes', ''), health_screening=health_screening,
            screening_outcome=val.get('screening_outcome') or gate_res['screening_outcome'],
            screening_coach_notes=val.get('screening_coach_notes', ''), measured_height_cm=ht, measured_weight_kg=wt,
            waist_circumference_cm=val.get('waist_circumference_cm'), resting_heart_rate_bpm=val.get('resting_heart_rate_bpm'),
            resting_blood_pressure=val.get('resting_blood_pressure', ''), calculated_bmi=calc_bmi, bmr_rmr_kcal=rmr,
            tdee_kcal=tdee, daily_calorie_target=target_cal, nutrition_macros=macros, functional_tests_payload=func_tests,
            symptoms_and_safety_events=val.get('symptoms_and_safety_events') or {},
            capability_matrix=cap_matrix,
            recommended_program=rec_pkg.program if rec_pkg else None, recommended_package=rec_pkg,
            recommended_package_version=rec_ver, recommendation_reason=rec_reason,
            alternative_packages_payload=match_res.get('alternatives', []),
            package_recommendation_mode=pkg_mode,
            package_selected_by=pkg_selected_by,
            package_selected_at=pkg_selected_at,
            package_recommendation_snapshot=_snapshot_from_result(match_res),
            consent_body_measurements=val.get('consent_body_measurements', False),
            consent_movement_photos=val.get('consent_movement_photos', False),
            consent_ai_analysis=val.get('consent_ai_analysis', False),
            consent_secondary_use=val.get('consent_secondary_use', False),
            consent_notice_version=val.get('consent_notice_version', 'v1.0'),
            status=initial_status,
        )
        return Response(MemberAssessmentDetailSerializer(assessment, context={'request': request}).data, status=status.HTTP_201_CREATED)

    def register_lead(self, request):
        """
        POST /api/v1/tenant/assessments/register-lead/

        Creates (or deduplicates) a CRM Lead for a walk-in / non-member at assessment intake.
        Does NOT create a Member (UserProfile); conversion to Member happens from the Leads panel.
        """
        if getattr(request.user, 'user_type', None) == 'MEMBER':
            return Response(
                {'error': 'Permission denied. Staff role required to register a lead.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        alias, org = _resolve_db_and_org(request)
        if not org:
            return Response({'error': 'Organization context not resolved.'}, status=status.HTTP_400_BAD_REQUEST)

        ser = AssessmentLeadIntakeSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        val = ser.validated_data

        full_name = (val['full_name'] or '').strip()
        if not full_name:
            return Response({'error': 'Full name is required.'}, status=status.HTTP_400_BAD_REQUEST)
        parts = full_name.split(None, 1)
        first_name = parts[0]
        last_name = parts[1] if len(parts) > 1 else ''

        branch = None
        if val.get('branch_id'):
            branch = Branch.objects.using(alias).filter(id=val['branch_id'], organization=org).first()
        if not branch:
            branch = Branch.objects.using(alias).filter(organization=org, status='ACTIVE').first()

        lead_source = (
            LeadSource.objects.using(alias)
            .filter(organization=org, code__in=['WALK_IN', 'ASSESSMENT'], status='ACTIVE')
            .first()
        )

        extra_fields = {}
        if val.get('gender'):
            extra_fields['gender'] = val['gender']
        if val.get('date_of_birth'):
            extra_fields['date_of_birth'] = val['date_of_birth']
        if val.get('fitness_goal'):
            extra_fields['fitness_goal'] = val['fitness_goal']

        lead = CRMLeadService.create_lead(
            organization=org,
            first_name=first_name,
            last_name=last_name,
            phone=(val['phone'] or '').strip(),
            email=(val.get('email') or '').strip() or None,
            branch=branch,
            lead_source=lead_source,
            actor_user=request.user,
            extra_fields=extra_fields or None,
            attribution_data={'platform': 'Assessment Intake'},
            deduplicate=True,
            db_alias=alias,
        )

        return Response(
            {
                'lead_id': str(lead.id),
                'name': f"{lead.first_name} {lead.last_name}".strip(),
                'phone': lead.phone_normalized or (val['phone'] or '').strip(),
                'email': lead.email_normalized or '',
                'gender': lead.gender or '',
                'date_of_birth': lead.date_of_birth.isoformat() if lead.date_of_birth else None,
                'branch_id': str(lead.branch_id) if lead.branch_id else None,
                'current_status': lead.current_status,
                'converted_user_profile_id': str(lead.converted_user_profile_id) if lead.converted_user_profile_id else None,
            },
            status=status.HTTP_201_CREATED,
        )

    ALLOWED_CLEARANCE_EXTENSIONS = ('.pdf', '.png', '.jpg', '.jpeg', '.webp')
    MAX_CLEARANCE_BYTES = 10 * 1024 * 1024

    def partial_update(self, request, pk=None):
        alias, org = _resolve_db_and_org(request)
        instance = self.get_object()
        prev_status = instance.status
        write_ser = MemberAssessmentWriteSerializer(instance, data=request.data, partial=True)
        write_ser.is_valid(raise_exception=True)
        if write_ser.validated_data.get('assessment_type') == 'INITIAL' and self._member_has_completed_initial(
            alias, org, instance.user_profile, exclude_id=instance.id
        ):
            return Response(
                {
                    'error': (
                        'This member has already completed their first baseline assessment test. '
                        'Only reassessment or progress check assessments are allowed.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        new_outcome = write_ser.validated_data.get('screening_outcome', instance.screening_outcome)
        clearing_halted = (
            prev_status in ('DEFERRED', 'CANCELLED')
            and new_outcome in ('CLEARED', 'PROCEED_WITH_MODIFICATIONS')
        )
        if clearing_halted:
            reason = (
                write_ser.validated_data.get('medical_clearance_reason')
                or instance.medical_clearance_reason
                or ''
            ).strip()
            if not reason:
                return Response(
                    {'error': 'Please provide a reason for clearing or modifying this deferred assessment.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        clearance_doc = request.FILES.get('medical_clearance_document')
        if clearance_doc:
            import os
            ext = os.path.splitext(clearance_doc.name or '')[1].lower()
            if ext not in self.ALLOWED_CLEARANCE_EXTENSIONS:
                return Response(
                    {'error': 'Unsupported file type. Upload a PDF, PNG, JPG, JPEG, or WEBP document.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if getattr(clearance_doc, 'size', 0) > self.MAX_CLEARANCE_BYTES:
                return Response(
                    {'error': 'Medical clearance document must be 10 MB or smaller.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        write_ser.save()

        if clearance_doc:
            instance.medical_clearance_document = clearance_doc

        if clearing_halted:
            instance.status = 'TESTING' if instance.functional_tests_payload else 'DRAFT'
            instance.medical_clearance_updated_by = request.user
            instance.medical_clearance_updated_at = timezone.now()
        elif prev_status not in ('APPROVED', 'REJECTED') and new_outcome in (
            'DEFER_MEDICAL_CLEARANCE',
            'STOPPED_SAFETY_CONCERNS',
        ):
            instance.status = 'DEFERRED' if new_outcome == 'DEFER_MEDICAL_CLEARANCE' else 'CANCELLED'

        if instance.measured_height_cm and instance.measured_weight_kg:
            instance.calculated_bmi = Decimal(str(round(float(instance.measured_weight_kg) / ((float(instance.measured_height_cm) / 100.0) ** 2), 1)))
            plan = calculate_metabolic_nutrition_plan(
                weight_kg=float(instance.measured_weight_kg), height_cm=float(instance.measured_height_cm),
                user_profile=instance.user_profile, activity_level=instance.current_activity_level, goal=instance.target_goal,
            )
            instance.bmr_rmr_kcal, instance.tdee_kcal = plan['rmr_kcal'], plan['tdee_kcal']
            instance.daily_calorie_target, instance.nutrition_macros = plan['daily_calorie_target'], plan['macros']

        if instance.functional_tests_payload:
            instance.capability_matrix = AssessmentEngineService.calculate_capability_matrix(instance.functional_tests_payload)
            if instance.status == 'DRAFT':
                instance.status = 'TESTING'

        # Package selection & recommendation updates (preserve MANUAL coach selection!)
        from .services_assessment_recommendation import (
            _snapshot_from_result,
            recommend_packages_for_assessment,
            select_assessment_package,
        )

        explicit_pkg_id = write_ser.validated_data.get('package_id') if 'package_id' in request.data else None
        if 'package_id' in request.data and explicit_pkg_id:
            instance.save(using=alias)
            try:
                instance = select_assessment_package(
                    instance,
                    actor_user=request.user,
                    mode='MANUAL',
                    package_id=str(explicit_pkg_id),
                    db_alias=alias,
                )
            except ValueError as exc:
                return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            return Response(MemberAssessmentDetailSerializer(instance, context={'request': request}).data)

        if any(
            k in request.data
            for k in (
                'target_goal',
                'target_timeline_months',
                'target_timeline_weeks',
                'weekly_frequency_days',
                'preferred_training_style',
                'goal_discovery_answers',
                'screening_outcome',
            )
        ):
            match_res = recommend_packages_for_assessment(instance, db_alias=alias)
            instance.package_recommendation_snapshot = _snapshot_from_result(match_res)
            instance.alternative_packages_payload = match_res.get('alternatives', [])
            if getattr(instance, 'package_recommendation_mode', 'AUTO') == 'AUTO':
                rec_pkg = match_res.get('recommended_package')
                instance.recommended_package = rec_pkg
                instance.recommended_package_version = match_res.get('recommended_package_version')
                instance.recommendation_reason = match_res.get('recommendation_reason')
                instance.recommended_program = rec_pkg.program if rec_pkg else None
                if not rec_pkg:
                    instance.package_recommendation_mode = 'NONE'

        instance.save(using=alias)
        return Response(MemberAssessmentDetailSerializer(instance, context={'request': request}).data)

    def retrieve(self, request, pk=None):
        instance = self.get_object()
        if getattr(request.user, 'user_type', None) == 'MEMBER':
            from .serializers_assessment import MemberAssessmentPortalReportSerializer
            return Response(MemberAssessmentPortalReportSerializer(instance, context={'request': request}).data)
        return Response(MemberAssessmentDetailSerializer(instance, context={'request': request}).data)

    def my_report(self, request):
        """GET /api/v1/tenant/assessments/my-report/ — member's own approved assessment reports."""
        alias, org = _resolve_db_and_org(request)
        qs = (
            MemberAssessment.objects.using(alias)
            .filter(organization=org, user_profile__user=request.user, status='APPROVED')
            .select_related('branch', 'user_profile', 'conducted_by_trainer', 'recommended_package', 'previous_assessment')
            .order_by('-reviewed_at', '-created_at')
        )
        from .serializers_assessment import MemberAssessmentPortalReportSerializer
        data = MemberAssessmentPortalReportSerializer(qs, many=True, context={'request': request}).data
        return Response({'results': data})

    # Field name on the request -> model attribute. The studio captures four standardised
    # views; `photo_side` stays accepted so older clients keep working, landing on the right
    # profile rather than being silently dropped.
    CAPTURE_FIELDS = {
        'photo_front': 'photo_front',
        'photo_back': 'photo_back',
        'photo_side_left': 'photo_side_left',
        'photo_side_right': 'photo_side_right',
        'photo_side': 'photo_side_right',
    }

    def capture_photos(self, request, pk=None):
        """
        POST /api/v1/tenant/assessments/<id>/capture/

        Stores the four standardised baseline captures (front, back, left profile, right
        profile) and queues the pose analysis. No measurement is produced here: the response
        reports that the scan is queued, and the client polls `/scan/` for the result.
        """
        alias, org = _resolve_db_and_org(request)
        assessment = self.get_object()

        received = []
        for field_name, attr in self.CAPTURE_FIELDS.items():
            uploaded = request.FILES.get(field_name)
            if uploaded:
                setattr(assessment, attr, uploaded)
                if attr not in received:
                    received.append(attr)

        if not received:
            return Response(
                {'error': 'At least one capture is required. Expected any of: photo_front, photo_back, photo_side_left, photo_side_right.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Consent gate. Movement photography and automated analysis are separate, opt-in
        # consents, so a member who declined gets their assessment without a scan rather than
        # having their images analysed anyway.
        consent_param = request.data.get('consent_movement_photos')
        if consent_param is not None:
            assessment.consent_movement_photos = str(consent_param).lower() in ('true', '1', 'yes')
        consent_ai_param = request.data.get('consent_ai_analysis')
        if consent_ai_param is not None:
            assessment.consent_ai_analysis = str(consent_ai_param).lower() in ('true', '1', 'yes')

        # Capture conditions the camera cannot infer, recorded by the coach so a later reader
        # knows how comparable two assessments are.
        conditions = {}
        for key in ('clothing_fit', 'capture_mode', 'lighting', 'footwear', 'camera_distance_m'):
            value = request.data.get(key)
            if value not in (None, ''):
                conditions[key] = value
        if conditions:
            payload = dict(assessment.cv_analysis_payload or {})
            payload['capture_conditions'] = conditions
            assessment.cv_analysis_payload = payload

        scan_requested = bool(assessment.consent_movement_photos and assessment.consent_ai_analysis)
        if not scan_requested:
            assessment.scan_status = 'SKIPPED_NO_CONSENT'
            assessment.scan_error = 'The member did not consent to photographic / AI movement analysis.'
        elif not getattr(djsettings, 'BODY_SCAN_ENABLED', True):
            assessment.scan_status = 'UNAVAILABLE'
            assessment.scan_error = 'Body scanning is switched off on this server.'
        elif not _scan_provider_ready():
            assessment.scan_status = 'UNAVAILABLE'
            assessment.scan_error = (
                'Body scanning is not configured on this server. The captures were stored and no '
                'measurements were produced.'
            )
        else:
            assessment.scan_status = 'QUEUED'
            assessment.scan_error = None
            assessment.scan_started_at = timezone.now()
            assessment.scan_completed_at = None

        if assessment.status == 'DRAFT':
            assessment.status = 'TESTING'

        assessment.save(using=alias)

        queued = False
        if assessment.scan_status == 'QUEUED':
            queued = self._enqueue_scan(request, assessment, alias)

        body = MemberAssessmentDetailSerializer(assessment, context={'request': request}).data
        body['scan'] = self._serialize_scan(assessment)
        body['scan']['queued'] = queued
        body['views_received'] = received
        body['photos'] = self._photo_urls(assessment)
        return Response(body, status=status.HTTP_202_ACCEPTED if queued else status.HTTP_200_OK)

    @staticmethod
    def _photo_urls(assessment) -> dict:
        """The four capture URLs. A view with no image is null, never a stand-in."""
        return {
            'front': _image_url(assessment.photo_front) or assessment.photo_front_url,
            'back': _image_url(assessment.photo_back) or assessment.photo_back_url,
            'left': _image_url(assessment.photo_side_left) or assessment.photo_side_left_url,
            'right': (_image_url(assessment.photo_side_right) or _image_url(assessment.photo_side)
                      or assessment.photo_side_right_url or assessment.photo_side_url),
        }

    def _enqueue_scan(self, request, assessment, alias: str) -> bool:
        """
        Hands the scan to Celery, falling back to running it inline when no broker is
        reachable so a single-process deployment still produces results.
        """
        # The JWT backend puts the tenant on the authenticated user; nothing attaches it to
        # the request object. Reading only request.tenant meant the queue handoff never
        # fired and every scan ran inline inside the web request - tolerable with the local
        # provider, a gateway timeout with a hosted one at ten seconds a view.
        tenant_id = (
            getattr(request.user, '_tenant_id', None)
            or getattr(getattr(request, 'tenant', None), 'id', None)
            or getattr(request, 'tenant_id', None)
        )
        if tenant_id:
            try:
                from .tasks_body_scan import run_assessment_body_scan
                run_assessment_body_scan.delay(tenant_id=str(tenant_id), assessment_id=str(assessment.id))
                return True
            except Exception:
                logger.warning(
                    "Could not queue the body scan for assessment %s; running it inline.",
                    assessment.id, exc_info=True,
                )
        else:
            logger.info(
                "No tenant id on the request for assessment %s; running the body scan inline.",
                assessment.id,
            )

        try:
            from .services_body_scan import BodyScanService, get_scan_client
            assessment.scan_status = 'PROCESSING'
            assessment.save(using=alias, update_fields=['scan_status', 'updated_at'])
            result = BodyScanService.analyse(assessment, client=get_scan_client())
            BodyScanService.apply_to_assessment(assessment, result, db_alias=alias)
        except Exception as exc:
            logger.exception("Inline body scan failed for assessment %s", assessment.id)
            assessment.scan_status = 'FAILED'
            assessment.scan_error = str(exc)[:2000]
            assessment.scan_completed_at = timezone.now()
            assessment.save(using=alias, update_fields=['scan_status', 'scan_error', 'scan_completed_at', 'updated_at'])
        return False

    def transformation(self, request, pk=None):
        """
        POST /api/v1/tenant/assessments/<id>/transformation/

        Builds the milestone previews from the member's own baseline capture.

        Refuses outright without `consent_image_generation`: a simulated image of someone's
        future body is a separate act from analysing their posture. Each rendered milestone
        is verified against the baseline pose and discarded if the subject moved, so a
        rejected milestone is reported rather than shown with a caveat.
        """
        alias, org = _resolve_db_and_org(request)
        assessment = self.get_object()

        from .services_transformation import (
            TransformationError,
            TransformationNotPermitted,
            TransformationPipeline,
            get_renderer,
            is_transformation_stale,
        )

        # Consent is a hard gate, checked up front so the member never waits on a queue for an
        # answer we already have.
        if not getattr(assessment, 'consent_image_generation', False):
            msg = 'The member has not consented to a generated transformation preview.'
            assessment.transformation_status = 'REFUSED_NO_CONSENT'
            assessment.transformation_payload = {'error': msg}
            assessment.save(using=alias, update_fields=[
                'transformation_status', 'transformation_payload', 'updated_at'])
            return Response({'error': msg}, status=status.HTTP_403_FORBIDDEN)

        # Idempotency guard: if a build is already queued or running, return 202 without duplicating it.
        if assessment.transformation_status in ('QUEUED', 'GENERATING', 'PROCESSING'):
            return Response({'status': assessment.transformation_status}, status=status.HTTP_202_ACCEPTED)

        renderer_name = request.data.get('renderer')
        milestone_id = request.data.get('milestone_id')
        milestone_ids = request.data.get('milestone_ids')
        force_rebuild = bool(request.data.get('force', False))
        selected_renderer = get_renderer(renderer_name)

        # Reuse cached approved/reviewed preview when context hash & renderer are unchanged
        existing_payload = dict(assessment.transformation_payload or {})
        if (
            not milestone_id
            and not milestone_ids
            and not force_rebuild
            and assessment.transformation_status in ('APPROVED', 'COMPLETED', 'REVIEW_REQUIRED')
            and existing_payload.get('renderer') == selected_renderer.name
            and not is_transformation_stale(assessment)
        ):
            return Response({
                'status': assessment.transformation_status,
                'cached': True,
                **existing_payload,
            }, status=status.HTTP_200_OK)

        gen_req_id = str(uuid.uuid4())

        # A three-milestone build is ~90s of hosted round-trips; holding the request open that
        # long times the browser out ("preview could not be produced") even though the server
        # succeeds. Mark it in progress and hand off to Celery; the studio polls the GET below.
        tenant_id = (
            getattr(request.user, '_tenant_id', None)
            or getattr(getattr(request, 'tenant', None), 'id', None)
            or getattr(request, 'tenant_id', None)
        )
        if tenant_id:
            try:
                from django.db import transaction
                from .tasks_transformation import run_assessment_transformation
                with transaction.atomic(using=alias):
                    next_payload = dict(existing_payload) if (milestone_id or milestone_ids) else {}
                    next_payload['generation_request_id'] = gen_req_id
                    claimed = (
                        MemberAssessment.objects.using(alias)
                        .filter(pk=assessment.pk)
                        .exclude(transformation_status__in=['QUEUED', 'GENERATING', 'PROCESSING'])
                        .update(transformation_status='QUEUED', transformation_payload=next_payload)
                    )
                if not claimed:
                    return Response({'status': 'QUEUED'}, status=status.HTTP_202_ACCEPTED)
                run_assessment_transformation.delay(
                    tenant_id=str(tenant_id),
                    assessment_id=str(assessment.id),
                    renderer_name=renderer_name,
                    milestone_id=milestone_id,
                    milestone_ids=milestone_ids,
                    generation_request_id=gen_req_id,
                )
                return Response({'status': 'QUEUED', 'generation_request_id': gen_req_id}, status=status.HTTP_202_ACCEPTED)
            except Exception:
                logger.warning(
                    "Could not queue the transformation for assessment %s; building it inline.",
                    assessment.id,
                )

        # Fallback: no tenant on the request, or no broker reachable — build inline.
        renderer = selected_renderer
        try:
            result = TransformationPipeline.build(
                assessment,
                renderer=renderer,
                db_alias=alias,
                milestone_id=milestone_id,
                milestone_ids=milestone_ids,
                generation_request_id=gen_req_id,
            )
        except TransformationNotPermitted as exc:
            assessment.transformation_status = 'REFUSED_NO_CONSENT'
            assessment.transformation_payload = {'error': str(exc)}
            assessment.save(using=alias, update_fields=[
                'transformation_status', 'transformation_payload', 'updated_at'])
            return Response({'error': str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except TransformationError as exc:
            assessment.transformation_status = 'FAILED'
            assessment.transformation_payload = {'error': str(exc)}
            assessment.save(using=alias, update_fields=[
                'transformation_status', 'transformation_payload', 'updated_at'])
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        from .tasks_transformation import resolve_aggregate_transformation_status

        assessment.transformation_status = resolve_aggregate_transformation_status(result, renderer.is_generative)

        assessment.transformation_payload = result
        assessment.transformation_generated_at = timezone.now()
        assessment.transformation_reviewed_by = None
        assessment.transformation_reviewed_at = None
        assessment.save(using=alias)

        return Response({
            'status': assessment.transformation_status,
            **result,
        }, status=status.HTTP_200_OK)

    def transformation_review(self, request, pk=None):
        """POST /api/v1/tenant/assessments/<id>/transformation/review/ — staff approval/removal gate."""
        user_type = getattr(request.user, 'user_type', None)
        is_staff = getattr(request.user, 'is_staff', False)
        if user_type == 'MEMBER' and not is_staff:
            return Response({'error': 'Permission denied. Staff review required.'}, status=status.HTTP_403_FORBIDDEN)

        alias, _ = _resolve_db_and_org(request)
        assessment = self.get_object()
        decision = (request.data.get('decision') or '').strip().upper()
        review_notes = (request.data.get('review_notes') or '').strip()

        if decision not in ('APPROVED', 'REJECTED', 'REMOVE'):
            return Response(
                {'error': 'decision must be APPROVED, REJECTED, or REMOVE.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if decision in ('REJECTED', 'REMOVE'):
            assessment.transformation_status = 'NOT_GENERATED'
            assessment.transformation_payload = {}
            assessment.transformation_reviewed_by = request.user
            assessment.transformation_reviewed_at = timezone.now()
            assessment.transformation_review_notes = review_notes
            assessment.month_1_image_url = None
            assessment.month_2_image_url = None
            assessment.month_3_image_url = None
            assessment.save(using=alias)
            return Response({'status': assessment.transformation_status}, status=status.HTTP_200_OK)

        if not getattr(assessment, 'consent_image_generation', False):
            return Response(
                {'error': 'Cannot approve transformation preview without member consent.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        from .services_transformation import is_transformation_stale

        if is_transformation_stale(assessment):
            assessment.transformation_status = 'STALE'
            assessment.save(using=alias, update_fields=['transformation_status', 'updated_at'])
            return Response(
                {'error': 'Transformation preview is stale due to updated assessment facts. Regenerate before approving.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        payload = dict(assessment.transformation_payload or {})
        milestones = dict(payload.get('milestones') or {})
        expected_count = int(payload.get('expected_milestones') or 3)
        if not milestones:
            return Response({'error': 'No generated milestones available to approve.'}, status=status.HTTP_400_BAD_REQUEST)
        if assessment.transformation_status == 'PARTIAL' or len(milestones) < expected_count or payload.get('rejected'):
            return Response(
                {'error': 'Cannot approve an incomplete transformation preview. Retry failed stages first.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        for ms in milestones.values():
            if isinstance(ms, dict):
                ms['review_status'] = 'APPROVED'
                ms['badge_label'] = 'AI-generated illustration · Reviewed' if payload.get('is_generative') else 'Silhouette Morph · Reviewed'
        payload['milestones'] = milestones
        payload['review_status'] = 'APPROVED'

        assessment.transformation_payload = payload
        assessment.transformation_status = 'APPROVED'
        assessment.transformation_reviewed_by = request.user
        assessment.transformation_reviewed_at = timezone.now()
        assessment.transformation_review_notes = review_notes
        assessment.save(using=alias)

        return Response({
            'status': assessment.transformation_status,
            'reviewed_at': assessment.transformation_reviewed_at.isoformat(),
            **payload,
        }, status=status.HTTP_200_OK)

    def transformation_status_view(self, request, pk=None):
        """GET /api/v1/tenant/assessments/<id>/transformation/ — what was produced, and how."""
        assessment = self.get_object()
        user_type = getattr(request.user, 'user_type', None)
        is_staff = getattr(request.user, 'is_staff', False)

        from .services_media import build_signed_media_url
        from .services_transformation import is_transformation_stale

        effective_status = assessment.transformation_status
        if effective_status in ('APPROVED', 'COMPLETED', 'REVIEW_REQUIRED') and is_transformation_stale(assessment):
            effective_status = 'STALE'

        baseline_url = None
        if getattr(assessment, 'photo_front', None) and getattr(assessment.photo_front, 'name', None):
            baseline_url = build_signed_media_url(assessment.photo_front.name)
        elif getattr(assessment, 'photo_front_url', None):
            baseline_url = assessment.photo_front_url

        payload = dict(assessment.transformation_payload or {})
        is_gen = bool(payload.get('is_generative', False))
        if user_type == 'MEMBER' and not is_staff:
            allowed_statuses = ('APPROVED',) if is_gen else ('APPROVED', 'COMPLETED')
            if not assessment.consent_image_generation or effective_status not in allowed_statuses:
                return Response({'status': effective_status, 'milestones': {}}, status=status.HTTP_200_OK)
            for secret_key in ('cost_per_image_usd', 'error', 'rejected', 'rejected_diagnostics', 'generation_request_id'):
                payload.pop(secret_key, None)
        milestones = payload.get('milestones')
        if isinstance(milestones, dict):
            signed_milestones = {}
            for key, val in milestones.items():
                if isinstance(val, dict) and val.get('url'):
                    raw_url = str(val['url'])
                    rel_path = raw_url
                    if rel_path.startswith('/media/'):
                        rel_path = rel_path[len('/media/'):]
                    elif rel_path.startswith('media/'):
                        rel_path = rel_path[len('media/'):]
                    rel_path = rel_path.split('?')[0]
                    signed_milestones[key] = {
                        **val,
                        'url': build_signed_media_url(rel_path),
                    }
                else:
                    signed_milestones[key] = val
            payload['milestones'] = signed_milestones

        return Response({
            'status': effective_status,
            'baseline_url': baseline_url,
            'generated_at': assessment.transformation_generated_at.isoformat()
                            if assessment.transformation_generated_at else None,
            **payload,
        }, status=status.HTTP_200_OK)

    def test_library(self, request):
        """
        GET /api/v1/tenant/assessments/test-library/

        The assessment catalogue: every test the battery can run, its fields and the current
        protocol version. Served rather than duplicated in the client so both sides agree on
        which protocol a stored result was recorded under.
        """
        from .assessment_test_library import library_payload
        return Response(library_payload(), status=status.HTTP_200_OK)

    def estimate_timeline(self, request):
        """
        POST /api/v1/tenant/assessments/estimate-timeline/

        Non-mutating preview of the goal-driven days estimate and 3 dynamic checkpoints.
        Uses calculate_metabolic_nutrition_plan when weight + height are supplied so the
        preview matches the server's TDEE and calorie target without double-counting activity.
        """
        ser = TimelineEstimatePreviewSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        val = ser.validated_data

        tdee_kcal = val.get('tdee_kcal')
        daily_calorie_target = val.get('daily_calorie_target')
        wt = val.get('current_weight_kg')
        ht = val.get('current_height_cm')
        goal = val.get('target_goal', 'POSTURE_ALIGNMENT')

        if (tdee_kcal is None or daily_calorie_target is None) and wt and ht:
            plan = calculate_metabolic_nutrition_plan(
                weight_kg=float(wt),
                height_cm=float(ht),
                age=val.get('age_years'),
                sex=val.get('member_sex') or None,
                activity_level=val.get('activity_level') or 'MODERATELY_ACTIVE',
                goal=goal,
            )
            tdee_kcal = plan['tdee_kcal']
            daily_calorie_target = plan['daily_calorie_target']

        from .services_assessment_timeline import estimate_timeline as compute_timeline
        est = compute_timeline(
            goal=goal,
            current_weight_kg=wt,
            target_weight_kg=val.get('target_weight_kg'),
            current_waist_cm=val.get('current_waist_cm'),
            tdee_kcal=tdee_kcal,
            daily_calorie_target=daily_calorie_target,
            target_metric=val.get('target_metric', ''),
            baseline_value=val.get('baseline_value'),
            target_value=val.get('target_value'),
            target_unit=val.get('target_unit', ''),
            weekly_frequency_days=val.get('weekly_frequency_days', 3),
            committed_weeks=val.get('committed_weeks'),
            screening_outcome=val.get('screening_outcome') or None,
            health_screening=val.get('health_screening') or {},
            age_years=val.get('age_years'),
        )
        return Response(est, status=status.HTTP_200_OK)

    def scan_status_view(self, request, pk=None):
        """
        GET /api/v1/tenant/assessments/<id>/scan/

        Poll target while the analysis runs, and the record of what it concluded afterwards.
        """
        return Response(self._serialize_scan(self.get_object()), status=status.HTTP_200_OK)

    def rescan(self, request, pk=None):
        """
        POST /api/v1/tenant/assessments/<id>/rescan/

        Re-runs the analysis against the captures already on file, for when a transient
        provider failure is the only thing between the coach and a result.
        """
        alias, org = _resolve_db_and_org(request)
        assessment = self.get_object()

        if assessment.status == 'APPROVED':
            return Response(
                {'error': 'This assessment is already approved. Re-open it before re-running the scan.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not (assessment.consent_movement_photos and assessment.consent_ai_analysis):
            return Response(
                {'error': 'The member did not consent to photographic / AI movement analysis.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from .services_body_scan import BodyScanService
        if not BodyScanService.collect_views(assessment):
            return Response(
                {'error': 'There are no captures on file to analyse. Take the baseline photos first.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        assessment.scan_status = 'QUEUED'
        assessment.scan_error = None
        assessment.scan_started_at = timezone.now()
        assessment.scan_completed_at = None
        assessment.save(
            using=alias,
            update_fields=['scan_status', 'scan_error', 'scan_started_at', 'scan_completed_at', 'updated_at'],
        )

        queued = self._enqueue_scan(request, assessment, alias)
        payload = self._serialize_scan(assessment)
        payload['queued'] = queued
        return Response(payload, status=status.HTTP_202_ACCEPTED)

    def _serialize_scan(self, assessment) -> dict:
        """The scan's own view of itself: state, provenance, quality per view, and results."""
        payload = assessment.cv_analysis_payload or {}
        raw = assessment.scan_raw_payload or {}
        return {
            'assessment_id': str(assessment.id),
            'status': assessment.scan_status,
            'is_terminal': assessment.scan_status in (
                'COMPLETED', 'PARTIAL', 'FAILED', 'UNAVAILABLE', 'SKIPPED_NO_CONSENT',
            ),
            'provider': assessment.scan_provider or None,
            'model': assessment.scan_model or None,
            'error': assessment.scan_error,
            'started_at': assessment.scan_started_at.isoformat() if assessment.scan_started_at else None,
            'completed_at': assessment.scan_completed_at.isoformat() if assessment.scan_completed_at else None,
            'views_submitted': raw.get('views_submitted') or [],
            'views_usable': raw.get('views_usable') or [],
            'capture_quality': assessment.scan_capture_quality or {},
            'warnings': raw.get('warnings') or [],
            'per_view': raw.get('per_view') or {},
            'posture': {
                'posture_score': float(assessment.posture_score) if assessment.posture_score is not None else None,
                'shoulder_tilt_degrees': float(assessment.shoulder_tilt_degrees) if assessment.shoulder_tilt_degrees is not None else None,
                'hip_tilt_degrees': float(assessment.hip_tilt_degrees) if assessment.hip_tilt_degrees is not None else None,
                'forward_head_angle_degrees': float(assessment.forward_head_angle_degrees) if assessment.forward_head_angle_degrees is not None else None,
                'lateral_shift_degrees': float(assessment.lateral_shift_degrees) if assessment.lateral_shift_degrees is not None else None,
                'breakdown': payload.get('posture_score_breakdown'),
            },
            'circumference_estimates': payload.get('circumference_estimates') or {},
            'capture_conditions': payload.get('capture_conditions') or {},
            'measurement_metadata': assessment.measurement_metadata or {},
        }

    def approve_and_send(self, request, pk=None):
        user_type = getattr(request.user, 'user_type', None)
        is_staff = getattr(request.user, 'is_staff', False)
        if user_type == 'MEMBER' and not is_staff:
            return Response(
                {'error': 'Permission denied. Only certified coaches, trainers, or studio admins can approve assessments.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        alias, org = _resolve_db_and_org(request)
        assessment = self.get_object()
        if assessment.recommended_package_id:
            from .services_assessment_recommendation import check_package_eligibility
            ok, err, _, _ = check_package_eligibility(
                assessment.recommended_package,
                organization=org,
                branch=assessment.branch,
                screening_outcome=getattr(assessment, 'par_q_outcome', '') or '',
                ver=assessment.recommended_package_version,
                db_alias=alias,
            )
            if not ok:
                return Response(
                    {'error': err or 'Selected package is no longer eligible for approval.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        app_ser = AssessmentApprovalSerializer(data=request.data)
        app_ser.is_valid(raise_exception=True)
        val = app_ser.validated_data
        if not getattr(assessment, 'timeline_snapshot', None):
            from .services_assessment_timeline import timeline_for_assessment
            assessment.timeline_snapshot = timeline_for_assessment(
                assessment, getattr(assessment, 'previous_assessment', None)
            )
            assessment.save(using=alias, update_fields=['timeline_snapshot', 'updated_at'])
        approved = AssessmentEngineService.approve_and_dispatch(
            assessment=assessment, reviewer_user=request.user, coach_notes=val.get('coach_notes'),
            workout_prescription=val.get('workout_prescription'), diet_prescription=val.get('diet_prescription'),
            member_acknowledgement_name=val.get('member_acknowledgement_name'),
            coach_sign_off_name=val.get('coach_sign_off_name'),
            agreed_first_milestone=val.get('agreed_first_milestone'),
            goal_review_date=val.get('goal_review_date'),
            reassessment_interval_weeks=val.get('reassessment_interval_weeks', 6), send_whatsapp=val.get('send_whatsapp', False),
            db_alias=alias,
        )
        return Response(MemberAssessmentDetailSerializer(approved, context={'request': request}).data)

    @action(detail=True, methods=['get'])
    def comparison(self, request, pk=None):
        return Response(compare_assessments(self.get_object()))

    def food_search(self, request):
        """GET /api/v1/tenant/assessments/food-search/?q=... — local FoodItem + optional USDA FDC cache."""
        alias, org = _resolve_db_and_org(request)
        q = (request.query_params.get('q') or '').strip()
        from .services_assessment_nutrition import search_food_catalog
        return Response({'results': search_food_catalog(q, db_alias=alias, org=org)}, status=status.HTTP_200_OK)

    def generate_nutrition(self, request, pk=None):
        """POST /api/v1/tenant/assessments/<id>/nutrition/generate/ — builds a 15-day starter draft."""
        user_type = getattr(request.user, 'user_type', None)
        is_staff = getattr(request.user, 'is_staff', False)
        if user_type == 'MEMBER' and not is_staff:
            return Response({'error': 'Permission denied.'}, status=status.HTTP_403_FORBIDDEN)
        alias, _ = _resolve_db_and_org(request)
        assessment = self.get_object()
        use_ai = bool(request.data.get('use_ai', False))
        from .services_assessment_nutrition import generate_fifteen_day_plan
        generate_fifteen_day_plan(assessment, db_alias=alias, use_ai=use_ai)
        return Response(MemberAssessmentDetailSerializer(assessment, context={'request': request}).data)

    def review_nutrition(self, request, pk=None):
        """POST /api/v1/tenant/assessments/<id>/nutrition/review/ — qualified staff approval gate."""
        user_type = getattr(request.user, 'user_type', None)
        is_staff = getattr(request.user, 'is_staff', False)
        if user_type == 'MEMBER' and not is_staff:
            return Response(
                {'error': 'Permission denied. Only qualified staff can approve nutrition plans.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        alias, _ = _resolve_db_and_org(request)
        assessment = self.get_object()
        ser = NutritionPlanReviewSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        val = ser.validated_data
        from .services_assessment_nutrition import review_nutrition_plan
        try:
            updated = review_nutrition_plan(
                assessment,
                reviewer_user=request.user,
                decision=val['decision'],
                review_notes=val.get('review_notes', ''),
                db_alias=alias,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(MemberAssessmentDetailSerializer(updated, context={'request': request}).data)

    def nutrition_lifecycle(self, request, pk=None):
        """POST /api/v1/tenant/assessments/<id>/nutrition/lifecycle/ — onboarding transitions & check-ins."""
        alias, _ = _resolve_db_and_org(request)
        assessment = self.get_object()
        ser = NutritionOnboardingLifecycleSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        val = ser.validated_data
        from .services_assessment_nutrition import transition_onboarding
        try:
            updated = transition_onboarding(
                assessment,
                actor_user=request.user,
                target_status=val.get('target_status'),
                checkin_note=val.get('checkin_note', ''),
                checkin_day=val.get('checkin_day'),
                followup_opt_in=val.get('followup_opt_in'),
                consultation_booked=val.get('consultation_booked'),
                paid_membership_id=str(val['paid_membership_id']) if val.get('paid_membership_id') else None,
                db_alias=alias,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(MemberAssessmentDetailSerializer(updated, context={'request': request}).data)

    def sales_outcome(self, request, pk=None):
        """POST /api/v1/tenant/assessments/<id>/sales-outcome/ — records objection & CRM sales outcome."""
        user_type = getattr(request.user, 'user_type', None)
        is_staff = getattr(request.user, 'is_staff', False)
        if user_type == 'MEMBER' and not is_staff:
            return Response(
                {'error': 'Only staff may record assessment sales outcomes.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        alias, _ = _resolve_db_and_org(request)
        assessment = self.get_object()
        from .serializers_assessment import AssessmentSalesOutcomeSerializer
        from .services_assessment_sales import record_sales_outcome
        ser = AssessmentSalesOutcomeSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        val = ser.validated_data
        updated = record_sales_outcome(
            assessment,
            actor_user=request.user,
            sales_outcome=val['sales_outcome'],
            primary_objection=val.get('primary_objection', 'NONE'),
            objection_notes=val.get('objection_notes', ''),
            sales_outcome_notes=val.get('sales_outcome_notes', ''),
            followup_date=val.get('followup_date'),
            db_alias=alias,
        )
        return Response(MemberAssessmentDetailSerializer(updated, context={'request': request}).data)

    def generate_commitment(self, request, pk=None):
        """POST /api/v1/tenant/assessments/<id>/commitment/generate/ — generates deterministic or AI-polished draft."""
        if getattr(request.user, 'user_type', None) == 'MEMBER' and not getattr(request.user, 'is_staff', False):
            return Response({'error': 'Only staff may generate commitment summaries.'}, status=status.HTTP_403_FORBIDDEN)
        alias, _ = _resolve_db_and_org(request)
        assessment = self.get_object()
        use_ai = bool(request.data.get('use_ai', False))
        from .services_assessment_commitment import generate_commitment_draft
        updated = generate_commitment_draft(assessment, db_alias=alias, use_ai=use_ai)
        return Response(MemberAssessmentDetailSerializer(updated, context={'request': request}).data)

    def commitment_event(self, request, pk=None):
        """POST /api/v1/tenant/assessments/<id>/commitment/event/ — idempotent presentation tracking (no lead status change)."""
        if getattr(request.user, 'user_type', None) == 'MEMBER' and not getattr(request.user, 'is_staff', False):
            return Response({'error': 'Only staff may record commitment presentation events.'}, status=status.HTTP_403_FORBIDDEN)
        alias, _ = _resolve_db_and_org(request)
        assessment = self.get_object()
        from .serializers_assessment import CommitmentPresentationEventSerializer
        from .services_assessment_sales import record_commitment_presentation
        ser = CommitmentPresentationEventSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        val = ser.validated_data
        result = record_commitment_presentation(
            assessment,
            actor_user=request.user,
            event_type=val['event_type'],
            note=val.get('note', ''),
            db_alias=alias,
        )
        return Response(result, status=status.HTTP_200_OK)

    def recommendations(self, request, pk=None):
        """GET /api/v1/tenant/assessments/<id>/recommendations/ — live ranked recommendations & staleness."""
        alias, _ = _resolve_db_and_org(request)
        assessment = self.get_object()
        is_member = getattr(request.user, 'user_type', None) == 'MEMBER' and not getattr(request.user, 'is_staff', False)
        from .services_assessment_recommendation import (
            is_recommendation_stale,
            recommend_packages_for_assessment,
        )
        res = recommend_packages_for_assessment(assessment, db_alias=alias)
        recs = []
        for card in res['recommendations']:
            c = dict(card)
            if is_member:
                c.pop('staff_details', None)
            recs.append(c)
        return Response({
            'schema_version': res['schema_version'],
            'scoring_version': res['scoring_version'],
            'generated_at': res['generated_at'],
            'source_hash': res['source_hash'],
            'status': res['status'],
            'mode': getattr(assessment, 'package_recommendation_mode', 'AUTO'),
            'is_stale': is_recommendation_stale(assessment, db_alias=alias),
            'selected_package_id': str(assessment.recommended_package_id) if assessment.recommended_package_id else None,
            'selected_package_version_id': str(assessment.recommended_package_version_id) if assessment.recommended_package_version_id else None,
            'recommendation_reason': res['recommendation_reason'],
            'recommendations': recs,
        })

    def select_package(self, request, pk=None):
        """POST /api/v1/tenant/assessments/<id>/select-package/ — AUTO, MANUAL, or NONE override."""
        if getattr(request.user, 'user_type', None) == 'MEMBER' and not getattr(request.user, 'is_staff', False):
            return Response({'error': 'Only staff may select assessment packages.'}, status=status.HTTP_403_FORBIDDEN)
        alias, _ = _resolve_db_and_org(request)
        assessment = self.get_object()
        from .serializers_assessment import AssessmentSelectPackageSerializer
        from .services_assessment_recommendation import select_assessment_package
        ser = AssessmentSelectPackageSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        val = ser.validated_data
        try:
            updated = select_assessment_package(
                assessment,
                actor_user=request.user,
                mode=val['mode'],
                package_id=str(val['package_id']) if val.get('package_id') else None,
                selection_reason=val.get('selection_reason', ''),
                db_alias=alias,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(MemberAssessmentDetailSerializer(updated, context={'request': request}).data)

    def review_commitment(self, request, pk=None):
        """POST /api/v1/tenant/assessments/<id>/commitment/review/ — staff review & approval."""
        if getattr(request.user, 'user_type', None) == 'MEMBER' and not getattr(request.user, 'is_staff', False):
            return Response({'error': 'Only staff may review commitment summaries.'}, status=status.HTTP_403_FORBIDDEN)
        alias, _ = _resolve_db_and_org(request)
        assessment = self.get_object()
        from .serializers_assessment import CommitmentReviewSerializer
        from .services_assessment_commitment import (
            approve_commitment_summary,
            validate_commitment_summary,
        )
        ser = CommitmentReviewSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        val = ser.validated_data
        overrides = {
            k: val[k]
            for k in ('personalized_headline', 'personal_why_message', 'transformation_vision_message')
            if val.get(k)
        }
        if val['decision'] == 'APPROVED':
            try:
                updated = approve_commitment_summary(
                    assessment,
                    reviewer_user=request.user,
                    overrides=overrides or None,
                    db_alias=alias,
                )
            except ValueError as exc:
                return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            return Response(MemberAssessmentDetailSerializer(updated, context={'request': request}).data)

        # DRAFT decision: apply overrides if any and keep status DRAFT
        summary = dict(assessment.commitment_summary or {})
        if not summary:
            return Response({'error': 'Generate a commitment draft first.'}, status=status.HTTP_400_BAD_REQUEST)
        if overrides.get('personalized_headline'):
            summary['personalized_headline'] = overrides['personalized_headline'].strip()
        if overrides.get('personal_why_message'):
            summary['personal_why'] = {**dict(summary.get('personal_why') or {}), 'message': overrides['personal_why_message'].strip()}
        if overrides.get('transformation_vision_message'):
            summary['transformation_vision'] = {
                **dict(summary.get('transformation_vision') or {}),
                'message': overrides['transformation_vision_message'].strip(),
            }
        try:
            validate_commitment_summary(summary)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        assessment.commitment_summary = summary
        assessment.commitment_status = 'DRAFT'
        assessment.save(using=alias, update_fields=['commitment_summary', 'commitment_status', 'updated_at'])
        return Response(MemberAssessmentDetailSerializer(assessment, context={'request': request}).data)


class AssessmentProgressionViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = AssessmentTestProgressionSerializer

    def get_queryset(self):
        alias, org = _resolve_db_and_org(self.request)
        qs = AssessmentTestProgression.objects.using(alias).filter(organization=org)
        uid = self.request.query_params.get('user_profile_id')
        if uid:
            qs = qs.filter(user_profile_id=uid)
        if getattr(self.request.user, 'user_type', None) == 'MEMBER':
            qs = qs.filter(user_profile__user=self.request.user)
        return qs.order_by('-created_at')

    def perform_create(self, serializer):
        alias, org = _resolve_db_and_org(self.request)
        serializer.save(organization=org)

    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        user_type = getattr(request.user, 'user_type', None)
        is_staff = getattr(request.user, 'is_staff', False)
        if user_type == 'MEMBER' and not is_staff:
            return Response({'error': 'Permission denied.'}, status=status.HTTP_403_FORBIDDEN)
        alias, org = _resolve_db_and_org(request)
        progression = self.get_object()
        app_ser = ProgressionApprovalSerializer(data=request.data)
        app_ser.is_valid(raise_exception=True)
        val = app_ser.validated_data
        approved = approve_progression(
            progression=progression, coach_user=request.user, criteria_met_notes=val.get('criteria_met_notes', ''),
            next_variation=val['next_variation'], db_alias=alias,
        )
        return Response(AssessmentTestProgressionSerializer(approved).data)


class PairingRedeemThrottle(SimpleRateThrottle):
    scope = 'assessment_pairing'
    rate = '10/minute'

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': self.get_ident(request)}


class StudioScreenPairingView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [PairingRedeemThrottle]

    def post(self, request):
        code = str(request.data.get('code') or '').strip()
        if not code:
            return Response({'error': 'Pairing code is required.'}, status=status.HTTP_400_BAD_REQUEST)

        alias, org = _resolve_db_and_org(request)
        now = timezone.now()
        assessment = (
            MemberAssessment.objects.using(alias)
            .filter(organization=org, pairing_code=code, pairing_code_used_at__isnull=True, pairing_code_expires_at__gt=now)
            .order_by('-created_at').first()
        )
        if not assessment:
            return Response({'error': 'Invalid or expired pairing code.'}, status=status.HTTP_404_NOT_FOUND)

        if not assessment.display_screen_connected:
            MemberAssessment.objects.using(alias).filter(pk=assessment.pk).update(display_screen_connected=True)

        if assessment.status != 'APPROVED':
            return Response({'id': str(assessment.id), 'status': assessment.status, 'member_name': assessment.member_name, 'is_approved': False, 'connected': True})

        consumed = MemberAssessment.objects.using(alias).filter(pk=assessment.pk, pairing_code_used_at__isnull=True).update(pairing_code_used_at=now)
        if not consumed:
            return Response({'error': 'Invalid or expired pairing code.'}, status=status.HTTP_404_NOT_FOUND)

        return Response(self._approved_summary(assessment))

    @staticmethod
    def _approved_summary(assessment: MemberAssessment) -> dict:
        rec_pkg = assessment.recommended_package
        price, sessions, is_credit_plan = None, None, False
        if rec_pkg:
            ver = assessment.recommended_package_version or rec_pkg.get_active_version()
            if ver:
                p = ver.prices.filter(status='ACTIVE').first()
                if p:
                    price = float(p.total_price)
                for e in ver.entitlement_definitions.filter(status='ACTIVE'):
                    if e.entitlement_type == 'CREDIT_WALLET':
                        is_credit_plan = True
                        if e.is_unlimited:
                            sessions = 365
                        elif e.allocated_units is not None:
                            sessions = (
                                int(e.allocated_units)
                                if e.allocated_units == int(e.allocated_units)
                                else float(e.allocated_units)
                            )
                        else:
                            sessions = 0
                        break
                    if e.entitlement_type in ['HOME_BRANCH_SESSION', 'CLASS_SESSION', 'PERSONAL_TRAINING_SESSION', 'OPEN_ACCESS']:
                        sessions = 365 if e.is_unlimited else int(e.allocated_units or 0)

        approved_timeline = getattr(assessment, 'timeline_snapshot', None) or None
        if not approved_timeline:
            try:
                from .services_assessment_timeline import timeline_for_assessment
                approved_timeline = timeline_for_assessment(assessment, getattr(assessment, 'previous_assessment', None))
            except Exception:
                approved_timeline = None

        nutrition_summary = None
        if getattr(assessment, 'nutrition_plan_status', None) == 'APPROVED':
            plan_data = assessment.fifteen_day_nutrition_plan or {}
            nutrition_summary = {
                'status': 'APPROVED',
                'dietary_preference': assessment.dietary_preference or 'UNSPECIFIED',
                'daily_target': plan_data.get('daily_target') or {},
                'disclaimer': plan_data.get('disclaimer') or '',
            }

        from .services_assessment_commitment import get_effective_commitment_status
        _db_alias = getattr(getattr(assessment, '_state', None), 'db', None) or 'default'
        commitment_status = get_effective_commitment_status(assessment, db_alias=_db_alias)
        commitment_summary = assessment.commitment_summary if commitment_status == 'APPROVED' else None

        return {
            'id': str(assessment.id), 'status': assessment.status, 'member_name': assessment.member_name,
            'is_approved': True, 'connected': True, 'target_goal': assessment.get_target_goal_display(),
            'stated_goal_outcome': assessment.stated_goal_outcome, 'timeline_weeks': assessment.target_timeline_weeks,
            'timeline_months': assessment.target_timeline_months,
            'timeline_estimate': approved_timeline,
            'nutrition_summary': nutrition_summary,
            'commitment_status': commitment_status,
            'commitment_summary': commitment_summary,
            'posture_score': float(assessment.posture_score or 0),
            'capability_matrix': assessment.capability_matrix or {},
            'recommended_package': {
                'name': rec_pkg.name if rec_pkg else 'Tailored Studio Plan',
                'session_units': sessions or 72,
                'is_credit_based': is_credit_plan,
                'credits': sessions if is_credit_plan else None,
                'price': price or 0,
                'reason': assessment.recommendation_reason,
            },
        }
