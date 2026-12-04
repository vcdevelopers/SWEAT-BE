"""
serializers_assessment.py — DRF Serializers for Functional Assessment Module.

Replaces legacy manual dict building in views_assessment.py with validated, strictly typed serializers.
Includes:
- HealthScreeningSerializer (10 PAR-Q questions)
- VitalsMeasurementSerializer (biometrics + provenance tags)
- FunctionalTestItemSerializer (protocols, variations, symptoms)
- AssessmentTestProgressionSerializer (Section 14 exercise progressions)
- ProgressionApprovalSerializer (Coach sign-off input)
- MemberAssessmentDetailSerializer (Comprehensive detail view)
- MemberAssessmentWriteSerializer (Intake & update operations)
- AssessmentApprovalSerializer (Coach approval payload)
"""

from decimal import Decimal
from rest_framework import serializers
from .models_assessment import MemberAssessment, AssessmentTestProgression
from .models_org import Branch
from .models_crm import UserProfile
from .models_users import TenantUser
from .services_media import build_signed_media_url
from .security_utils import mask_phone_if_restricted


class HealthScreeningSerializer(serializers.Serializer):
    heart_condition = serializers.BooleanField(default=False)
    chest_pain_activity = serializers.BooleanField(default=False)
    chest_pain_rest = serializers.BooleanField(default=False)
    dizziness_loss_of_balance = serializers.BooleanField(default=False)
    bone_joint_problem = serializers.BooleanField(default=False)
    blood_pressure_medication = serializers.BooleanField(default=False)
    unexplained_shortness_of_breath = serializers.BooleanField(default=False)
    recent_surgery_injury = serializers.BooleanField(default=False)
    pregnancy_or_postpartum = serializers.BooleanField(default=False)
    other_medical_condition = serializers.BooleanField(default=False)
    details = serializers.DictField(child=serializers.CharField(allow_blank=True), required=False, default=dict)


class VitalsMeasurementSerializer(serializers.Serializer):
    height_cm = serializers.FloatField(required=False, allow_null=True)
    weight_kg = serializers.FloatField(required=False, allow_null=True)
    waist_cm = serializers.FloatField(required=False, allow_null=True)
    resting_hr = serializers.IntegerField(required=False, allow_null=True)
    resting_bp = serializers.CharField(required=False, allow_blank=True, default='')
    bmi = serializers.FloatField(required=False, allow_null=True)
    rmr_kcal = serializers.IntegerField(required=False, allow_null=True)
    tdee_kcal = serializers.IntegerField(required=False, allow_null=True)
    daily_calorie_target = serializers.IntegerField(required=False, allow_null=True)
    macros = serializers.DictField(required=False, default=dict)
    provenance = serializers.DictField(
        child=serializers.ChoiceField(
            choices=['MEASURED', 'CALCULATED', 'ESTIMATED', 'MEMBER_REPORTED', 'UNAVAILABLE']
        ),
        required=False,
        default=dict,
    )
    disclaimers = serializers.DictField(child=serializers.CharField(), required=False, default=dict)


class FunctionalTestItemSerializer(serializers.Serializer):
    protocol_version = serializers.CharField(default='v1.0')
    test_name = serializers.CharField(max_length=100)
    domain = serializers.ChoiceField(
        choices=['lower_body', 'upper_body', 'core', 'balance', 'mobility', 'cardiovascular']
    )
    variation = serializers.CharField(max_length=100, allow_blank=True, default='Standard')
    reps = serializers.IntegerField(required=False, allow_null=True)
    load_kg = serializers.FloatField(required=False, allow_null=True)
    hold_seconds = serializers.IntegerField(required=False, allow_null=True)
    movement_quality = serializers.CharField(max_length=50, allow_blank=True, default='Meets criteria')
    status = serializers.ChoiceField(
        choices=['VALID', 'MODIFIED', 'INCOMPLETE', 'NOT_ASSESSED'],
        default='VALID'
    )
    symptoms = serializers.CharField(allow_blank=True, default='')


class AssessmentTestProgressionSerializer(serializers.ModelSerializer):
    coach_approved_by_name = serializers.SerializerMethodField()

    class Meta:
        model = AssessmentTestProgression
        fields = [
            'id',
            'assessment',
            'user_profile',
            'exercise_name',
            'current_variation',
            'current_load_kg',
            'current_assistance',
            'current_reps_or_duration',
            'movement_quality',
            'reported_symptoms',
            'next_progression_target',
            'progression_criteria',
            'review_date',
            'coach_approved_by',
            'coach_approved_by_name',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'coach_approved_by', 'created_at', 'updated_at']

    def get_coach_approved_by_name(self, obj) -> str:
        if obj.coach_approved_by:
            return f"{obj.coach_approved_by.first_name} {obj.coach_approved_by.last_name}".strip()
        return ''


class ProgressionApprovalSerializer(serializers.Serializer):
    criteria_met_notes = serializers.CharField(required=False, allow_blank=True, default='')
    next_variation = serializers.CharField(max_length=100, required=True)
    review_date = serializers.DateField(required=False, allow_null=True)


class MemberAssessmentDetailSerializer(serializers.ModelSerializer):
    timeline_estimate = serializers.SerializerMethodField()

    def get_timeline_estimate(self, obj):
        """
        A day/week range rather than a date. Approved records return their frozen
        timeline_snapshot so historical estimates never silently drift.
        """
        if getattr(obj, 'status', None) == 'APPROVED' and getattr(obj, 'timeline_snapshot', None):
            return obj.timeline_snapshot
        try:
            from .services_assessment_timeline import timeline_for_assessment
            return timeline_for_assessment(obj, getattr(obj, 'previous_assessment', None))
        except Exception:
            return None

    branch_detail = serializers.SerializerMethodField()
    masked_phone = serializers.SerializerMethodField()
    vitals = serializers.SerializerMethodField()
    functional_tests = serializers.SerializerMethodField()
    capability_matrix = serializers.SerializerMethodField()
    symptoms_and_safety_events = serializers.SerializerMethodField()
    recommended_package = serializers.SerializerMethodField()
    alternatives = serializers.SerializerMethodField()
    signed_off_by_name = serializers.SerializerMethodField()
    nutrition_plan_reviewed_by_name = serializers.SerializerMethodField()
    objection_guide = serializers.SerializerMethodField()
    sales_outcome_recorded_by_name = serializers.SerializerMethodField()
    commitment_status = serializers.SerializerMethodField()
    commitment_reviewed_by_name = serializers.SerializerMethodField()
    package_selected_by_name = serializers.SerializerMethodField()
    medical_clearance_document_url = serializers.SerializerMethodField()
    medical_clearance_updated_by_name = serializers.SerializerMethodField()
    photos = serializers.SerializerMethodField()
    photo_front_url = serializers.SerializerMethodField()
    photo_side_url = serializers.SerializerMethodField()

    class Meta:
        model = MemberAssessment
        fields = [
            'id',
            'pairing_code',
            'status',
            'assessment_type',
            'member_name',
            'member_phone',
            'masked_phone',
            'branch',
            'branch_detail',
            'previous_assessment',
            'membership_id',
            'assessment_entitlement_id',
            'training_experience',
            'current_activity_level',
            'preferred_training_style',
            'target_goal',
            'stated_goal_outcome',
            'target_metric',
            'baseline_value',
            'target_value',
            'target_unit',
            'target_timeline_months',
            'target_timeline_weeks',
            'weekly_frequency_days',
            'perceived_barrier',
            'member_confidence_score',
            'user_notes',
            # Health Screening
            'health_screening',
            'screening_outcome',
            'screening_coach_notes',
            'medical_clearance_reason',
            'medical_clearance_document_url',
            'medical_clearance_updated_at',
            'medical_clearance_updated_by_name',
            # Vitals
            'vitals',
            # Movement Battery
            'functional_tests',
            'capability_matrix',
            'symptoms_and_safety_events',
            # Catalog Recommendations
            'recommended_package',
            'alternatives',
            'package_recommendation_mode',
            'package_selected_by_name',
            'package_selected_at',
            'package_selection_reason',
            # Consents
            'consent_body_measurements',
            'consent_movement_photos',
            'consent_ai_analysis',
            'consent_secondary_use',
            'consent_notice_version',
            'target_weight_kg',
            'member_date_of_birth',
            'member_age_years',
            'member_sex',
            'consent_image_generation',
            'timeline_estimate',
            # Section 12 commitment
            'agreed_first_milestone',
            'goal_review_date',
            # Governance & Sign-Offs
            'member_acknowledgement_name',
            'coach_sign_off_name',
            'member_acknowledged_at',
            'coach_signed_off_at',
            'coach_signed_off_by',
            'signed_off_by_name',
            'reassessment_due_date',
            # Coach Prescriptions
            'coach_notes',
            'coach_strengths',
            'coach_areas_to_develop',
            'workout_prescription',
            'diet_prescription',
            'dietary_preference',
            'allergies_status',
            'food_allergies',
            'foods_to_avoid',
            'meal_timing_notes',
            'nutrition_plan_status',
            'fifteen_day_nutrition_plan',
            'nutrition_plan_reviewed_by_name',
            'nutrition_plan_reviewed_at',
            'nutrition_plan_review_notes',
            'nutrition_onboarding_status',
            'nutrition_onboarding_started_at',
            'nutrition_onboarding_end_date',
            'nutrition_onboarding_checkins',
            'nutrition_followup_opt_in',
            'nutrition_followup_task_id',
            'nutrition_consultation_booked',
            'nutrition_paid_membership',
            'reassessment_interval_weeks',
            # Phase 3: Motivational Discovery, Objection Guide & CRM Sales Outcomes
            'motivation_why',
            'past_attempts_summary',
            'readiness_stage',
            'goal_discovery_answers',
            'primary_objection',
            'objection_notes',
            'objection_guide',
            'sales_outcome',
            'sales_outcome_notes',
            'sales_outcome_recorded_by_name',
            'sales_outcome_recorded_at',
            'sales_followup_date',
            'sales_followup_task_id',
            # Phase 4 Enhancement: Commitment Engine
            'commitment_status',
            'commitment_summary',
            'commitment_reviewed_by_name',
            'commitment_reviewed_at',
            # Media
            'photos',
            'photo_front_url',
            'photo_side_url',
            # Timestamps
            'created_at',
            'updated_at',
            'reviewed_at',
        ]

    def get_branch_detail(self, obj) -> dict:
        if obj.branch:
            return {'id': str(obj.branch.id), 'name': obj.branch.name}
        return None

    def get_masked_phone(self, obj) -> str:
        req = self.context.get('request')
        return mask_phone_if_restricted(req, obj.member_phone)

    def get_vitals(self, obj) -> dict:
        return {
            'height_cm': float(obj.measured_height_cm) if obj.measured_height_cm else None,
            'weight_kg': float(obj.measured_weight_kg) if obj.measured_weight_kg else None,
            'waist_cm': float(obj.waist_circumference_cm) if obj.waist_circumference_cm else None,
            'resting_hr': obj.resting_heart_rate_bpm,
            'resting_bp': obj.resting_blood_pressure,
            'bmi': float(obj.calculated_bmi) if obj.calculated_bmi else None,
            'rmr_kcal': obj.bmr_rmr_kcal,
            'tdee_kcal': obj.tdee_kcal,
            'daily_calorie_target': obj.daily_calorie_target,
            'macros': obj.nutrition_macros or {},
            'disclaimers': {
                'bmi': 'BMI is a screening metric, not a direct measure of body fat or muscularity.',
                'rmr': 'Estimated via Mifflin-St Jeor formula with physical activity multiplier.',
            },
        }

    def get_functional_tests(self, obj) -> dict:
        return obj.functional_tests_payload or {}

    def get_capability_matrix(self, obj) -> dict:
        return obj.capability_matrix or {}

    def get_symptoms_and_safety_events(self, obj) -> dict:
        return obj.symptoms_and_safety_events or {}

    def get_recommended_package(self, obj) -> dict:
        rec_pkg = obj.recommended_package
        if not rec_pkg:
            return None
        rec_price = None
        rec_sessions = None
        ver = obj.recommended_package_version or rec_pkg.get_active_version()
        if ver:
            p = ver.prices.filter(status='ACTIVE').first()
            if p:
                rec_price = float(p.total_price)
            for e in ver.entitlement_definitions.filter(status='ACTIVE'):
                if e.entitlement_type in ['HOME_BRANCH_SESSION', 'CLASS_SESSION', 'PERSONAL_TRAINING_SESSION', 'OPEN_ACCESS']:
                    rec_sessions = 365 if e.is_unlimited else int(e.allocated_units or 0)

        return {
            'id': str(rec_pkg.id),
            'name': rec_pkg.name,
            'session_units': rec_sessions or 72,
            'price': rec_price or 0,
            'reason': obj.recommendation_reason,
        }

    def get_alternatives(self, obj) -> list:
        return obj.alternative_packages_payload or []

    def get_signed_off_by_name(self, obj) -> str:
        if obj.coach_signed_off_by:
            return f"{obj.coach_signed_off_by.first_name} {obj.coach_signed_off_by.last_name}".strip()
        return ''

    def get_nutrition_plan_reviewed_by_name(self, obj) -> str:
        u = getattr(obj, 'nutrition_plan_reviewed_by', None)
        if not u:
            return ''
        return f"{u.first_name} {u.last_name}".strip() or u.email

    def get_objection_guide(self, obj) -> list:
        from .services_assessment_sales import get_objection_guide
        return get_objection_guide(obj)

    def get_sales_outcome_recorded_by_name(self, obj) -> str:
        u = getattr(obj, 'sales_outcome_recorded_by', None)
        if not u:
            return ''
        return f"{u.first_name} {u.last_name}".strip() or u.email

    def get_commitment_status(self, obj) -> str:
        from .services_assessment_commitment import get_effective_commitment_status
        db_alias = getattr(getattr(obj, '_state', None), 'db', None) or 'default'
        return get_effective_commitment_status(obj, db_alias=db_alias)

    def get_commitment_reviewed_by_name(self, obj) -> str:
        u = getattr(obj, 'commitment_reviewed_by', None)
        if not u:
            return ''
        return f"{u.first_name} {u.last_name}".strip() or u.email

    def get_package_selected_by_name(self, obj) -> str:
        u = getattr(obj, 'package_selected_by', None)
        if not u:
            return ''
        return f"{u.first_name} {u.last_name}".strip() or u.email

    def get_medical_clearance_document_url(self, obj) -> str | None:
        doc = getattr(obj, 'medical_clearance_document', None)
        if doc:
            return build_signed_media_url(doc.name)
        return None

    def get_medical_clearance_updated_by_name(self, obj) -> str:
        u = getattr(obj, 'medical_clearance_updated_by', None)
        if not u:
            return ''
        return f"{u.first_name} {u.last_name}".strip() or u.email

    def get_photo_front_url(self, obj) -> str:
        if obj.photo_front:
            return build_signed_media_url(obj.photo_front.name)
        return obj.photo_front_url or ''

    def get_photo_side_url(self, obj) -> str:
        if obj.photo_side:
            return build_signed_media_url(obj.photo_side.name)
        return obj.photo_side_url or ''

    def get_photos(self, obj) -> dict:
        """
        All four capture views. photo_front_url and photo_side_url above predate the
        four-view capture and only ever expose two of them, so the back and left profiles
        were invisible to the client.

        A view with no image is null rather than an empty string, so the UI can tell
        "not captured" apart from "captured but unreadable".
        """
        def url_for(field, fallback):
            if field:
                return build_signed_media_url(field.name)
            return fallback or None

        return {
            'front': url_for(obj.photo_front, obj.photo_front_url),
            'back': url_for(obj.photo_back, obj.photo_back_url),
            'left': url_for(obj.photo_side_left, obj.photo_side_left_url),
            'right': url_for(obj.photo_side_right, obj.photo_side_right_url)
                     or url_for(obj.photo_side, obj.photo_side_url),
        }


class MemberAssessmentWriteSerializer(serializers.ModelSerializer):
    user_profile_id = serializers.UUIDField(required=False, allow_null=True)
    lead_id = serializers.UUIDField(required=False, allow_null=True)
    branch_id = serializers.UUIDField(required=False, allow_null=True)
    previous_assessment_id = serializers.UUIDField(required=False, allow_null=True)
    package_id = serializers.UUIDField(required=False, allow_null=True)

    def to_internal_value(self, data):
        if hasattr(data, '_mutable'):
            data = data.copy()
        elif isinstance(data, dict):
            data = dict(data)

        # Parse JSON-encoded health_screening only for plain dicts (QueryDict is parsed natively by DRF JSONField)
        if not hasattr(data, 'getlist'):
            hs = data.get('health_screening')
            if isinstance(hs, str) and hs.strip():
                import json
                try:
                    data['health_screening'] = json.loads(hs)
                except (ValueError, TypeError):
                    pass

        # Normalize biological sex choices ('M', 'm', 'male' -> 'MALE')
        sex = data.get('member_sex')
        if not sex:
            data['member_sex'] = ''
        else:
            s = str(sex).strip().upper()
            if s in ('M', 'MALE'):
                data['member_sex'] = 'MALE'
            elif s in ('F', 'FEMALE'):
                data['member_sex'] = 'FEMALE'
            elif s == 'OTHER':
                data['member_sex'] = 'OTHER'
            else:
                data['member_sex'] = 'UNDISCLOSED'

        # Normalize assessment type
        atype = data.get('assessment_type')
        if atype == 'REASSESSMENT':
            data['assessment_type'] = 'MONTHLY'
        elif atype == 'PROGRESS_CHECK':
            data['assessment_type'] = 'QUARTERLY'

        # Normalize training style
        style = data.get('preferred_training_style')
        if style == 'HIIT_BOOTCAMP':
            data['preferred_training_style'] = 'BOOTCAMP'
        elif style == 'HYBRID':
            data['preferred_training_style'] = 'MIXED'

        # Normalize training experience
        exp = data.get('training_experience')
        if exp == 'ATHLETE':
            data['training_experience'] = 'ADVANCED'

        return super().to_internal_value(data)

    class Meta:
        model = MemberAssessment
        fields = [
            'user_profile_id',
            'lead_id',
            'branch_id',
            'previous_assessment_id',
            'package_id',
            'agreed_first_milestone',
            'goal_review_date',
            'target_weight_kg',
            'member_date_of_birth',
            'member_sex',
            'consent_image_generation',
            'assessment_type',
            'member_name',
            'member_phone',
            'training_experience',
            'current_activity_level',
            'preferred_training_style',
            'target_goal',
            'stated_goal_outcome',
            'target_metric',
            'baseline_value',
            'target_value',
            'target_unit',
            'target_timeline_months',
            'target_timeline_weeks',
            'weekly_frequency_days',
            'perceived_barrier',
            'member_confidence_score',
            'user_notes',
            'health_screening',
            'screening_outcome',
            'screening_coach_notes',
            'medical_clearance_reason',
            'measured_height_cm',
            'measured_weight_kg',
            'waist_circumference_cm',
            'resting_heart_rate_bpm',
            'resting_blood_pressure',
            'functional_tests_payload',
            'symptoms_and_safety_events',
            'consent_body_measurements',
            'consent_movement_photos',
            'consent_ai_analysis',
            'consent_secondary_use',
            'consent_notice_version',
            'coach_strengths',
            'coach_areas_to_develop',
            'workout_prescription',
            'diet_prescription',
            'dietary_preference',
            'allergies_status',
            'food_allergies',
            'foods_to_avoid',
            'meal_timing_notes',
            'nutrition_followup_opt_in',
            'motivation_why',
            'past_attempts_summary',
            'readiness_stage',
            'goal_discovery_answers',
            'primary_objection',
            'objection_notes',
        ]


class AssessmentSalesOutcomeSerializer(serializers.Serializer):
    sales_outcome = serializers.ChoiceField(
        choices=[c[0] for c in MemberAssessment.SALES_OUTCOME_CHOICES]
    )
    primary_objection = serializers.ChoiceField(
        choices=[c[0] for c in MemberAssessment.OBJECTION_CHOICES],
        required=False,
        default='NONE',
    )
    objection_notes = serializers.CharField(required=False, allow_blank=True, default='')
    sales_outcome_notes = serializers.CharField(required=False, allow_blank=True, default='')
    followup_date = serializers.DateField(required=False, allow_null=True, default=None)


class NutritionPlanReviewSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=['APPROVED', 'NEEDS_CHANGES'])
    review_notes = serializers.CharField(required=False, allow_blank=True, default='')


class NutritionOnboardingLifecycleSerializer(serializers.Serializer):
    target_status = serializers.ChoiceField(
        choices=['OFFERED', 'ACCEPTED', 'ACTIVE', 'COMPLETED', 'DECLINED', 'CANCELLED'],
        required=False,
        allow_null=True,
    )
    checkin_note = serializers.CharField(required=False, allow_blank=True, default='')
    checkin_day = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=15)
    followup_opt_in = serializers.BooleanField(required=False, allow_null=True, default=None)
    consultation_booked = serializers.BooleanField(required=False, allow_null=True, default=None)
    paid_membership_id = serializers.UUIDField(required=False, allow_null=True, default=None)


class TimelineEstimatePreviewSerializer(serializers.Serializer):
    """Validates non-mutating timeline estimate preview requests from Step 5 (Goals)."""
    target_goal = serializers.CharField(max_length=40, required=False, default='POSTURE_ALIGNMENT')
    current_weight_kg = serializers.FloatField(required=False, allow_null=True, min_value=20, max_value=350)
    target_weight_kg = serializers.FloatField(required=False, allow_null=True, min_value=20, max_value=350)
    current_height_cm = serializers.FloatField(required=False, allow_null=True, min_value=80, max_value=260)
    current_waist_cm = serializers.FloatField(required=False, allow_null=True, min_value=30, max_value=250)
    activity_level = serializers.CharField(max_length=30, required=False, allow_blank=True, default='MODERATELY_ACTIVE')
    age_years = serializers.IntegerField(required=False, allow_null=True, min_value=5, max_value=120)
    member_sex = serializers.CharField(max_length=20, required=False, allow_blank=True, default='')
    tdee_kcal = serializers.IntegerField(required=False, allow_null=True, min_value=500, max_value=10000)
    daily_calorie_target = serializers.IntegerField(required=False, allow_null=True, min_value=500, max_value=10000)
    screening_outcome = serializers.CharField(max_length=35, required=False, allow_blank=True, default='')
    health_screening = serializers.JSONField(required=False, default=dict)
    target_metric = serializers.CharField(max_length=40, required=False, allow_blank=True, default='')
    baseline_value = serializers.FloatField(required=False, allow_null=True)
    target_value = serializers.FloatField(required=False, allow_null=True)
    target_unit = serializers.CharField(max_length=20, required=False, allow_blank=True, default='')
    weekly_frequency_days = serializers.IntegerField(required=False, default=3, min_value=1, max_value=7)
    committed_weeks = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=260)


class AssessmentLeadIntakeSerializer(serializers.Serializer):
    """Validates walk-in / non-member details to register a CRM Lead from assessment intake."""
    full_name = serializers.CharField(max_length=150)
    phone = serializers.CharField(max_length=32)
    email = serializers.EmailField(required=False, allow_blank=True, default='')
    gender = serializers.CharField(max_length=30, required=False, allow_blank=True, default='')
    date_of_birth = serializers.DateField(required=False, allow_null=True, default=None)
    branch_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    fitness_goal = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    notes = serializers.CharField(max_length=1000, required=False, allow_blank=True, default='')


class AssessmentApprovalSerializer(serializers.Serializer):
    """
    What the coach submits at sign-off.

    The two names are typed confirmations, not drawn signatures: a name with a timestamp and
    the authenticated user who recorded it is what the studio can stand behind, and it avoids
    storing an image of someone's signature.
    """
    coach_notes = serializers.CharField(required=False, allow_blank=True, default='')
    member_acknowledgement_name = serializers.CharField(required=False, allow_blank=True, default='')
    coach_sign_off_name = serializers.CharField(required=False, allow_blank=True, default='')
    agreed_first_milestone = serializers.CharField(required=False, allow_blank=True, default='')
    goal_review_date = serializers.DateField(required=False, allow_null=True)
    workout_prescription = serializers.CharField(required=False, allow_blank=True, default='')
    diet_prescription = serializers.CharField(required=False, allow_blank=True, default='')
    reassessment_interval_weeks = serializers.IntegerField(required=False, default=6)
    send_whatsapp = serializers.BooleanField(required=False, default=False)


class MemberAssessmentPortalReportSerializer(serializers.ModelSerializer):
    """
    Member-safe assessment report for the Member Portal (Phase 4A).
    Exposes approved results, goal roadmap, transformation preview, approved 15-day
    nutrition plan, daily targets, personal commitments, and upcoming reassessment date.
    Explicitly excludes internal staff/CRM/objection/budget/review-note fields.
    """
    assessment_type_display = serializers.CharField(source='get_assessment_type_display', read_only=True)
    target_goal_display = serializers.CharField(source='get_target_goal_display', read_only=True)
    branch_name = serializers.SerializerMethodField()
    conducted_by_name = serializers.SerializerMethodField()
    vitals = serializers.SerializerMethodField()
    capability_matrix = serializers.SerializerMethodField()
    timeline_estimate = serializers.SerializerMethodField()
    transformation = serializers.SerializerMethodField()
    fifteen_day_nutrition_plan = serializers.SerializerMethodField()
    goal_discovery_answers = serializers.SerializerMethodField()
    recommended_package = serializers.SerializerMethodField()
    commitment_status = serializers.SerializerMethodField()
    commitment_summary = serializers.SerializerMethodField()

    class Meta:
        model = MemberAssessment
        fields = [
            'id',
            'status',
            'assessment_type',
            'assessment_type_display',
            'member_name',
            'branch_name',
            'conducted_by_name',
            'reviewed_at',
            'created_at',
            # Fitness assessment results
            'vitals',
            'posture_score',
            'capability_matrix',
            # Personalized goal roadmap
            'target_goal',
            'target_goal_display',
            'stated_goal_outcome',
            'weekly_frequency_days',
            'target_timeline_weeks',
            'timeline_estimate',
            # Transformation preview
            'consent_image_generation',
            'transformation_status',
            'transformation',
            # Daily nutrition targets & approved 15-day plan
            'dietary_preference',
            'daily_calorie_target',
            'nutrition_macros',
            'nutrition_plan_status',
            'fifteen_day_nutrition_plan',
            # Personal fitness commitments
            'motivation_why',
            'perceived_barrier',
            'past_attempts_summary',
            'goal_discovery_answers',
            'agreed_first_milestone',
            'goal_review_date',
            'recommended_package',
            # Upcoming reassessment date
            'reassessment_interval_weeks',
            'reassessment_due_date',
            # Phase 4 Enhancement: Approved commitment summary
            'commitment_status',
            'commitment_summary',
        ]

    def get_branch_name(self, obj) -> str:
        return obj.branch.name if obj.branch_id and obj.branch else ''

    def get_conducted_by_name(self, obj) -> str:
        u = getattr(obj, 'conducted_by_trainer', None)
        if not u:
            return ''
        return f"{u.first_name or ''} {u.last_name or ''}".strip() or u.email

    def get_vitals(self, obj) -> dict:
        bmi_val = None
        if getattr(obj, 'calculated_bmi', None) is not None:
            bmi_val = float(obj.calculated_bmi)
        elif getattr(obj, 'measured_height_cm', None) and getattr(obj, 'measured_weight_kg', None):
            h_m = float(obj.measured_height_cm) / 100.0
            if h_m > 0:
                bmi_val = round(float(obj.measured_weight_kg) / (h_m ** 2), 1)
        return {
            'height_cm': float(obj.measured_height_cm) if obj.measured_height_cm is not None else None,
            'weight_kg': float(obj.measured_weight_kg) if obj.measured_weight_kg is not None else None,
            'waist_cm': float(obj.waist_circumference_cm) if obj.waist_circumference_cm is not None else None,
            'bmi': bmi_val,
            'resting_hr_bpm': obj.resting_heart_rate_bpm,
            'resting_bp': obj.resting_blood_pressure or '',
        }

    def get_capability_matrix(self, obj) -> dict:
        return obj.capability_matrix or {}

    def get_timeline_estimate(self, obj):
        if obj.timeline_snapshot:
            return obj.timeline_snapshot
        try:
            from .services_assessment_timeline import timeline_for_assessment
            return timeline_for_assessment(obj, getattr(obj, 'previous_assessment', None))
        except Exception:
            return None

    def get_transformation(self, obj):
        if not obj.consent_image_generation:
            return None
        from .services_transformation import is_transformation_stale

        payload = dict(obj.transformation_payload or {})
        is_gen = bool(payload.get('is_generative', False))
        allowed_statuses = ('APPROVED',) if is_gen else ('APPROVED', 'COMPLETED')
        if obj.transformation_status not in allowed_statuses or is_transformation_stale(obj):
            return None

        milestones = payload.get('milestones')
        sanitized_milestones = {}
        if isinstance(milestones, dict):
            for key, val in milestones.items():
                if not isinstance(val, dict) or not val.get('url'):
                    continue
                raw = str(val['url'])
                rel = raw[len('/media/'):] if raw.startswith('/media/') else (raw[len('media/'):] if raw.startswith('media/') else raw)
                rel = rel.split('?')[0]
                sanitized_milestones[key] = {
                    'id': val.get('id'),
                    'order': val.get('order'),
                    'offset_days': val.get('offset_days'),
                    'label': val.get('label'),
                    'title': val.get('title'),
                    'visual_stage': val.get('visual_stage'),
                    'badge_label': val.get('badge_label') or (
                        'AI-generated illustration · Reviewed' if is_gen else 'Quick Preview · Silhouette Morph'
                    ),
                    'is_prediction': False,
                    'url': build_signed_media_url(rel),
                }
        return {
            'status': obj.transformation_status,
            'is_generative': is_gen,
            'generated_at': obj.transformation_generated_at.isoformat() if obj.transformation_generated_at else None,
            'disclaimer': payload.get('disclosure') or payload.get('disclaimer') or (
                'AI-generated visualization for illustrative purposes only. Actual fitness results and appearance may vary.'
            ),
            'milestones': sanitized_milestones,
        }

    def get_fifteen_day_nutrition_plan(self, obj):
        if obj.nutrition_plan_status != 'APPROVED':
            return None
        return obj.fifteen_day_nutrition_plan or None

    def get_goal_discovery_answers(self, obj) -> dict:
        answers = dict(obj.goal_discovery_answers or {})
        answers.pop('budget_comfort', None)
        return answers

    def get_recommended_package(self, obj):
        pkg = getattr(obj, 'recommended_package', None)
        if not pkg:
            return None
        return {
            'id': str(pkg.id),
            'name': pkg.name,
            'reason': obj.recommendation_reason or '',
        }

    def get_commitment_status(self, obj) -> str:
        from .services_assessment_commitment import get_effective_commitment_status
        db_alias = getattr(getattr(obj, '_state', None), 'db', None) or 'default'
        return get_effective_commitment_status(obj, db_alias=db_alias)

    def get_commitment_summary(self, obj):
        if self.get_commitment_status(obj) != 'APPROVED':
            return None
        return obj.commitment_summary or None


class CommitmentReviewSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=['APPROVED', 'DRAFT'])
    personalized_headline = serializers.CharField(required=False, allow_blank=True, max_length=240)
    personal_why_message = serializers.CharField(required=False, allow_blank=True, max_length=800)
    transformation_vision_message = serializers.CharField(required=False, allow_blank=True, max_length=800)


class CommitmentPresentationEventSerializer(serializers.Serializer):
    event_type = serializers.ChoiceField(
        choices=[
            'COMMITMENT_PRESENTED',
            'MEMBERSHIP_EXPLORED',
            'CONSULTATION_REQUESTED',
            'START_DATE_DISCUSSED',
        ]
    )
    note = serializers.CharField(required=False, allow_blank=True, default='', max_length=500)


class AssessmentSelectPackageSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=['AUTO', 'MANUAL', 'NONE'])
    package_id = serializers.UUIDField(required=False, allow_null=True)
    selection_reason = serializers.CharField(required=False, allow_blank=True, default='', max_length=500)
