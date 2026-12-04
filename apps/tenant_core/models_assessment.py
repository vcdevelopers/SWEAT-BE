"""
apps/tenant_core/models_assessment.py — Functional Fitness & Movement Assessment Engine.

Purpose:
Establish the member's current functional fitness, movement capability, cardiovascular endurance,
mobility, balance and strength, then personalize training, nutrition targets, and track progress.

17-Section Comprehensive Framework:
- Section 1: Member Profile & Training Baseline
- Section 2: Health Readiness & Safety Screening (PAR-Q)
- Section 3: Baseline Body & Vital Measurements + RMR/TDEE
- Sections 4-11: Standardized Movement Battery (Lower, Upper, Core, Balance, Mobility, Cardio)
- Sections 12-14: Member Goals, Nutrition Targets & Capability Matrix
- Sections 15-17: Reassessment, Consents & Audit
"""

import uuid
import secrets
from datetime import timedelta
from decimal import Decimal
from django.db import models
from django.utils import timezone
from .models_org import Organization, Branch
from .models_users import TenantUser
from .models_crm import UserProfile, Lead
from .models_catalog import Program, Package, PackageVersion
from .models_memberships import Membership, MembershipEntitlement


def _generate_session_code():
    """Generates a friendly 6-digit numeric pairing code for studio screen casting."""
    return str(secrets.randbelow(900000) + 100000)


PAIRING_CODE_TTL = timedelta(hours=4)


def _default_pairing_code_expiry():
    """Expiry for a new pairing code; the code stops working after this time."""
    return timezone.now() + PAIRING_CODE_TTL


class MemberAssessment(models.Model):
    """
    Standardized Functional Fitness & Movement Assessment record.
    """
    ASSESSMENT_TYPE_CHOICES = [
        ('INITIAL', 'Initial Baseline Assessment'),
        ('MONTHLY', 'Monthly Progress Evaluation'),
        ('QUARTERLY', 'Quarterly Milestone Review'),
        ('POST_PROGRAM', 'Post-Program Outcome Assessment'),
        ('RETURN_TO_TRAINING', 'Return After Break / Rehabilitation'),
    ]

    TRAINING_EXPERIENCE_CHOICES = [
        ('BEGINNER', 'Beginner (New to consistent exercise)'),
        ('RETURNING', 'Returning after a break / injury'),
        ('INTERMEDIATE', 'Intermediate (1-2 years regular training)'),
        ('ADVANCED', 'Advanced / Athletic'),
    ]

    ACTIVITY_LEVEL_CHOICES = [
        ('SEDENTARY', 'Mostly Sedentary (Desk work, minimal exercise)'),
        ('LIGHTLY_ACTIVE', 'Lightly Active (1-2 days/week light exercise)'),
        ('MODERATELY_ACTIVE', 'Moderately Active (3-4 days/week training)'),
        ('HIGHLY_ACTIVE', 'Highly Active (5+ days/week intense exercise/sports)'),
    ]

    TRAINING_STYLE_CHOICES = [
        ('PILATES', 'Reformer Pilates (Core & Spine focus)'),
        ('BOOTCAMP', 'HIIT Bootcamp & Conditioning'),
        ('STRENGTH', 'Strength & Hypertrophy'),
        ('FUNCTIONAL', 'Functional Fitness & Longevity'),
        ('MIXED', 'Mixed Studio Training'),
    ]

    GOAL_CHOICES = [
        ('FAT_LOSS', 'Fat Loss & Leanness'),
        ('WEIGHT_GAIN', 'Weight Gain'),
        ('MUSCLE_BUILDING', 'Muscle Building & Hypertrophy'),
        ('ABDOMINAL_DEFINITION', 'Abdominal Definition & Core Tone'),
        ('BODY_RECOMPOSITION', 'Body Recomposition'),
        ('POSTURE_ALIGNMENT', 'Posture & Spine Alignment'),
        ('HYPERTROPHY_GLUTES', 'Lower Body & Glutes Toning'),
        ('STRENGTH_CONDITIONING', 'Strength & Conditioning'),
        ('ENDURANCE', 'Endurance & Stamina'),
        ('ATHLETIC_PERFORMANCE', 'Athletic Performance & Stamina'),
        ('MOBILITY_LONGEVITY', 'Mobility, Flexibility & Healthy Ageing'),
        ('GENERAL_FITNESS', 'General Health & Wellbeing'),
        ('CUSTOM', 'Custom Measurable Goal'),
    ]

    SCREENING_OUTCOME_CHOICES = [
        ('CLEARED', 'Cleared to proceed with non-clinical assessment'),
        ('PROCEED_WITH_MODIFICATIONS', 'Proceed only with selected modifications'),
        ('DEFER_MEDICAL_CLEARANCE', 'Defer pending medical / physician guidance'),
        ('STOPPED_SAFETY_CONCERNS', 'Stopped due to symptoms or safety concerns'),
    ]

    STATUS_CHOICES = [
        ('DRAFT', 'Draft / Intake In Progress'),
        ('TESTING', 'Physical Testing In Progress'),
        ('PENDING_REVIEW', 'Pending Coach / Admin Approval'),
        ('APPROVED', 'Approved by Coach (Completed)'),
        ('REJECTED', 'Reshoot / Reassessment Requested'),
        ('DEFERRED', 'Deferred Pending Medical Clearance / Clarification'),
        ('CANCELLED', 'Cancelled Due to Symptoms or Safety Concerns'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, null=True, blank=True, related_name='member_assessments')
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT, null=True, blank=True, related_name='member_assessments')

    # Subject (Member or Lead)
    user_profile = models.ForeignKey(UserProfile, on_delete=models.PROTECT, null=True, blank=True, related_name='assessments')
    lead = models.ForeignKey(Lead, on_delete=models.PROTECT, null=True, blank=True, related_name='assessments')
    member_name = models.CharField(max_length=150, blank=True, default='')
    member_phone = models.CharField(max_length=30, blank=True, default='')

    # Assessor (Coach conducting the session)
    conducted_by_trainer = models.ForeignKey(
        TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='conducted_assessments'
    )

    # Entitlement Gating (Optional)
    membership = models.ForeignKey(Membership, on_delete=models.SET_NULL, null=True, blank=True, related_name='assessments')
    assessment_entitlement = models.ForeignKey(
        MembershipEntitlement, on_delete=models.SET_NULL, null=True, blank=True, related_name='assessments'
    )
    previous_assessment = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='follow_up_assessments',
        help_text="Link to previous baseline or reassessment for like-for-like comparison"
    )

    # =========================================================================
    # SECTION 1: MEMBER PROFILE & BASELINE CLASSIFICATION
    # =========================================================================
    # Section 1 demographics. Age and sex are not cosmetic here: the Mifflin-St Jeor equation
    # that produces RMR/TDEE takes both, so a missing value changes the calorie target.
    SEX_CHOICES = [
        ('FEMALE', 'Female'),
        ('MALE', 'Male'),
        ('OTHER', 'Other / self-described'),
        ('UNDISCLOSED', 'Prefer not to say'),
    ]

    member_date_of_birth = models.DateField(null=True, blank=True)
    member_age_years = models.PositiveIntegerField(null=True, blank=True, help_text="Derived from date of birth at assessment time")
    member_sex = models.CharField(max_length=20, choices=SEX_CHOICES, blank=True, default='', help_text="Used only for the metabolic estimation equation")
    assessment_date = models.DateField(null=True, blank=True, help_text="Date the assessment was conducted, if backdated from created_at")

    assessment_type = models.CharField(max_length=30, choices=ASSESSMENT_TYPE_CHOICES, default='INITIAL')
    training_experience = models.CharField(max_length=30, choices=TRAINING_EXPERIENCE_CHOICES, default='BEGINNER')
    current_activity_level = models.CharField(max_length=30, choices=ACTIVITY_LEVEL_CHOICES, default='MODERATELY_ACTIVE')
    preferred_training_style = models.CharField(max_length=30, choices=TRAINING_STYLE_CHOICES, default='PILATES')

    # Goals & Outcomes
    target_goal = models.CharField(max_length=40, choices=GOAL_CHOICES, default='POSTURE_ALIGNMENT')
    stated_goal_outcome = models.TextField(null=True, blank=True, help_text="Member's own words of what they want to achieve")
    target_metric = models.CharField(max_length=40, blank=True, default='', help_text="Measurable target metric key (e.g. weight_kg, waist_cm, reps, duration_sec)")
    baseline_value = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True, help_text="Baseline value for the chosen target_metric")
    target_value = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True, help_text="Goal target value for the chosen target_metric")
    target_unit = models.CharField(max_length=20, blank=True, default='', help_text="Unit for target_value (e.g. kg, cm, reps, sec, km)")
    timeline_snapshot = models.JSONField(default=dict, blank=True, help_text="Frozen timeline estimate & milestones captured at approval")
    target_timeline_months = models.PositiveIntegerField(default=3, help_text="Committed duration in months")
    target_timeline_weeks = models.PositiveIntegerField(default=12, help_text="Committed duration in weeks")
    weekly_frequency_days = models.PositiveIntegerField(default=3, help_text="Planned workout days per week")
    perceived_barrier = models.CharField(max_length=150, null=True, blank=True, help_text="Time, confidence, previous injury, etc.")
    member_confidence_score = models.PositiveIntegerField(default=8, help_text="1 to 10 scale")
    user_notes = models.TextField(null=True, blank=True, help_text="Additional intake notes")

    # =========================================================================
    # SECTION 2: READINESS, HEALTH & SAFETY SCREENING (PAR-Q)
    # =========================================================================
    health_screening = models.JSONField(
        default=dict,
        blank=True,
        help_text="Responses to 10 readiness questions: feeling_well, chest_pain, fainting, breathlessness, pain, injury, surgery, etc."
    )
    screening_outcome = models.CharField(max_length=35, choices=SCREENING_OUTCOME_CHOICES, default='CLEARED')
    screening_coach_notes = models.TextField(null=True, blank=True, help_text="Restrictions, modifications, or physician follow-up")
    medical_clearance_reason = models.TextField(
        blank=True, default='',
        help_text="Reason documented when overriding a deferred/stopped assessment to cleared or modified"
    )
    medical_clearance_document = models.FileField(
        upload_to='assessments/clearances/%Y/%m/', null=True, blank=True,
        help_text="Optional doctor NOC, medical clearance letter, or signed member agreement"
    )
    medical_clearance_updated_by = models.ForeignKey(
        TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    medical_clearance_updated_at = models.DateTimeField(null=True, blank=True)

    # =========================================================================
    # SECTION 3: BASELINE BODY, VITALS & METABOLIC ESTIMATES
    # =========================================================================
    measured_height_cm = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    measured_weight_kg = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    waist_circumference_cm = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    # Module specification section A: capture the target alongside the current weight, so the
    # timeline has something concrete to estimate toward rather than a vague goal.
    target_weight_kg = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    resting_heart_rate_bpm = models.PositiveIntegerField(null=True, blank=True)
    resting_blood_pressure = models.CharField(max_length=20, null=True, blank=True, help_text="e.g. 120/80")

    # Derived Body Composition
    calculated_bmi = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    estimated_body_fat_pct = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    skeletal_muscle_kg = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    waist_to_hip_ratio = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)

    # Metabolic & Nutrition Targets
    bmr_rmr_kcal = models.PositiveIntegerField(null=True, blank=True, help_text="Resting Metabolic Rate in kcal/day (Mifflin-St Jeor)")
    tdee_kcal = models.PositiveIntegerField(null=True, blank=True, help_text="Total Daily Energy Expenditure in kcal/day")
    daily_calorie_target = models.PositiveIntegerField(null=True, blank=True, help_text="Calorie target with goal deficit/surplus")
    nutrition_macros = models.JSONField(
        default=dict,
        blank=True,
        help_text="Personalized macros: protein_g, carbs_g, fat_g, fiber_g, hydration_liters, guidelines"
    )
    measurement_metadata = models.JSONField(default=dict, blank=True, help_text="Source per metric: measured/calculated/estimated")

    # =========================================================================
    # SECTIONS 4–11: FUNCTIONAL MOVEMENT & PERFORMANCE BATTERY (FAST-LOGGED)
    # =========================================================================
    functional_tests_payload = models.JSONField(
        default=dict,
        blank=True,
        help_text="Results across Lower Body, Upper Body, Core, Balance, Mobility, and Cardio test batteries"
    )
    symptoms_and_safety_events = models.JSONField(
        default=dict,
        blank=True,
        help_text="Decoupled adverse symptoms: pain location/severity, dizziness, dyspnea, stopping reason"
    )

    # Capability Matrix Summary (Section 13)
    capability_matrix = models.JSONField(
        default=dict,
        blank=True,
        help_text="Domain ratings: lower_body, upper_body, core, balance, mobility, cardio (Beginner/Developing/Established)"
    )

    # =========================================================================
    # CAMERA POSTURE & COMPUTER VISION
    # =========================================================================
    # Four standardised capture views (front, back, left profile, right profile).
    # `photo_side` is the legacy single-profile field, retained so historical rows keep
    # their image; new captures write the explicit left/right fields.
    photo_front = models.ImageField(upload_to='assessments/baseline/%Y/%m/', null=True, blank=True)
    photo_side = models.ImageField(upload_to='assessments/baseline/%Y/%m/', null=True, blank=True)
    photo_back = models.ImageField(upload_to='assessments/baseline/%Y/%m/', null=True, blank=True)
    photo_side_left = models.ImageField(upload_to='assessments/baseline/%Y/%m/', null=True, blank=True)
    photo_side_right = models.ImageField(upload_to='assessments/baseline/%Y/%m/', null=True, blank=True)
    photo_front_url = models.CharField(max_length=500, null=True, blank=True)
    photo_side_url = models.CharField(max_length=500, null=True, blank=True)
    photo_back_url = models.CharField(max_length=500, null=True, blank=True)
    photo_side_left_url = models.CharField(max_length=500, null=True, blank=True)
    photo_side_right_url = models.CharField(max_length=500, null=True, blank=True)

    # Posture metrics are computed from real pose keypoints. They stay NULL until a scan
    # succeeds — never pre-filled with a placeholder, so the UI can show "not assessed".
    posture_score = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True, help_text="0-100 posture score, derived from measured joint angles")
    shoulder_tilt_degrees = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    hip_tilt_degrees = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    forward_head_angle_degrees = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    lateral_shift_degrees = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True, help_text="Frontal-plane deviation of the body midline")
    cv_analysis_payload = models.JSONField(default=dict, blank=True, help_text="Per-view keypoints, derived angles and the assumptions behind them")

    # =========================================================================
    # BODY SCAN JOB (fal.ai SAM 3D Body)
    # =========================================================================
    SCAN_STATUS_CHOICES = [
        ('NOT_STARTED', 'No scan requested yet'),
        ('QUEUED', 'Queued for analysis'),
        ('PROCESSING', 'Analysis in progress'),
        ('COMPLETED', 'Analysis complete'),
        ('PARTIAL', 'Completed with some views unusable'),
        ('FAILED', 'Analysis failed'),
        ('UNAVAILABLE', 'Scan provider not configured'),
        ('SKIPPED_NO_CONSENT', 'Member did not consent to image analysis'),
    ]

    scan_status = models.CharField(max_length=30, choices=SCAN_STATUS_CHOICES, default='NOT_STARTED', db_index=True)
    scan_provider = models.CharField(max_length=50, blank=True, default='', help_text="e.g. fal.ai")
    scan_model = models.CharField(max_length=120, blank=True, default='', help_text="Exact model id used, recorded for reproducibility")
    scan_started_at = models.DateTimeField(null=True, blank=True)
    scan_completed_at = models.DateTimeField(null=True, blank=True)
    scan_error = models.TextField(null=True, blank=True)
    scan_capture_quality = models.JSONField(default=dict, blank=True, help_text="Per-view quality verdict: usable, warnings, reason when rejected")
    scan_raw_payload = models.JSONField(default=dict, blank=True, help_text="Provider response per view, minus large binaries")

    # Circumference estimates derived from the scan. Always estimates — tape measurements
    # live in the Section 3 fields and take precedence wherever both exist.
    estimated_waist_cm = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    estimated_hip_cm = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    estimated_chest_cm = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    estimated_shoulder_width_cm = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)

    # =========================================================================
    # REVEALED AFTER APPROVAL: PROGRAM, PACKAGE & NUTRITION PLAN
    # =========================================================================
    recommended_program = models.ForeignKey(
        Program, on_delete=models.SET_NULL, null=True, blank=True, related_name='assessments_recommended'
    )
    recommended_package = models.ForeignKey(
        Package, on_delete=models.SET_NULL, null=True, blank=True, related_name='assessments_recommended'
    )
    recommended_package_version = models.ForeignKey(
        PackageVersion, on_delete=models.SET_NULL, null=True, blank=True, related_name='assessments_recommended'
    )
    recommendation_reason = models.TextField(null=True, blank=True)
    alternative_packages_payload = models.JSONField(default=list, blank=True)

    # Recommendation Engine (R2-R5): override preservation & versioned snapshot
    PACKAGE_RECOMMENDATION_MODE_CHOICES = [
        ('AUTO', 'Automatic recommendation'),
        ('MANUAL', 'Manual coach selection'),
        ('NONE', 'No package selected'),
    ]
    package_recommendation_mode = models.CharField(
        max_length=16, choices=PACKAGE_RECOMMENDATION_MODE_CHOICES, default='AUTO'
    )
    package_selected_by = models.ForeignKey(
        TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    package_selected_at = models.DateTimeField(null=True, blank=True)
    package_selection_reason = models.TextField(blank=True, default='')
    package_recommendation_snapshot = models.JSONField(default=dict, blank=True)

    # Transformation Milestones (Shown on Studio TV display only after approval)
    month_1_image_url = models.CharField(max_length=500, null=True, blank=True)
    month_2_image_url = models.CharField(max_length=500, null=True, blank=True)
    month_3_image_url = models.CharField(max_length=500, null=True, blank=True)
    milestone_metadata = models.JSONField(default=dict, blank=True)

    # Transformation preview state. The payload records which renderer produced each
    # milestone, the waist change illustrated, and the pose-verification result that let it
    # be shown - so a coach can always answer "where did this picture come from".
    TRANSFORMATION_STATUS_CHOICES = [
        ('NOT_REQUESTED', 'Not requested'),
        ('NOT_GENERATED', 'Not generated'),
        ('QUEUED', 'Queued for generation'),
        ('GENERATING', 'Generating preview'),
        ('PROCESSING', 'Processing preview'),
        ('REVIEW_REQUIRED', 'Generated — awaiting staff review'),
        ('APPROVED', 'Reviewed and approved'),
        ('COMPLETED', 'Preview generated'),
        ('PARTIAL', 'Some milestones rejected by verification'),
        ('FAILED', 'Preview could not be produced'),
        ('STALE', 'Outdated — assessment facts changed'),
        ('REFUSED_NO_CONSENT', 'Member did not consent to a generated preview'),
    ]
    transformation_status = models.CharField(max_length=30, choices=TRANSFORMATION_STATUS_CHOICES, default='NOT_REQUESTED')
    transformation_payload = models.JSONField(default=dict, blank=True)
    transformation_generated_at = models.DateTimeField(null=True, blank=True)
    transformation_reviewed_by = models.ForeignKey(
        'TenantUser', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='reviewed_transformation_assessments',
    )
    transformation_reviewed_at = models.DateTimeField(null=True, blank=True)
    transformation_review_notes = models.TextField(blank=True, default='')

    # =========================================================================
    # COACH REVIEW & UNLOCK GATE
    # =========================================================================
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='DRAFT', db_index=True)
    reviewed_by_user = models.ForeignKey(
        TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='approved_assessments'
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    coach_strengths = models.TextField(null=True, blank=True)
    coach_areas_to_develop = models.TextField(null=True, blank=True)
    workout_prescription = models.TextField(null=True, blank=True)
    diet_prescription = models.TextField(null=True, blank=True)

    # =========================================================================
    # PHASE 2: 15-DAY NUTRITION ONBOARDING & REVIEWED STARTER GUIDANCE
    # =========================================================================
    DIETARY_PREFERENCE_CHOICES = [
        ('VEGETARIAN', 'Vegetarian'),
        ('NON_VEGETARIAN', 'Non-Vegetarian'),
        ('VEGAN', 'Vegan'),
        ('EGGETARIAN', 'Eggetarian'),
        ('OTHER', 'Other'),
    ]
    ALLERGY_STATUS_CHOICES = [
        ('UNKNOWN', 'Unknown / Not yet asked'),
        ('NONE_REPORTED', 'None reported'),
        ('HAS_ALLERGIES', 'Allergies or intolerances reported'),
    ]
    NUTRITION_PLAN_STATUS_CHOICES = [
        ('NOT_GENERATED', 'Not generated'),
        ('DRAFT', 'Draft (Pending review)'),
        ('REVIEW_REQUIRED', 'Review required before publication'),
        ('NEEDS_CHANGES', 'Needs changes'),
        ('APPROVED', 'Approved for sharing'),
        ('UNAVAILABLE', 'Unavailable (Missing required measurements)'),
    ]
    NUTRITION_ONBOARDING_STATUS_CHOICES = [
        ('NOT_OFFERED', 'Not offered'),
        ('OFFERED', 'Offered'),
        ('ACCEPTED', 'Accepted (Pending activation)'),
        ('ACTIVE', 'Active (15-day period running)'),
        ('COMPLETED', 'Completed'),
        ('DECLINED', 'Declined'),
        ('CANCELLED', 'Cancelled'),
    ]

    dietary_preference = models.CharField(max_length=30, choices=DIETARY_PREFERENCE_CHOICES, blank=True, default='')
    allergies_status = models.CharField(max_length=20, choices=ALLERGY_STATUS_CHOICES, default='UNKNOWN')
    food_allergies = models.JSONField(default=list, blank=True)
    foods_to_avoid = models.TextField(blank=True, default='')
    meal_timing_notes = models.TextField(blank=True, default='')

    nutrition_plan_status = models.CharField(max_length=30, choices=NUTRITION_PLAN_STATUS_CHOICES, default='NOT_GENERATED')
    fifteen_day_nutrition_plan = models.JSONField(default=dict, blank=True)
    nutrition_plan_reviewed_by = models.ForeignKey(
        TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    nutrition_plan_reviewed_at = models.DateTimeField(null=True, blank=True)
    nutrition_plan_review_notes = models.TextField(blank=True, default='')

    nutrition_onboarding_status = models.CharField(
        max_length=30, choices=NUTRITION_ONBOARDING_STATUS_CHOICES, default='NOT_OFFERED'
    )
    nutrition_onboarding_started_at = models.DateTimeField(null=True, blank=True)
    nutrition_onboarding_end_date = models.DateField(null=True, blank=True)
    nutrition_onboarding_checkins = models.JSONField(default=list, blank=True)
    nutrition_followup_opt_in = models.BooleanField(default=True)
    nutrition_followup_task_id = models.UUIDField(null=True, blank=True)
    nutrition_consultation_booked = models.BooleanField(default=False)
    nutrition_paid_membership = models.ForeignKey(
        Membership, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    whatsapp_dispatch_status = models.CharField(max_length=30, default='NOT_REQUESTED')
    reassessment_interval_weeks = models.PositiveIntegerField(default=6)

    # =========================================================================
    # PHASE 3: MOTIVATIONAL DISCOVERY, OBJECTION GUIDE & CRM SALES OUTCOMES
    # =========================================================================
    READINESS_STAGE_CHOICES = [
        ('EXPLORING', 'Exploring options'),
        ('READY_THIS_WEEK', 'Ready to start this week'),
        ('NEEDS_TIME', 'Needs time to decide'),
        ('PRICE_SENSITIVE', 'Budget / price sensitive'),
    ]
    OBJECTION_CHOICES = [
        ('NONE', 'No objection raised'),
        ('PRICE', 'Price / budget concern'),
        ('TIME', 'Time / schedule constraint'),
        ('COMMITMENT', 'Long-term commitment concern'),
        ('PAST_INJURY', 'Fear of injury / past setback'),
        ('NEEDS_SPOUSE_APPROVAL', 'Needs family / partner discussion'),
        ('OTHER', 'Other objection'),
    ]
    SALES_OUTCOME_CHOICES = [
        ('PENDING', 'Pending decision'),
        ('CONVERTED_MEMBERSHIP', 'Converted to membership'),
        ('PAYMENT_PENDING', 'Payment pending / link sent'),
        ('TRIAL_OR_CONSULT_BOOKED', 'Trial or consultation booked'),
        ('FOLLOW_UP_SCHEDULED', 'Follow-up scheduled'),
        ('DECLINED_PRICE', 'Declined — price'),
        ('DECLINED_TIMING', 'Declined — timing'),
        ('NOT_INTERESTED', 'Not interested'),
    ]

    motivation_why = models.TextField(blank=True, default='')
    past_attempts_summary = models.TextField(blank=True, default='')
    readiness_stage = models.CharField(
        max_length=30, choices=READINESS_STAGE_CHOICES, blank=True, default=''
    )
    goal_discovery_answers = models.JSONField(default=dict, blank=True)
    primary_objection = models.CharField(
        max_length=40, choices=OBJECTION_CHOICES, default='NONE'
    )
    objection_notes = models.TextField(blank=True, default='')
    sales_outcome = models.CharField(
        max_length=40, choices=SALES_OUTCOME_CHOICES, default='PENDING'
    )
    sales_outcome_notes = models.TextField(blank=True, default='')
    sales_outcome_recorded_by = models.ForeignKey(
        TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    sales_outcome_recorded_at = models.DateTimeField(null=True, blank=True)
    sales_followup_date = models.DateField(null=True, blank=True)
    sales_followup_task_id = models.UUIDField(null=True, blank=True)

    # =========================================================================
    # PHASE 4 ENHANCEMENT: PERSONALIZED TRANSFORMATION COMMITMENT ENGINE
    # =========================================================================
    COMMITMENT_STATUS_CHOICES = [
        ('NOT_GENERATED', 'Not generated'),
        ('DRAFT', 'Draft (Pending review)'),
        ('APPROVED', 'Approved for sharing'),
        ('STALE', 'Stale (Source facts changed; regenerate required)'),
    ]

    commitment_status = models.CharField(
        max_length=20, choices=COMMITMENT_STATUS_CHOICES, default='NOT_GENERATED', db_index=True
    )
    commitment_summary = models.JSONField(default=dict, blank=True)
    commitment_reviewed_by = models.ForeignKey(
        TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    commitment_reviewed_at = models.DateTimeField(null=True, blank=True)

    # Consents (Section 16 - Opt-in defaults to False)
    consent_body_measurements = models.BooleanField(default=False)
    consent_movement_photos = models.BooleanField(default=False)
    consent_ai_analysis = models.BooleanField(default=False)
    consent_secondary_use = models.BooleanField(default=False)
    # Generating a simulated image of a member's future body is a different act from
    # analysing their posture, so it carries its own opt-in. The module specification treats
    # the transformation preview as a separate consent, and without this one the pipeline
    # refuses to run.
    consent_image_generation = models.BooleanField(default=False)
    consent_notice_version = models.CharField(max_length=50, blank=True, default='')

    # Governance & Sign-Offs (Section 16)
    # Section 12 closes with a commitment the member and coach agree on, and a date to
    # revisit it. Without these the goal is a wish rather than a plan.
    agreed_first_milestone = models.CharField(max_length=255, blank=True, default='', help_text="The first concrete step the member and coach agreed on")
    goal_review_date = models.DateField(null=True, blank=True, help_text="When that milestone gets revisited")

    # The coach's overall note at approval. Distinct from screening_coach_notes, which is
    # about safety restrictions. approve_and_dispatch has always written to a `coach_notes`
    # attribute; until this field existed, that assignment was silently dropped on save.
    coach_notes = models.TextField(null=True, blank=True)

    # Section 16 sign-off. Names are captured as typed confirmations rather than drawn
    # signatures: a typed name with a timestamp and the user who recorded it is what the
    # studio can actually stand behind, and it avoids storing an image of a signature.
    member_acknowledgement_name = models.CharField(max_length=150, blank=True, default='')
    coach_sign_off_name = models.CharField(max_length=150, blank=True, default='')
    member_acknowledged_at = models.DateTimeField(null=True, blank=True)
    coach_signed_off_at = models.DateTimeField(null=True, blank=True)
    coach_signed_off_by = models.ForeignKey(
        TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='signed_off_assessments'
    )
    reassessment_due_date = models.DateField(null=True, blank=True)

    # Studio Screen Pairing
    pairing_code = models.CharField(max_length=10, default=_generate_session_code)
    pairing_code_expires_at = models.DateTimeField(default=_default_pairing_code_expiry)
    pairing_code_used_at = models.DateTimeField(null=True, blank=True)
    display_screen_connected = models.BooleanField(default=False)

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'member_assessments'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['organization', 'status'], name='idx_mbreval_org_st'),
            models.Index(fields=['user_profile', 'status'], name='idx_mbreval_usr_st'),
            models.Index(fields=['pairing_code'], name='idx_mbreval_pair_code'),
        ]

    def __str__(self):
        name = self.member_name or (self.user_profile.full_name if self.user_profile else 'Guest')
        return f"Functional Assessment for {name} ({self.get_status_display()})"


class AssessmentTestProgression(models.Model):
    """
    Section 14: Individual test progression record per movement pattern.
    Tracks difficulty variation, quality, symptoms, and coach advancement criteria.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, null=True, blank=True, related_name='assessment_progressions')
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT, null=True, blank=True, related_name='assessment_progressions')
    user_profile = models.ForeignKey(UserProfile, on_delete=models.CASCADE, related_name='assessment_progressions')
    assessment = models.ForeignKey(MemberAssessment, on_delete=models.SET_NULL, null=True, blank=True, related_name='progressions')

    exercise_name = models.CharField(max_length=100, help_text="e.g. Push-up, Squat, Plank, Single-leg balance")
    current_variation = models.CharField(max_length=100, help_text="e.g. Wall push-up, High-incline push-up")
    current_load_kg = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    current_assistance = models.CharField(max_length=100, blank=True, default='', help_text="e.g. Band tension or hands support")
    current_reps_or_duration = models.CharField(max_length=50, blank=True, default='', help_text="e.g. 12 reps, 45 seconds")
    movement_quality = models.CharField(max_length=50, blank=True, default='', help_text="e.g. Meets criteria, Needs cueing, Modified")
    reported_symptoms = models.TextField(blank=True, default='', help_text="Pain, discomfort, or adverse sensations")
    next_progression_target = models.CharField(max_length=100, blank=True, default='', help_text="Target variation to work toward")
    progression_criteria = models.TextField(blank=True, default='', help_text="Criteria required before advancement is approved")
    review_date = models.DateField(null=True, blank=True)
    coach_approved_by = models.ForeignKey(TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='approved_progressions')

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'assessment_test_progressions'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['organization', 'user_profile'], name='idx_prog_org_user'),
            models.Index(fields=['assessment', 'exercise_name'], name='idx_prog_asmnt_ex'),
        ]

    def __str__(self):
        user_display = self.user_profile.full_name if self.user_profile else 'Member'
        return f"Progression for {user_display} - {self.exercise_name} ({self.current_variation})"
