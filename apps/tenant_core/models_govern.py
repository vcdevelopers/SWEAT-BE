"""
Dedicated Tenant DB — Governance & Settings Models (3 Tables)
Tables: organization_settings, branch_settings, notification_templates
"""

import uuid
from django.db import models
from django.utils import timezone
from .models_org import Organization, Branch
from .models_users import TenantUser


class OrganizationSettings(models.Model):
    """
    Global settings and policies for the tenant organization.
    Currency, timezone, tax, booking policies, member lifecycle rules, etc.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.OneToOneField(Organization, on_delete=models.RESTRICT, related_name='settings')

    # Financial
    currency = models.CharField(max_length=10, default='INR')
    tax_rate_pct = models.DecimalField(max_digits=5, decimal_places=2, default=18.00)
    tax_id_number = models.CharField(max_length=64, blank=True, default='', help_text='GSTIN')

    # Booking & Cancellation
    booking_cancellation_window_hours = models.IntegerField(default=12)
    late_cancellation_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    allow_guest_passes = models.BooleanField(default=True)
    guest_passes_per_month = models.IntegerField(default=2)

    # Member Lifecycle
    membership_grace_period_days = models.IntegerField(default=7)
    allow_member_freeze = models.BooleanField(default=True)
    max_freeze_days_per_year = models.IntegerField(default=60)

    # Notifications
    send_booking_reminders = models.BooleanField(default=True)
    booking_reminder_hours_before = models.IntegerField(default=2)
    send_membership_expiry_alerts = models.BooleanField(default=True)
    membership_expiry_alert_days = models.IntegerField(default=7)

    # System & Localization
    default_timezone = models.CharField(max_length=100, default='Asia/Kolkata')
    language = models.CharField(max_length=20, default='en')
    date_format = models.CharField(max_length=30, default='YYYY-MM-DD')
    time_format = models.CharField(max_length=30, default='HH:mm')

    # Configuration Blocks
    membership_config = models.JSONField(default=dict, blank=True)
    booking_config = models.JSONField(default=dict, blank=True)
    attendance_config = models.JSONField(default=dict, blank=True)
    notification_config = models.JSONField(default=dict, blank=True)
    ai_config = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'organization_settings'
        verbose_name_plural = 'Organization settings'

    def __str__(self):
        return f"Settings — {self.organization.name}"


class BranchSettings(models.Model):
    """
    Branch-level overrides to organization settings.
    If a field is null, the organization default applies.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.OneToOneField(Branch, on_delete=models.RESTRICT, related_name='settings')

    # Operating hours override
    business_open_time = models.CharField(max_length=10, blank=True, null=True)
    business_close_time = models.CharField(max_length=10, blank=True, null=True)

    # Capacity and booking overrides
    max_booking_capacity = models.IntegerField(null=True, blank=True)
    booking_cancellation_window_hours = models.IntegerField(null=True, blank=True)
    late_cancellation_fee = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    allow_guest_passes = models.BooleanField(null=True, blank=True)
    guest_passes_per_month = models.IntegerField(null=True, blank=True)

    # Configuration Overrides (null = inherit from organization)
    membership_config = models.JSONField(null=True, blank=True)
    booking_config = models.JSONField(null=True, blank=True)
    attendance_config = models.JSONField(null=True, blank=True)
    notification_config = models.JSONField(null=True, blank=True)
    ai_config = models.JSONField(null=True, blank=True)

    # Branch-specific contact
    contact_email = models.EmailField(blank=True, default='')
    contact_phone = models.CharField(max_length=30, blank=True, default='')
    whatsapp_number = models.CharField(max_length=30, blank=True, default='')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'branch_settings'
        verbose_name_plural = 'Branch settings'

    def __str__(self):
        return f"Settings — {self.branch.name}"


class NotificationTemplate(models.Model):
    """
    Configurable notification templates for SMS, WhatsApp, and email communications.
    Managed by Tenant Org Admin.
    """
    CHANNEL = [
        ('SMS', 'SMS'),
        ('WHATSAPP', 'WhatsApp'),
        ('EMAIL', 'Email'),
        ('PUSH', 'Push Notification'),
    ]
    EVENT_TYPE = [
        ('MEMBERSHIP_WELCOME', 'Membership Welcome'),
        ('MEMBERSHIP_EXPIRY', 'Membership Expiry Reminder'),
        ('MEMBERSHIP_RENEWAL', 'Membership Renewal Confirmation'),
        ('BOOKING_CONFIRMATION', 'Booking Confirmation'),
        ('BOOKING_REMINDER', 'Booking Reminder'),
        ('BOOKING_CANCELLATION', 'Booking Cancellation'),
        ('PAYMENT_RECEIVED', 'Payment Received'),
        ('PAYMENT_FAILED', 'Payment Failed'),
        ('LEAD_WELCOME', 'Lead Welcome'),
        ('LEAD_ASSIGNED', 'Lead Assigned to Agent'),
        ('TRIAL_SCHEDULED', 'Trial Scheduled'),
        ('CUSTOM', 'Custom'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.RESTRICT, related_name='notification_templates')
    branch = models.ForeignKey(Branch, on_delete=models.RESTRICT, null=True, blank=True, related_name='notification_templates')
    name = models.CharField(max_length=150)
    channel = models.CharField(max_length=30, choices=CHANNEL)
    event_type = models.CharField(max_length=50, choices=EVENT_TYPE)
    event_code = models.CharField(max_length=100, blank=True, default='')
    language = models.CharField(max_length=20, default='en')
    version = models.IntegerField(default=1)
    subject = models.CharField(max_length=300, blank=True, default='', help_text='Email subject line')
    body = models.TextField(help_text='Template body. Use {{first_name}}, {{branch_name}}, etc.')
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'notification_templates'
        unique_together = ('channel', 'event_type', 'is_default')
        ordering = ['channel', 'event_type']

    def save(self, *args, **kwargs):
        if not self.organization_id:
            from .models_org import Organization
            org = Organization.objects.first()
            if org:
                self.organization_id = org.id
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.channel} / {self.event_type})"


class BranchWorkingHours(models.Model):
    """
    Weekly operating schedule per branch (day-of-week 1=Monday to 7=Sunday).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(Branch, on_delete=models.RESTRICT, related_name='working_hours')
    day_of_week = models.SmallIntegerField()
    is_open = models.BooleanField(default=True)
    open_time = models.TimeField(null=True, blank=True)
    close_time = models.TimeField(null=True, blank=True)
    is_24_hours = models.BooleanField(default=False)
    has_split_shift = models.BooleanField(default=False)
    open_time_2 = models.TimeField(null=True, blank=True)
    close_time_2 = models.TimeField(null=True, blank=True)
    created_by = models.ForeignKey(TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_working_hours')
    updated_by = models.ForeignKey(TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='updated_working_hours')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'branch_working_hours'
        constraints = [
            models.UniqueConstraint(fields=['branch', 'day_of_week'], name='uq_branch_working_hours'),
            models.CheckConstraint(check=models.Q(day_of_week__gte=1, day_of_week__lte=7), name='chk_bwh_day_of_week_range'),
            models.CheckConstraint(
                check=~models.Q(is_open=True, is_24_hours=False, open_time__isnull=True) & ~models.Q(is_open=True, is_24_hours=False, close_time__isnull=True),
                name='chk_bwh_open_requires_times'
            ),
        ]
        indexes = [
            models.Index(fields=['branch'], name='idx_bwh_branch_id'),
        ]
        ordering = ['branch', 'day_of_week']

    def __str__(self):
        return f"{self.branch.name} — Day {self.day_of_week} ({'Open' if self.is_open else 'Closed'})"


class BranchOperatingException(models.Model):
    """
    Date-specific operating exceptions, closures, or modified hours per branch.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(Branch, on_delete=models.RESTRICT, related_name='operating_exceptions')
    exception_date = models.DateField()
    is_closed = models.BooleanField(default=False)
    open_time = models.TimeField(null=True, blank=True)
    close_time = models.TimeField(null=True, blank=True)
    reason = models.CharField(max_length=255, null=True, blank=True)
    created_by = models.ForeignKey(TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_operating_exceptions')
    updated_by = models.ForeignKey(TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='updated_operating_exceptions')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'branch_operating_exceptions'
        constraints = [
            models.UniqueConstraint(fields=['branch', 'exception_date'], name='uq_branch_operating_exceptions'),
            models.CheckConstraint(
                check=~models.Q(is_closed=False, open_time__isnull=True) & ~models.Q(is_closed=False, close_time__isnull=True),
                name='chk_boe_open_requires_times'
            ),
        ]
        indexes = [
            models.Index(fields=['branch', 'exception_date'], name='idx_boe_branch_date'),
        ]
        ordering = ['branch', 'exception_date']

    def __str__(self):
        return f"{self.branch.name} Exception on {self.exception_date} ({'Closed' if self.is_closed else 'Special Hours'})"


class InAppNotification(models.Model):
    """
    In-app notifications for staff (lead assignments, alerts, follow-up reminders).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='in_app_notifications')
    user = models.ForeignKey(TenantUser, on_delete=models.CASCADE, related_name='in_app_notifications')
    notification_type = models.CharField(max_length=50, default='LEAD_ASSIGNED')
    title = models.CharField(max_length=200)
    message = models.TextField()
    data = models.JSONField(default=dict, blank=True)
    deep_link = models.CharField(max_length=255, blank=True, default='')
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)
    idempotency_key = models.CharField(max_length=255, null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'in_app_notifications'
        ordering = ['-created_at']
        verbose_name = 'In-App Notification'
        verbose_name_plural = 'In-App Notifications'
        indexes = [
            models.Index(fields=['user', 'is_read', '-created_at'], name='idx_notif_user_read'),
            models.Index(fields=['organization', '-created_at'], name='idx_notif_org_created'),
            models.Index(fields=['idempotency_key'], name='idx_notif_idem_key'),
        ]

    def __str__(self):
        return f"Notification({self.user_id}: {self.title} [read={self.is_read}])"


class WhatsAppAutomationPolicy(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.OneToOneField(
        Organization,
        on_delete=models.CASCADE,
        related_name='whatsapp_automation_policy',
    )
    whatsapp_enabled = models.BooleanField(
        default=False,
        help_text='Master switch. When False, no automated WhatsApp messages are sent.'
    )
    booking_confirmation_enabled = models.BooleanField(default=True)
    booking_confirmation_template_name = models.CharField(
        max_length=120, blank=True, default='sweat_class_booking_confirm',
        help_text='Gupshup-approved template name for class booking confirmation.'
    )
    booking_confirmation_variable_map = models.JSONField(
        default=dict, blank=True,
        help_text='Ordered list of variable keys resolved at send time.'
    )
    booking_reminder_enabled = models.BooleanField(default=True)
    booking_reminder_template_name = models.CharField(
        max_length=120, blank=True, default='sweat_class_reminder',
        help_text='Gupshup-approved template name for class/trial reminder.'
    )
    booking_reminder_variable_map = models.JSONField(
        default=dict, blank=True,
        help_text='Variable mapping for the reminder template.'
    )
    booking_reminder_offsets_minutes = models.JSONField(
        default=list, blank=True,
        help_text='List of reminder offsets in minutes before the class starts.'
    )
    lead_welcome_enabled = models.BooleanField(default=True)
    lead_welcome_template_name = models.CharField(
        max_length=120, blank=True, default='sweat_lead_welcome',
    )
    lead_welcome_variable_map = models.JSONField(
        default=dict, blank=True,
    )
    trial_confirmation_enabled = models.BooleanField(default=True)
    trial_confirmation_template_name = models.CharField(
        max_length=120, blank=True, default='sweat_trial_booking_confirm',
    )
    trial_confirmation_variable_map = models.JSONField(
        default=dict, blank=True,
    )
    inbound_confirm_keyword = models.CharField(
        max_length=50, default='CONFIRM',
        help_text='Case-insensitive keyword that triggers trial/booking confirmation.'
    )
    inbound_reschedule_keyword = models.CharField(
        max_length=50, default='RESCHEDULE',
        help_text='Case-insensitive keyword that triggers reschedule request.'
    )
    confirm_action_notify_staff = models.BooleanField(
        default=True,
        help_text='Send an in-app alert to assigned staff when a member replies CONFIRM.'
    )
    reschedule_action_create_task = models.BooleanField(
        default=True,
        help_text='Create a follow-up task for front-desk staff when a member replies RESCHEDULE.'
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'whatsapp_automation_policy'
        verbose_name = 'WhatsApp Automation Policy'
        verbose_name_plural = 'WhatsApp Automation Policies'

    def __str__(self):
        status = 'enabled' if self.whatsapp_enabled else 'disabled'
        return f'WhatsAppAutomationPolicy({self.organization_id} [{status}])'

    @classmethod
    def get_for_org(cls, organization):
        defaults = {
            'booking_confirmation_variable_map': [
                'member_name', 'class_name', 'start_datetime', 'trainer_name'
            ],
            'booking_reminder_variable_map': ['start_datetime'],
            'booking_reminder_offsets_minutes': [120, 30],
            'lead_welcome_variable_map': ['lead_name'],
            'trial_confirmation_variable_map': [
                'lead_name', 'class_name', 'start_datetime', 'trainer_name'
            ],
        }
        policy, _ = cls.objects.get_or_create(
            organization=organization,
            defaults=defaults,
        )
        return policy


class PulseCubeEvent(models.Model):
    """
    PulseCube — captures a member-facing failure (e.g. a blocked class booking) so admin can
    see WHY a member couldn't act and fix it in one click. One row per member + reason while OPEN
    (repeat hits increment occurrences_count); resolved when the admin fixes the underlying issue.
    """
    STATUS_CHOICES = [
        ('OPEN', 'Open'),
        ('RESOLVED', 'Resolved'),
        ('IGNORED', 'Ignored'),
        ('AUTO_FIXED', 'Fixed by system'),
    ]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='pulsecube_events')
    # Member identity (FK to the member's TenantUser when available; snapshots for list display).
    user = models.ForeignKey(TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='pulsecube_events')
    user_profile_id = models.UUIDField(null=True, blank=True, db_index=True)
    membership_id = models.UUIDField(null=True, blank=True, db_index=True)
    member_name = models.CharField(max_length=200, blank=True, default='')
    member_number = models.CharField(max_length=60, blank=True, default='')
    member_phone = models.CharField(max_length=30, blank=True, default='')

    reason_code = models.CharField(max_length=60, db_index=True)
    category = models.CharField(max_length=40, db_index=True, default='OTHER')
    action = models.CharField(max_length=40, default='BOOK_CLASS')
    source = models.CharField(max_length=30, default='MOBILE_APP')
    message = models.TextField(blank=True, default='')
    suggested_fix = models.CharField(max_length=40, blank=True, default='')
    context = models.JSONField(default=dict, blank=True)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='OPEN', db_index=True)
    occurrences_count = models.PositiveIntegerField(default=1)
    first_seen_at = models.DateTimeField(default=timezone.now)
    last_seen_at = models.DateTimeField(default=timezone.now, db_index=True)
    resolved_by_user = models.ForeignKey(TenantUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_note = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'tenant_core'
        db_table = 'pulsecube_events'
        ordering = ['-last_seen_at']
        indexes = [
            models.Index(fields=['organization', 'status', '-last_seen_at'], name='idx_pulse_org_status'),
            models.Index(fields=['reason_code', 'status'], name='idx_pulse_reason_status'),
            models.Index(fields=['user', 'status'], name='idx_pulse_user_status'),
        ]

    def __str__(self):
        return f"PulseCube({self.member_number or self.member_name}: {self.reason_code} [{self.status}])"
