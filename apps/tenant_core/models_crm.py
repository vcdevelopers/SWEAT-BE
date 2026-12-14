"""
apps/tenant_core/models_crm.py — Layer 2 Module B: CRM, Leads, Intake Forms, Trials & Sales

15 Domain Models:
  1. LeadSource (lead_sources)
  2. Lead (leads)
  3. LeadStatusHistory (lead_status_history)
  4. LeadAssignment (lead_assignments)
  5. LeadNote (lead_notes)
  6. LeadActivity (lead_activities)
  7. IntakeForm (intake_forms)
  8. IntakeQuestion (intake_questions)
  9. IntakeQuestionOption (intake_question_options)
  10. IntakeSubmission (intake_submissions)
  11. IntakeAnswer (intake_answers)
  12. TrialBooking (trial_bookings)
  13. TrialStatusHistory (trial_status_history)
  14. LeadConversion (lead_conversions)
  15. SalesFollowupTask (sales_followup_tasks)

Operates strictly in the dedicated tenant database (app_label='tenant_core').
"""

import uuid
from decimal import Decimal
from django.db import models
from django.utils import timezone
from .models_org import Organization, Branch
from .models_users import TenantUser
from .models_workforce import UserProfile, TrainerProfile
from .models_catalog import Program


class LeadSource(models.Model):
    """
    Catalog of acquisition channels and attribution sources.
    """
    SOURCE_TYPES = [
        ('WALK_IN', 'Walk In'),
        ('WEBSITE', 'Website'),
        ('MOBILE_APP', 'Mobile App'),
        ('META', 'Meta / Facebook / Instagram'),
        ('GOOGLE', 'Google Search / Ads'),
        ('WHATSAPP', 'WhatsApp'),
        ('PHONE', 'Phone / Direct Call'),
        ('REFERRAL', 'Member / Friend Referral'),
        ('TRAINER', 'Trainer Outreach'),
        ('EMPLOYEE', 'Staff Outreach'),
        ('SALES', 'Sales Representative'),
        ('CAMPAIGN', 'Marketing Campaign'),
        ('OTHER', 'Other'),
    ]
    STATUSES = [
        ('ACTIVE', 'Active'),
        ('INACTIVE', 'Inactive'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.PROTECT,
        related_name='lead_sources',
        db_column='organization_id',
    )
    code = models.CharField(max_length=100)
    name = models.CharField(max_length=150)
    source_type = models.CharField(max_length=30, choices=SOURCE_TYPES)
    status = models.CharField(max_length=20, choices=STATUSES, default='ACTIVE')
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'lead_sources'
        constraints = [
            models.UniqueConstraint(fields=['organization', 'code'], name='uq_lead_source_org_code'),
        ]
        indexes = [
            models.Index(fields=['organization', 'status'], name='idx_lead_src_org_status'),
        ]

    def __str__(self):
        return f"LeadSource({self.code} - {self.name})"


class Lead(models.Model):
    """
    Prospective member record progressing through the commercial lifecycle.
    """
    STATUSES = [
        ('NEW_LEAD', 'New Lead'),
        ('TRIAL_BOOKED', 'Trial Booked'),
        ('TRIAL_CONFIRMED', 'Trial Confirmed'),
        ('TRIAL_ATTENDED', 'Trial Attended'),
        ('NO_SHOW', 'No Show'),
        ('FOLLOW_UP_PENDING', 'Follow-up Pending'),
        ('INTERESTED', 'Interested'),
        ('HOT_LEAD', 'Hot Lead'),
        ('PAYMENT_PENDING', 'Payment Pending'),
        ('CONVERTED', 'Converted'),
        ('NOT_INTERESTED', 'Not Interested'),
        ('LOST', 'Lost'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.PROTECT,
        related_name='leads',
        db_column='organization_id',
    )
    branch = models.ForeignKey(
        Branch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='leads',
        db_column='branch_id',
    )
    lead_source = models.ForeignKey(
        LeadSource,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='leads',
        db_column='lead_source_id',
    )
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150)
    phone_normalized = models.CharField(max_length=32, null=True, blank=True)
    email_normalized = models.CharField(max_length=254, null=True, blank=True)
    gender = models.CharField(max_length=30, null=True, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    occupation = models.CharField(max_length=150, null=True, blank=True)
    company_name = models.CharField(max_length=200, null=True, blank=True)
    area = models.CharField(max_length=200, null=True, blank=True)
    country = models.CharField(max_length=100, null=True, blank=True, default='India')
    interested_program = models.ForeignKey(
        Program,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='interested_leads',
        db_column='interested_program_id',
    )
    fitness_goal = models.CharField(max_length=255, null=True, blank=True)
    referred_by_user = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='referred_leads',
        db_column='referred_by_user_id',
    )
    referred_by_name = models.CharField(max_length=150, null=True, blank=True)
    current_status = models.CharField(max_length=40, choices=STATUSES, default='NEW_LEAD')
    assigned_sales_user = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_sales_leads',
        db_column='assigned_sales_user_id',
    )
    assigned_trainer_user = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_trainer_leads',
        db_column='assigned_trainer_user_id',
    )
    first_touch_source = models.CharField(max_length=100, null=True, blank=True)
    latest_touch_source = models.CharField(max_length=100, null=True, blank=True)
    campaign_reference = models.CharField(max_length=200, null=True, blank=True)
    converted_user_profile = models.ForeignKey(
        UserProfile,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='converted_from_leads',
        db_column='converted_user_profile_id',
    )
    # Set when the person behind this lead is already a current member (active/frozen package).
    # Such a lead is an extra-pack enquiry: staff sell to the existing member (Client 360),
    # never "Convert to Member", so no duplicate member/account is created.
    existing_member_profile = models.ForeignKey(
        UserProfile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='existing_member_leads',
    )
    do_not_contact = models.BooleanField(default=False)
    consent_whatsapp = models.BooleanField(default=True)
    consent_email = models.BooleanField(default=True)
    consent_sms = models.BooleanField(default=True)
    first_response_at = models.DateTimeField(null=True, blank=True)
    first_response_time_seconds = models.PositiveIntegerField(null=True, blank=True)
    response_sla_status = models.CharField(
        max_length=20,
        choices=[('PENDING', 'Pending'), ('MET', 'Met'), ('BREACHED', 'Breached')],
        default='PENDING',
    )
    last_inquiry_at = models.DateTimeField(null=True, blank=True, db_index=True)
    inquiry_count = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def is_opted_out(self) -> bool:
        return bool(self.do_not_contact or (not self.consent_sms and not self.consent_whatsapp))

    class Meta:
        app_label = 'tenant_core'
        db_table = 'leads'
        indexes = [
            models.Index(fields=['organization', 'current_status'], name='idx_lead_org_status'),
            models.Index(fields=['branch', 'current_status'], name='idx_lead_branch_status'),
            models.Index(fields=['phone_normalized'], name='idx_lead_phone'),
            models.Index(fields=['email_normalized'], name='idx_lead_email'),
            models.Index(fields=['assigned_sales_user'], name='idx_lead_sales_user'),
        ]


class LeadAttribution(models.Model):
    """
    Append-only multi-touch marketing attribution record for a Lead.
    Preserves initial discovery (FIRST_TOUCH), conversion touch (LEAD_CAPTURE),
    and follow-up marketing interactions (ASSISTED_TOUCH).
    """
    TOUCH_TYPES = [
        ('FIRST_TOUCH', 'First Touch (Initial Discovery)'),
        ('LEAD_CAPTURE', 'Lead Capture (Form / Conversion Submission)'),
        ('ASSISTED_TOUCH', 'Assisted Touch (Follow-up / Secondary Channel)'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.PROTECT,
        related_name='lead_attributions',
        db_column='organization_id',
    )
    lead = models.ForeignKey(
        Lead,
        on_delete=models.CASCADE,
        related_name='attributions',
        db_column='lead_id',
    )
    lead_source = models.ForeignKey(
        LeadSource,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='attributions',
        db_column='lead_source_id',
    )
    touch_type = models.CharField(max_length=30, choices=TOUCH_TYPES, default='LEAD_CAPTURE')
    platform = models.CharField(max_length=50, null=True, blank=True)

    # Campaign & Ad hierarchy
    campaign_name = models.CharField(max_length=255, null=True, blank=True)
    campaign_external_id = models.CharField(max_length=150, null=True, blank=True)
    ad_set_name = models.CharField(max_length=255, null=True, blank=True)
    ad_set_external_id = models.CharField(max_length=150, null=True, blank=True)
    ad_name = models.CharField(max_length=255, null=True, blank=True)
    ad_external_id = models.CharField(max_length=150, null=True, blank=True)
    form_name = models.CharField(max_length=255, null=True, blank=True)
    form_external_id = models.CharField(max_length=150, null=True, blank=True)

    # External Provider ID (e.g. Meta Lead ID, Google Click ID)
    external_lead_id = models.CharField(max_length=150, null=True, blank=True)

    # UTM tracking parameters
    utm_source = models.CharField(max_length=150, null=True, blank=True)
    utm_medium = models.CharField(max_length=150, null=True, blank=True)
    utm_campaign = models.CharField(max_length=150, null=True, blank=True)
    utm_term = models.CharField(max_length=150, null=True, blank=True)
    utm_content = models.CharField(max_length=150, null=True, blank=True)

    # URLs
    landing_page_url = models.URLField(max_length=1000, null=True, blank=True)
    referrer_url = models.URLField(max_length=1000, null=True, blank=True)

    capture_method = models.CharField(max_length=50, null=True, blank=True, default='MANUAL')
    captured_at = models.DateTimeField(default=timezone.now)
    raw_metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'crm_lead_attributions'
        ordering = ['captured_at', 'created_at']
        indexes = [
            models.Index(fields=['lead', 'touch_type'], name='idx_attr_lead_touch'),
            models.Index(fields=['organization', 'platform'], name='idx_attr_org_platform'),
            models.Index(fields=['campaign_name'], name='idx_attr_campaign'),
            models.Index(fields=['external_lead_id'], name='idx_attr_ext_lead'),
            models.Index(fields=['utm_source', 'utm_medium'], name='idx_attr_utm'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'platform', 'external_lead_id'],
                condition=models.Q(external_lead_id__isnull=False) & ~models.Q(external_lead_id=''),
                name='uq_org_platform_ext_lead_id',
            ),
        ]

    def __str__(self):
        return f"LeadAttribution(Lead:{self.lead_id} {self.touch_type} [{self.platform or self.utm_source or 'Attribution'}])"


class LeadStatusHistory(models.Model):
    """
    Append-only chronological audit log of lead status changes.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(
        Lead,
        on_delete=models.PROTECT,
        related_name='status_history',
        db_column='lead_id',
    )
    from_status = models.CharField(max_length=40, null=True, blank=True)
    to_status = models.CharField(max_length=40)
    reason_code = models.CharField(max_length=100, null=True, blank=True)
    reason_text = models.TextField(null=True, blank=True)
    changed_by_user = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column='changed_by_user_id',
        related_name='lead_status_changes',
    )
    changed_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'lead_status_history'
        indexes = [
            models.Index(fields=['lead', 'changed_at'], name='idx_lead_stat_hist_time'),
        ]

    def __str__(self):
        return f"StatusChange(Lead:{self.lead_id} {self.from_status}->{self.to_status})"


class LeadAssignment(models.Model):
    """
    History of sales, trainer, and manager assignments to a lead.
    """
    ASSIGNMENT_TYPES = [
        ('SALES', 'Sales Representative'),
        ('TRAINER', 'Coach / Trainer'),
        ('MANAGER', 'Branch / Studio Manager'),
        ('OTHER', 'Other'),
    ]
    STATUSES = [
        ('ACTIVE', 'Active'),
        ('INACTIVE', 'Inactive'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(
        Lead,
        on_delete=models.PROTECT,
        related_name='assignments',
        db_column='lead_id',
    )
    assigned_to_user = models.ForeignKey(
        TenantUser,
        on_delete=models.PROTECT,
        related_name='lead_assignments_received',
        db_column='assigned_to_user_id',
    )
    assigned_by_user = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='lead_assignments_given',
        db_column='assigned_by_user_id',
    )
    assignment_type = models.CharField(max_length=20, choices=ASSIGNMENT_TYPES, default='SALES')
    assignment_source = models.CharField(max_length=20, choices=[('MANUAL', 'Manual'), ('AUTO', 'Auto')], default='MANUAL')
    assignment_strategy = models.CharField(max_length=40, blank=True, default='')
    branch = models.ForeignKey(
        Branch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='lead_assignments',
        db_column='branch_id',
    )
    previous_assignment = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='subsequent_assignments',
        db_column='previous_assignment_id',
    )
    reason = models.TextField(blank=True, default='')
    assigned_at = models.DateTimeField(default=timezone.now)
    unassigned_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUSES, default='ACTIVE')
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'lead_assignments'
        indexes = [
            models.Index(fields=['lead', 'status'], name='idx_lead_assign_status'),
            models.Index(fields=['assigned_to_user', 'status'], name='idx_lead_assign_user'),
        ]

    def __str__(self):
        return f"Assignment(Lead:{self.lead_id} -> User:{self.assigned_to_user_id} [{self.assignment_type}])"


class LeadNote(models.Model):
    """
    Structured notes and CRM commentary regarding a lead.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(
        Lead,
        on_delete=models.PROTECT,
        related_name='notes',
        db_column='lead_id',
    )
    note_text = models.TextField()
    note_type = models.CharField(max_length=50, null=True, blank=True, default='GENERAL')
    created_by_user = models.ForeignKey(
        TenantUser,
        on_delete=models.PROTECT,
        related_name='lead_notes',
        db_column='created_by_user_id',
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'lead_notes'
        indexes = [
            models.Index(fields=['lead', '-created_at'], name='idx_lead_notes_time'),
        ]

    def __str__(self):
        return f"Note(Lead:{self.lead_id} by {self.created_by_user_id})"


class LeadActivity(models.Model):
    """
    Logged interactions with a lead (calls, meetings, whatsapp, trials, visits).
    """
    ACTIVITY_TYPES = [
        ('CALL', 'Phone Call'),
        ('WHATSAPP', 'WhatsApp Message'),
        ('EMAIL', 'Email'),
        ('VISIT', 'Studio Visit'),
        ('MEETING', 'Consultation Meeting'),
        ('FOLLOW_UP', 'Follow-up Call'),
        ('TRIAL', 'Trial Session'),
        ('PAYMENT_LINK', 'Payment Link Sent'),
        ('OTHER', 'Other Interaction'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(
        Lead,
        on_delete=models.PROTECT,
        related_name='activities',
        db_column='lead_id',
    )
    activity_type = models.CharField(max_length=30, choices=ACTIVITY_TYPES)
    outcome = models.CharField(max_length=150, null=True, blank=True)
    notes = models.TextField(null=True, blank=True)
    performed_by_user = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='lead_activities_performed',
        db_column='performed_by_user_id',
    )
    activity_at = models.DateTimeField(default=timezone.now)
    external_reference = models.CharField(max_length=255, null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'lead_activities'
        indexes = [
            models.Index(fields=['lead', '-activity_at'], name='idx_lead_act_time'),
            models.Index(fields=['activity_type'], name='idx_lead_act_type'),
        ]

    def __str__(self):
        return f"Activity({self.activity_type} on Lead:{self.lead_id} outcome={self.outcome})"


class IntakeForm(models.Model):
    """
    Versioned questionnaire definition (PAR-Q, lifestyle, fitness goals).
    """
    STATUSES = [
        ('DRAFT', 'Draft'),
        ('ACTIVE', 'Active'),
        ('RETIRED', 'Retired'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.PROTECT,
        related_name='intake_forms',
        db_column='organization_id',
    )
    name = models.CharField(max_length=200)
    form_type = models.CharField(max_length=100)
    version_number = models.IntegerField(default=1)
    effective_from = models.DateTimeField(default=timezone.now)
    effective_until = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUSES, default='DRAFT')
    agreement_title = models.CharField(max_length=255, default='Physical Activity Readiness & Assumption of Risk Agreement', blank=True)
    agreement_text = models.TextField(blank=True, default='')
    is_required_for_purchase = models.BooleanField(default=True)
    requires_explicit_consent = models.BooleanField(default=True)
    reassessment_days = models.IntegerField(default=365, help_text="Number of days a submission remains valid before requiring reassessment")
    is_default_for_all_programs = models.BooleanField(default=True, help_text="If True, applies as default PAR-Q to all programs unless explicitly overridden")
    assigned_programs = models.ManyToManyField(Program, blank=True, related_name='assigned_intake_forms')
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'intake_forms'
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'form_type', 'version_number'],
                name='uq_intake_form_ver',
            ),
        ]
        indexes = [
            models.Index(fields=['organization', 'status'], name='idx_intake_form_status'),
        ]

    def __str__(self):
        return f"IntakeForm({self.name} v{self.version_number} [{self.status}])"


class IntakeQuestion(models.Model):
    """
    Configurable questions belonging to an intake form.
    is_sensitive: Flag indicating protected medical / PAR-Q health information.
    """
    QUESTION_TYPES = [
        ('TEXT', 'Short Text'),
        ('NUMBER', 'Number'),
        ('DATE', 'Date'),
        ('SINGLE_SELECT', 'Single Select'),
        ('MULTI_SELECT', 'Multi Select'),
        ('BOOLEAN', 'Yes / No'),
        ('SCALE', 'Rating Scale'),
    ]
    CATEGORIES = [
        ('FITNESS', 'Fitness Background'),
        ('LIFESTYLE', 'Lifestyle & Nutrition'),
        ('PSYCHOLOGY', 'Motivation & Mindset'),
        ('MEDICAL', 'Medical / Health (Protected)'),
        ('SALES', 'Commercial / Preferences'),
        ('OTHER', 'Other'),
    ]
    STATUSES = [
        ('ACTIVE', 'Active'),
        ('INACTIVE', 'Inactive'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    intake_form = models.ForeignKey(
        IntakeForm,
        on_delete=models.PROTECT,
        related_name='questions',
        db_column='intake_form_id',
    )
    question_text = models.TextField()
    question_type = models.CharField(max_length=30, choices=QUESTION_TYPES)
    category = models.CharField(max_length=30, choices=CATEGORIES, default='FITNESS')
    is_required = models.BooleanField(default=False)
    is_sensitive = models.BooleanField(default=False)
    display_order = models.IntegerField(default=0)
    status = models.CharField(max_length=20, choices=STATUSES, default='ACTIVE')
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'intake_questions'
        ordering = ['display_order', 'created_at']
        indexes = [
            models.Index(fields=['intake_form', 'display_order'], name='idx_intake_q_order'),
            models.Index(fields=['is_sensitive'], name='idx_intake_q_sensitive'),
        ]

    def __str__(self):
        return f"Question({self.question_text[:40]}... [{self.category}])"


class IntakeQuestionOption(models.Model):
    """
    Selectable choices for SINGLE_SELECT and MULTI_SELECT questions.
    """
    STATUSES = [
        ('ACTIVE', 'Active'),
        ('INACTIVE', 'Inactive'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    question = models.ForeignKey(
        IntakeQuestion,
        on_delete=models.PROTECT,
        related_name='options',
        db_column='question_id',
    )
    label = models.CharField(max_length=250)
    value = models.CharField(max_length=250)
    display_order = models.IntegerField(default=0)
    status = models.CharField(max_length=20, choices=STATUSES, default='ACTIVE')
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'intake_question_options'
        ordering = ['display_order']

    def __str__(self):
        return f"Option({self.label} = {self.value})"


class IntakeSubmission(models.Model):
    """
    Instance of a completed questionnaire filled by a lead or member.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    intake_form = models.ForeignKey(
        IntakeForm,
        on_delete=models.PROTECT,
        related_name='submissions',
        db_column='intake_form_id',
    )
    lead = models.ForeignKey(
        Lead,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='intake_submissions',
        db_column='lead_id',
    )
    user_profile = models.ForeignKey(
        UserProfile,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='intake_submissions',
        db_column='user_profile_id',
    )
    submitted_by_user = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='submitted_intakes',
        db_column='submitted_by_user_id',
    )
    order = models.ForeignKey(
        'Order',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='intake_submissions',
        db_column='order_id',
    )
    membership = models.ForeignKey(
        'Membership',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='intake_submissions',
        db_column='membership_id',
    )
    program = models.ForeignKey(
        Program,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='intake_submissions',
        db_column='program_id',
    )
    agreement_accepted = models.BooleanField(default=False)
    agreement_accepted_at = models.DateTimeField(null=True, blank=True)
    agreement_text_snapshot = models.TextField(blank=True, default='')
    form_snapshot = models.JSONField(default=dict, blank=True, null=True)
    metadata = models.JSONField(default=dict, blank=True, null=True)
    signature_data = models.TextField(null=True, blank=True)
    signature_date = models.DateTimeField(null=True, blank=True)
    signer_identity = models.CharField(max_length=255, null=True, blank=True)
    signer_ip = models.CharField(max_length=64, null=True, blank=True)
    signer_user_agent = models.TextField(null=True, blank=True)
    status = models.CharField(max_length=30, default='COMPLETED')
    submitted_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'intake_submissions'
        indexes = [
            models.Index(fields=['lead', '-submitted_at'], name='idx_intake_sub_lead'),
            models.Index(fields=['user_profile', '-submitted_at'], name='idx_intake_sub_uprof'),
        ]

    def __str__(self):
        return f"Submission(Form:{self.intake_form_id} Lead:{self.lead_id} at {self.submitted_at})"


class IntakeAnswer(models.Model):
    """
    Individual response value for a question within a submission.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    submission = models.ForeignKey(
        IntakeSubmission,
        on_delete=models.PROTECT,
        related_name='answers',
        db_column='submission_id',
    )
    question = models.ForeignKey(
        IntakeQuestion,
        on_delete=models.PROTECT,
        related_name='answers',
        db_column='question_id',
    )
    text_value = models.TextField(null=True, blank=True)
    numeric_value = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    boolean_value = models.BooleanField(null=True, blank=True)
    date_value = models.DateField(null=True, blank=True)
    json_value = models.JSONField(default=dict, blank=True, null=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'intake_answers'
        constraints = [
            models.UniqueConstraint(fields=['submission', 'question'], name='uq_sub_question_ans'),
        ]

    def __str__(self):
        return f"Answer(Sub:{self.submission_id} Q:{self.question_id})"


class TrialBooking(models.Model):
    """
    Free or discounted introductory session booking for prospective members.
    """
    STATUSES = [
        ('BOOKED', 'Booked'),
        ('CONFIRMED', 'Confirmed'),
        ('ATTENDED', 'Attended'),
        ('NO_SHOW', 'No Show'),
        ('CANCELLED', 'Cancelled'),
        ('RESCHEDULED', 'Rescheduled'),
        ('CONVERTED', 'Converted to Member'),
    ]
    BOOKING_SOURCES = [
        ('WEB', 'Website'),
        ('MOBILE_APP', 'Mobile App'),
        ('FRONT_DESK', 'Front Desk'),
        ('SALES', 'Sales Rep'),
        ('ADMIN', 'Admin'),
        ('VOICE_AGENT', 'AI Voice Agent'),
        ('OTHER', 'Other'),
    ]
    CONFIRMATION_STATUSES = [
        ('PENDING', 'Pending Confirmation'),
        ('CONFIRMED', 'Confirmed'),
        ('RESCHEDULE_REQUESTED', 'Reschedule Requested'),
        ('DECLINED', 'Declined'),
        ('CANCELLED', 'Cancelled'),
    ]
    CONFIRMATION_CHANNELS = [
        ('MANUAL', 'Manual'),
        ('PHONE', 'Phone Call'),
        ('IN_PERSON', 'In Person'),
        ('WHATSAPP', 'WhatsApp'),
        ('EMAIL', 'Email'),
        ('SMS', 'SMS'),
        ('API', 'API'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(
        Lead,
        on_delete=models.PROTECT,
        related_name='trial_bookings',
        db_column='lead_id',
    )
    user_profile = models.ForeignKey(
        UserProfile,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='trial_bookings',
        db_column='user_profile_id',
    )
    branch = models.ForeignKey(
        Branch,
        on_delete=models.PROTECT,
        related_name='trial_bookings',
        db_column='branch_id',
    )
    class_occurrence_id = models.UUIDField(
        null=True,
        blank=True,
        help_text='Logical FK to class_occurrences.id once Module E is active',
    )
    assigned_trainer_profile = models.ForeignKey(
        TrainerProfile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='trial_bookings',
        db_column='assigned_trainer_profile_id',
    )
    trial_type = models.CharField(max_length=100, null=True, blank=True, default='GROUP_CLASS')
    scheduled_start = models.DateTimeField()
    scheduled_end = models.DateTimeField()
    status = models.CharField(max_length=30, choices=STATUSES, default='BOOKED')
    confirmation_status = models.CharField(max_length=30, choices=CONFIRMATION_STATUSES, default='PENDING')
    confirmation_channel = models.CharField(max_length=30, choices=CONFIRMATION_CHANNELS, null=True, blank=True)
    confirmation_requested_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.TextField(null=True, blank=True)
    rescheduled_from = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='rescheduled_trials',
        db_column='rescheduled_from_trial_id',
    )
    notes = models.TextField(null=True, blank=True)
    booking_source = models.CharField(max_length=30, choices=BOOKING_SOURCES, default='WEB')
    created_by_user = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_trials',
        db_column='created_by_user_id',
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'trial_bookings'
        indexes = [
            models.Index(fields=['lead', 'status'], name='idx_trial_lead_status'),
            models.Index(fields=['branch', 'scheduled_start'], name='idx_trial_branch_start'),
            models.Index(fields=['status'], name='idx_trial_status'),
        ]

    def __str__(self):
        return f"TrialBooking(Lead:{self.lead_id} Start:{self.scheduled_start} [{self.status}])"


class TrialStatusHistory(models.Model):
    """
    Append-only tracking of trial transitions (BOOKED -> CONFIRMED -> ATTENDED).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    trial_booking = models.ForeignKey(
        TrialBooking,
        on_delete=models.PROTECT,
        related_name='status_history',
        db_column='trial_booking_id',
    )
    from_status = models.CharField(max_length=30, null=True, blank=True)
    to_status = models.CharField(max_length=30)
    reason_code = models.CharField(max_length=100, null=True, blank=True)
    changed_by_user = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column='changed_by_user_id',
        related_name='trial_status_changes',
    )
    changed_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'trial_status_history'
        indexes = [
            models.Index(fields=['trial_booking', 'changed_at'], name='idx_trial_stat_time'),
        ]

    def __str__(self):
        return f"TrialChange(Trial:{self.trial_booking_id} {self.from_status}->{self.to_status})"


class LeadConversion(models.Model):
    """
    Commercial transaction record marking the conversion of a lead into a paid member.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(
        Lead,
        on_delete=models.PROTECT,
        related_name='conversions',
        db_column='lead_id',
    )
    user_profile = models.ForeignKey(
        UserProfile,
        on_delete=models.PROTECT,
        related_name='lead_conversions',
        db_column='user_profile_id',
    )
    converted_at = models.DateTimeField(default=timezone.now)
    converted_by_user = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='performed_conversions',
        db_column='converted_by_user_id',
    )
    order_id = models.UUIDField(null=True, blank=True, help_text='Logical FK to orders.id')
    membership_id = models.UUIDField(null=True, blank=True, help_text='Logical FK to memberships.id')
    package_id = models.UUIDField(null=True, blank=True, help_text='Logical FK to packages.id')
    package_version_id = models.UUIDField(null=True, blank=True, help_text='Logical FK to package_versions.id')
    conversion_source = models.CharField(max_length=100, null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'lead_conversions'
        indexes = [
            models.Index(fields=['lead'], name='idx_conv_lead'),
            models.Index(fields=['user_profile'], name='idx_conv_uprof'),
            models.Index(fields=['converted_at'], name='idx_conv_time'),
        ]

    def __str__(self):
        return f"Conversion(Lead:{self.lead_id} -> Member:{self.user_profile_id} at {self.converted_at})"


class SalesFollowupTask(models.Model):
    """
    Scheduled sales workflow task (call, whatsapp, payment reminder) assigned to a rep.
    """
    TASK_TYPES = [
        ('CALL', 'Phone Call'),
        ('WHATSAPP', 'WhatsApp Message'),
        ('EMAIL', 'Email Outreach'),
        ('MEETING', 'Consultation Meeting'),
        ('PAYMENT', 'Payment Follow-up'),
        ('TRIAL_FOLLOWUP', 'Post-Trial Follow-up'),
        ('REJOIN', 'Rejoin / Winback Outreach'),
        ('OTHER', 'Other Task'),
    ]
    PRIORITIES = [
        ('LOW', 'Low'),
        ('NORMAL', 'Normal'),
        ('HIGH', 'High'),
        ('URGENT', 'Urgent'),
    ]
    STATUSES = [
        ('PENDING', 'Pending'),
        ('IN_PROGRESS', 'In Progress'),
        ('COMPLETED', 'Completed'),
        ('CANCELLED', 'Cancelled'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(
        Lead,
        on_delete=models.PROTECT,
        related_name='followup_tasks',
        db_column='lead_id',
    )
    assigned_to_user = models.ForeignKey(
        TenantUser,
        on_delete=models.PROTECT,
        related_name='assigned_followup_tasks',
        db_column='assigned_to_user_id',
    )
    task_type = models.CharField(max_length=30, choices=TASK_TYPES)
    priority = models.CharField(max_length=20, choices=PRIORITIES, default='NORMAL')
    due_at = models.DateTimeField()
    status = models.CharField(max_length=20, choices=STATUSES, default='PENDING')
    outcome = models.TextField(null=True, blank=True)
    next_followup_at = models.DateTimeField(null=True, blank=True)
    external_reference = models.CharField(max_length=128, null=True, blank=True, db_index=True)
    created_by_user = models.ForeignKey(
        TenantUser,
        on_delete=models.PROTECT,
        related_name='created_followup_tasks',
        db_column='created_by_user_id',
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def title(self):
        return self.outcome

    @title.setter
    def title(self, value):
        self.outcome = value

    @property
    def notes(self):
        return self.outcome

    @notes.setter
    def notes(self, value):
        self.outcome = value

    class Meta:
        app_label = 'tenant_core'
        db_table = 'sales_followup_tasks'
        indexes = [
            models.Index(fields=['assigned_to_user', 'status', 'due_at'], name='idx_sft_user_stat_due'),
            models.Index(fields=['lead', 'status'], name='idx_sft_lead_stat'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['lead', 'external_reference'],
                condition=models.Q(external_reference__isnull=False),
                name='uq_sft_lead_ext_ref'
            ),
        ]

    def __str__(self):
        return f"FollowupTask({self.task_type} for Lead:{self.lead_id} due {self.due_at} [{self.status}])"


class LeadCommercialProfile(models.Model):
    """
    Commercial, business, and invoicing metadata for a lead.
    Keeps core Lead model decoupled from business/tax fields (billing name, GST, PAN).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.OneToOneField(
        Lead,
        on_delete=models.CASCADE,
        related_name='commercial_profile',
        db_column='lead_id',
    )
    billing_name = models.CharField(max_length=200, null=True, blank=True)
    gst_number = models.CharField(max_length=50, null=True, blank=True)
    pan_number = models.CharField(max_length=50, null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'lead_commercial_profiles'

    def __str__(self):
        return f"CommercialProfile(Lead:{self.lead_id} - {self.billing_name or 'No Billing Name'})"


class CRMStageSlaPolicy(models.Model):
    """
    Configurable Service Level Agreement (SLA) response and escalation policies
    for canonical lead pipeline stages per tenant organization.
    """
    TIME_UNITS = [
        ('MINUTES', 'Minutes'),
        ('HOURS', 'Hours'),
        ('DAYS', 'Days'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name='crm_stage_sla_policies',
        db_column='organization_id',
    )
    canonical_stage = models.CharField(max_length=50, choices=Lead.STATUSES)
    display_label = models.CharField(max_length=150)
    response_target_value = models.PositiveIntegerField(default=15)
    response_target_unit = models.CharField(max_length=20, choices=TIME_UNITS, default='MINUTES')
    is_enabled = models.BooleanField(default=True)
    escalation_enabled = models.BooleanField(default=False)
    escalation_after_value = models.PositiveIntegerField(null=True, blank=True)
    escalation_after_unit = models.CharField(max_length=20, choices=TIME_UNITS, default='HOURS', null=True, blank=True)
    display_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'crm_stage_sla_policies'
        constraints = [
            models.UniqueConstraint(fields=['organization', 'canonical_stage'], name='uq_crm_sla_org_stage'),
        ]
        ordering = ['display_order', 'created_at']

    def __str__(self):
        return f"StageSLA({self.organization_id}: {self.canonical_stage} -> {self.response_target_value} {self.response_target_unit})"


class CRMTrialReminderPolicy(models.Model):
    """
    Configurable reminder, confirmation, and notification policy for trials
    per tenant organization.
    """
    WAIT_UNITS = [
        ('HOURS', 'Hours'),
        ('DAYS', 'Days'),
    ]
    NO_RESPONSE_ACTIONS = [
        ('CREATE_FOLLOWUP', 'Create Follow-up Task'),
        ('NOTIFY_AGENT', 'Notify Assigned Agent'),
        ('NONE', 'No Action'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.OneToOneField(
        Organization,
        on_delete=models.CASCADE,
        related_name='crm_trial_reminder_policy',
        db_column='organization_id',
    )
    immediate_whatsapp = models.BooleanField(default=True)
    immediate_email = models.BooleanField(default=True)
    immediate_sms = models.BooleanField(default=False)
    reminder_offsets = models.JSONField(default=list, blank=True)
    ask_attendance_confirmation = models.BooleanField(default=True)
    confirmation_wait_duration_value = models.PositiveIntegerField(default=2)
    confirmation_wait_duration_unit = models.CharField(max_length=20, choices=WAIT_UNITS, default='HOURS')
    no_response_action = models.CharField(max_length=30, choices=NO_RESPONSE_ACTIONS, default='CREATE_FOLLOWUP')
    post_attended_followup_enabled = models.BooleanField(default=False)
    post_attended_followup_delay_value = models.PositiveIntegerField(null=True, blank=True)
    post_attended_followup_delay_unit = models.CharField(max_length=20, choices=WAIT_UNITS, default='HOURS')
    no_show_followup_enabled = models.BooleanField(default=False)
    no_show_followup_delay_value = models.PositiveIntegerField(null=True, blank=True)
    no_show_followup_delay_unit = models.CharField(max_length=20, default='MINUTES')
    ai_calling_enabled = models.BooleanField(default=False, help_text="AI calling integration status")
    ai_calling_offset_minutes = models.PositiveIntegerField(default=1440, help_text="Minutes before session to place AI reminder call (e.g. 1440 = 24h)")
    ai_calling_skip_if_confirmed = models.BooleanField(default=True, help_text="Suppress voice reminder call if attendance already confirmed")
    last_minute_threshold_minutes = models.PositiveIntegerField(default=120, help_text="Threshold in minutes to treat a booking as last-minute")
    last_minute_auto_confirm = models.BooleanField(default=True, help_text="Auto-confirm attendance immediately for last-minute bookings")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'crm_trial_reminder_policies'

    def __str__(self):
        return f"TrialReminderPolicy({self.organization_id}: WA={self.immediate_whatsapp}, Email={self.immediate_email})"


class CRMAgentAssignmentConfig(models.Model):
    """
    Tenant-configurable policy for which roles and users are eligible
    as assigned agents in CRM lead workflows.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.OneToOneField(
        Organization,
        on_delete=models.CASCADE,
        related_name='crm_agent_assignment_config',
        db_column='organization_id',
    )
    # Role codes eligible for lead assignment (e.g. ['SALES_REP', 'BRANCH_MANAGER', 'FRONT_DESK', 'ORG_ADMIN'])
    allowed_role_codes = models.JSONField(default=list, blank=True)
    # Specific user UUIDs excluded from assignment even if role matches
    excluded_user_ids = models.JSONField(default=list, blank=True)
    # Fallback to all staff if allowed_role_codes is empty
    allow_all_staff_fallback = models.BooleanField(default=True)
    # Require branch matching (only show agents matching lead branch unless org-wide scope)
    require_branch_match = models.BooleanField(default=True)
    # Mode allowed: MANUAL, AUTO, BOTH
    assignment_mode_allowed = models.CharField(
        max_length=20,
        choices=[('MANUAL', 'Manual Only'), ('AUTO', 'Auto Only'), ('BOTH', 'Both Manual & Auto')],
        default='BOTH',
    )
    # Default assignment mode when registering a lead
    default_assignment_mode = models.CharField(
        max_length=20,
        choices=[('MANUAL', 'Manual'), ('AUTO', 'Auto Assign')],
        default='MANUAL',
    )
    # Strategy: ROUND_ROBIN, LEAST_OPEN_LEADS, MANUAL_ONLY
    auto_assignment_strategy = models.CharField(
        max_length=40,
        choices=[('ROUND_ROBIN', 'Round Robin'), ('LEAST_OPEN_LEADS', 'Least Open Leads'), ('MANUAL_ONLY', 'Manual Only')],
        default='ROUND_ROBIN',
    )
    # Allow lead to be created as UNASSIGNED when no representative is available
    allow_unassigned_fallback = models.BooleanField(default=True)
    # Check workforce schedule exceptions (leave / time-off)
    consider_leave_availability = models.BooleanField(default=True)
    # Send in-app notification to branch/org manager when no agent is available
    notify_manager_on_unassigned = models.BooleanField(default=True)
    # Concurrency-safe round robin state dictionary: { "<branch_id>": "<last_assigned_user_id>" }
    round_robin_state = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'crm_agent_assignment_configs'
        verbose_name = 'CRM Agent Assignment Config'
        verbose_name_plural = 'CRM Agent Assignment Configs'

    def __str__(self):
        return f"CRMAgentAssignmentConfig({self.organization_id}: roles={self.allowed_role_codes})"


class CRMStageAutomationRule(models.Model):
    """
    Configurable stage automation rule triggered by CRM domain events
    (e.g., FOLLOWUP_COMPLETED, TRIAL_BOOKED, TRIAL_RESCHEDULED, TRIAL_ATTENDED,
    TRIAL_NO_SHOW, TRIAL_CANCELLED, LEAD_CONVERTED).
    """
    TRIGGER_EVENTS = [
        ('FOLLOWUP_COMPLETED', 'Follow-up Task Completed'),
        ('TRIAL_BOOKED', 'Trial Session Booked'),
        ('TRIAL_RESCHEDULED', 'Trial Session Rescheduled'),
        ('TRIAL_ATTENDED', 'Trial Session Attended'),
        ('TRIAL_NO_SHOW', 'Trial Session Marked No-Show'),
        ('TRIAL_CANCELLED', 'Trial Session Cancelled'),
        ('LEAD_CONVERTED', 'Lead Converted to Member'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name='crm_stage_automation_rules',
        db_column='organization_id',
    )
    name = models.CharField(max_length=200)
    trigger_event = models.CharField(max_length=50, choices=TRIGGER_EVENTS)
    from_stage = models.CharField(
        max_length=50,
        default='ANY',
        help_text="Source stage code e.g. 'NEW_LEAD' or 'ANY'",
    )
    to_stage = models.CharField(
        max_length=50,
        choices=Lead.STATUSES,
        help_text="Target stage code e.g. 'INTERESTED'",
    )
    conditions = models.JSONField(
        default=dict,
        blank=True,
        help_text="Optional conditions e.g. {'task_types': ['CALL'], 'positive_outcome_only': True, 'outcome_keywords': ['interested', 'trial', 'proceed']}",
    )
    priority = models.PositiveIntegerField(default=0)
    is_enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'crm_stage_automation_rules'
        ordering = ['priority', 'created_at']

    def __str__(self):
        return f"Rule({self.name}: {self.trigger_event} [{self.from_stage}->{self.to_stage}])"


class CallSession(models.Model):
    """
    Persistent record of a voice call session (outbound AI call or inbound support).
    Tracks provider attempt IDs, call lifecycle, duration, transcript turns, and extracted variables.
    """
    STATUS_CHOICES = [
        ('QUEUED', 'Queued'),
        ('INITIATED', 'Initiated'),
        ('RINGING', 'Ringing'),
        ('CONNECTED', 'Connected / In Progress'),
        ('COMPLETED', 'Completed'),
        ('BUSY', 'Busy'),
        ('NO_ANSWER', 'No Answer'),
        ('FAILED', 'Failed'),
        ('CANCELLED', 'Cancelled'),
    ]

    DIRECTIONS = [
        ('OUTBOUND', 'Outbound'),
        ('INBOUND', 'Inbound'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name='call_sessions',
        db_column='organization_id',
    )
    lead = models.ForeignKey(
        Lead,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='call_sessions',
        db_column='lead_id',
    )
    provider = models.CharField(max_length=50, default='SARVAM', help_text='Voice provider e.g. SARVAM')
    provider_attempt_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        db_index=True,
        help_text='Provider attempt/session identifier e.g. Sarvam attempt_id',
    )
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='QUEUED')
    direction = models.CharField(max_length=20, choices=DIRECTIONS, default='OUTBOUND')
    
    agent_phone_number = models.CharField(max_length=50, blank=True, default='', help_text='Sender / Rented phone number')
    user_phone_number = models.CharField(max_length=50, blank=True, default='', help_text='Recipient phone number in E.164')
    
    duration_seconds = models.FloatField(default=0.0, help_text='Billable call duration in seconds')
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    
    transcript = models.JSONField(
        default=list,
        blank=True,
        help_text='Conversation turns list: [{"role": "agent"|"user", "en_text": "...", "indic_text": "..."}]',
    )
    final_agent_variables = models.JSONField(
        default=dict,
        blank=True,
        help_text='Variables extracted/updated by Sarvam voice agent during dialogue',
    )
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text='Custom correlation metadata echoed by provider callback',
    )
    
    error_code = models.CharField(max_length=100, blank=True, default='')
    error_message = models.TextField(blank=True, default='')
    
    # --- HUMAN CALLING & VOBIZ TELEPHONY EXTENSIONS ---
    CALL_MODES = [
        ('AI_AUTOMATED', 'AI Automated (Sarvam)'),
        ('HUMAN_MANUAL', 'Human Manual (Vobiz WebPhone)'),
    ]
    DISPOSITION_CHOICES = [
        ('TRIAL_BOOKED', 'Trial Booked / Scheduled'),
        ('INTERESTED_FOLLOWUP', 'Interested (Follow-up Scheduled)'),
        ('PRICE_OBJECTION', 'Price / Budget Objection'),
        ('LOCATION_DISTANCE', 'Location / Distance Issue'),
        ('BUSY_CALLBACK', 'Busy - Asked for Callback'),
        ('RINGING_NO_ANSWER', 'Ringing / No Answer'),
        ('INVALID_WRONG_NUMBER', 'Invalid / Wrong Number'),
        ('NOT_INTERESTED', 'Not Interested'),
        ('CONVERTED_MEMBER', 'Converted to Member'),
    ]

    call_mode = models.CharField(max_length=30, choices=CALL_MODES, default='AI_AUTOMATED')
    sales_rep = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='handled_call_sessions',
        help_text='Sales representative who handled this call',
    )
    branch = models.ForeignKey(
        Branch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='call_sessions',
    )
    bill_duration_seconds = models.IntegerField(default=0, help_text='Billed seconds based on 60s pulse')
    is_meaningful = models.BooleanField(
        default=False,
        db_index=True,
        help_text='True if connected and duration >= 30 seconds',
    )
    disposition = models.CharField(
        max_length=50,
        choices=DISPOSITION_CHOICES,
        null=True,
        blank=True,
        db_index=True,
    )
    disposition_notes = models.TextField(blank=True, default='')
    disposition_submitted_at = models.DateTimeField(null=True, blank=True)
    recording_url = models.URLField(max_length=1000, blank=True, default='')
    recording_storage_key = models.CharField(max_length=500, blank=True, default='')
    hangup_cause = models.CharField(max_length=100, blank=True, default='')
    # User ids (as strings) of reps already rung for this call. Drives the inbound overflow chain.
    tried_reps = models.JSONField(default=list, blank=True)

    idempotency_key = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        db_index=True,
        help_text='Deterministic client idempotency key to prevent duplicate call placement',
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'crm_call_sessions'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['organization', 'status'], name='idx_call_org_status'),
            models.Index(fields=['lead', 'created_at'], name='idx_call_lead_created'),
            models.Index(fields=['provider', 'provider_attempt_id'], name='idx_call_prov_attempt'),
            models.Index(fields=['sales_rep', 'created_at'], name='idx_call_rep_created'),
            models.Index(fields=['organization', 'is_meaningful'], name='idx_call_org_meaningful'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'idempotency_key'],
                condition=models.Q(idempotency_key__isnull=False),
                name='uq_call_org_idempotency_key',
            ),
            models.UniqueConstraint(
                fields=['organization', 'provider_attempt_id'],
                condition=models.Q(provider_attempt_id__isnull=False),
                name='uq_call_org_attempt_id',
            ),
        ]

    def __str__(self):
        return f"CallSession({self.id} {self.direction} to {self.user_phone_number} [{self.status}])"


class AgentPresence(models.Model):
    """Tracks real-time telephony availability of sales agents."""
    STATUS_CHOICES = [
        ('OFFLINE', 'Offline'),
        ('AVAILABLE', 'Available'),
        ('ON_CALL', 'On Active Call'),
        ('WRAP_UP', 'In Wrap-Up (Completing Notes)'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name='agent_presences',
        db_column='organization_id',
    )
    user = models.OneToOneField(
        TenantUser,
        on_delete=models.CASCADE,
        related_name='telephony_presence',
        db_column='user_id',
    )
    sip_username = models.CharField(max_length=100, unique=True, help_text='e.g. agent_priya')
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='OFFLINE',
        db_index=True,
    )
    last_heartbeat = models.DateTimeField(auto_now=True)
    # Set ONLY by the agent's browser heartbeat (PUT /presence/). Deliberately not auto_now:
    # last_heartbeat is rewritten by server-side saves, so it cannot prove the browser is open.
    browser_heartbeat_at = models.DateTimeField(null=True, blank=True)
    # When this agent was last handed an inbound call (stamped at claim, not at selection).
    # Orders round robin: oldest first, NULL (never assigned) first of all.
    last_call_assigned_at = models.DateTimeField(null=True, blank=True)
    active_session = models.ForeignKey(
        CallSession,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column='active_session_id',
    )

    class Meta:
        app_label = 'tenant_core'
        db_table = 'crm_telephony_agent_presence'
        indexes = [
            models.Index(fields=['organization', 'status'], name='idx_pres_org_status'),
        ]

    def __str__(self):
        return f"{self.user.email} [{self.sip_username}]: {self.status}"


class LeadTransferBatch(models.Model):
    """
    Audit log and execution record for bulk lead and pipeline transfers (RM handover / reassignments).
    Preserves historical lineage, affected leads, and snapshot for audit and undo/rollback.
    """
    TRANSFER_MODES = [
        ('SINGLE', 'Single Representative'),
        ('ROUND_ROBIN', 'Round Robin Distribution'),
        ('LEAST_BUSY', 'Least Busy Auto-Balance'),
        ('INDIVIDUAL', 'Individual Reassignment'),
        ('TAKEOVER', 'Representative Takeover'),
    ]
    STATUS_CHOICES = [
        ('COMPLETED', 'Completed'),
        ('ROLLED_BACK', 'Rolled Back'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name='lead_transfer_batches',
        db_column='organization_id',
    )
    source_user = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='lead_transfers_out',
        db_column='source_user_id',
    )
    source_user_name = models.CharField(max_length=200, blank=True, default='')
    target_users_summary = models.JSONField(default=list, blank=True)
    transfer_mode = models.CharField(max_length=30, choices=TRANSFER_MODES, default='ROUND_ROBIN')
    leads_count = models.PositiveIntegerField(default=0)
    trials_count = models.PositiveIntegerField(default=0)
    followups_count = models.PositiveIntegerField(default=0)
    filter_criteria = models.JSONField(default=dict, blank=True)
    affected_lead_ids = models.JSONField(default=list, blank=True)
    previous_assignments_snapshot = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True, default='')
    performed_by_user = models.ForeignKey(
        TenantUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='transfers_performed',
        db_column='performed_by_user_id',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='COMPLETED', db_index=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'crm_lead_transfer_batches'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['organization', '-created_at'], name='idx_ltb_org_created'),
            models.Index(fields=['source_user', '-created_at'], name='idx_ltb_source_created'),
        ]

    def __str__(self):
        return f"Transfer Batch {self.id}: {self.leads_count} leads from {self.source_user_name or 'Unassigned'} ({self.transfer_mode})"





