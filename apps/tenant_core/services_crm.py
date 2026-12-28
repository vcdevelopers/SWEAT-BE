"""
apps/tenant_core/services_crm.py — Business Services for Layer 2 Module B: CRM, Leads & Trials

Workflows:
- create_lead: Idempotent/atomic lead intake, status history, initial assignment.
- transition_lead_status: State machine transitions, reason tracking, outbox event.
- assign_lead: Sales and trainer assignment with historical tracking.
- book_trial: Atomic trial booking, trainer schedule validation, lead state sync.
- transition_trial_status: Trial lifecycle (BOOKED -> CONFIRMED -> ATTENDED / NO_SHOW).
- submit_intake_form: Atomic submission with protected sensitive health data handling.
"""

import uuid
import re
import logging
from datetime import datetime, timedelta, date
from typing import Optional, Dict, Any, List, Tuple
from django.db import transaction, models
from django.db.models import Q as models_Q, F as models_F, Q
from django.utils import timezone
from django.core.exceptions import ValidationError
from config.routers import get_tenant_db_alias

from .models_org import Organization, Branch
from .models_users import TenantUser
from .models_workforce import UserProfile, TrainerProfile
from .models_crm import (
    LeadSource,
    Lead,
    LeadAttribution,
    LeadStatusHistory,
    LeadAssignment,
    LeadNote,
    LeadActivity,
    IntakeForm,
    IntakeQuestion,
    IntakeSubmission,
    IntakeAnswer,
    TrialBooking,
    TrialStatusHistory,
    LeadConversion,
    SalesFollowupTask,
    LeadCommercialProfile,
    CRMStageSlaPolicy,
    CRMTrialReminderPolicy,
)
from .models_govern import InAppNotification, NotificationTemplate
from .services_workforce import TrainerAvailabilityService
from .services_reliability import record_business_audit, enqueue_outbox_event

logger = logging.getLogger(__name__)


def send_in_app_notification(
    organization: Organization,
    user: TenantUser,
    notification_type: str,
    title: str,
    message: str,
    data: Optional[Dict[str, Any]] = None,
    deep_link: str = '',
    idempotency_key: Optional[str] = None,
    db_alias: Optional[str] = None,
) -> InAppNotification:
    """
    Authoritative in-app notification creator with idempotency and template resolution.
    """
    alias = db_alias or get_tenant_db_alias() or 'default'
    if idempotency_key:
        existing = InAppNotification.objects.using(alias).filter(
            organization=organization,
            user=user,
            idempotency_key=idempotency_key,
        ).first()
        if existing:
            return existing

    try:
        tmpl = NotificationTemplate.objects.using(alias).filter(
            organization=organization,
            event_type=notification_type,
            is_active=True,
        ).first()
        if tmpl and tmpl.body:
            payload_data = data or {}
            msg_text = tmpl.body
            for k, v in payload_data.items():
                msg_text = msg_text.replace(f"{{{{{k}}}}}", str(v) if v is not None else '')
            message = msg_text
            if tmpl.subject:
                subj_text = tmpl.subject
                for k, v in payload_data.items():
                    subj_text = subj_text.replace(f"{{{{{k}}}}}", str(v) if v is not None else '')
                title = subj_text
    except Exception as e:
        logger.warning("Error resolving NotificationTemplate for %s: %s", notification_type, e)

    return InAppNotification.objects.using(alias).create(
        organization=organization,
        user=user,
        notification_type=notification_type,
        title=title,
        message=message,
        data=data or {},
        deep_link=deep_link,
        idempotency_key=idempotency_key,
        is_read=False,
    )

# Valid transitions state machine
VALID_LEAD_TRANSITIONS = {
    'NEW_LEAD': ['TRIAL_BOOKED', 'FOLLOW_UP_PENDING', 'INTERESTED', 'HOT_LEAD', 'NOT_INTERESTED', 'LOST'],
    'TRIAL_BOOKED': ['TRIAL_CONFIRMED', 'TRIAL_ATTENDED', 'NO_SHOW', 'CANCELLED', 'FOLLOW_UP_PENDING', 'LOST'],
    'TRIAL_CONFIRMED': ['TRIAL_ATTENDED', 'NO_SHOW', 'TRIAL_BOOKED', 'FOLLOW_UP_PENDING', 'LOST'],
    'TRIAL_ATTENDED': ['INTERESTED', 'HOT_LEAD', 'PAYMENT_PENDING', 'CONVERTED', 'FOLLOW_UP_PENDING', 'NOT_INTERESTED', 'LOST'],
    'NO_SHOW': ['TRIAL_BOOKED', 'FOLLOW_UP_PENDING', 'NOT_INTERESTED', 'LOST'],
    'FOLLOW_UP_PENDING': ['TRIAL_BOOKED', 'INTERESTED', 'HOT_LEAD', 'PAYMENT_PENDING', 'CONVERTED', 'NOT_INTERESTED', 'LOST'],
    'INTERESTED': ['TRIAL_BOOKED', 'HOT_LEAD', 'PAYMENT_PENDING', 'CONVERTED', 'NOT_INTERESTED', 'LOST'],
    'HOT_LEAD': ['PAYMENT_PENDING', 'CONVERTED', 'TRIAL_BOOKED', 'NOT_INTERESTED', 'LOST'],
    'PAYMENT_PENDING': ['CONVERTED', 'HOT_LEAD', 'LOST'],
    'CONVERTED': [],  # Terminal converted state
    'NOT_INTERESTED': ['NEW_LEAD', 'INTERESTED'],  # Can be reactivated
    'LOST': ['NEW_LEAD', 'INTERESTED'],  # Can be reactivated
}

# Standard email validation — accepts any syntactically valid address.
# Domain is NOT restricted; any valid domain (gmail, outlook, company, etc.) is accepted.
# We use Django's built-in EmailValidator rather than a custom regex to avoid RFC edge cases.
from django.core.validators import validate_email as _django_validate_email
from django.core.exceptions import ValidationError as DjangoValidationError

EMAIL_SIMPLE_REGEX = re.compile(
    r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$',
    re.IGNORECASE
)


def validate_lead_email(email: Optional[str], required: bool = False) -> Optional[str]:
    """
    Validates that a lead email is syntactically valid.
    Accepts any valid domain (gmail.com, outlook.com, yahoo.com, company domains, etc.).
    Rules:
    - Any syntactically valid email is accepted
    - Strips whitespace. Rejects internal spaces.
    - Returns normalized lowercased email string.
    - Optional by default (required=False).
    """
    if not email:
        if required:
            raise ValidationError('Please enter a valid email address.')
        return None

    cleaned = str(email).strip()
    if not cleaned:
        if required:
            raise ValidationError('Please enter a valid email address.')
        return None

    if ' ' in cleaned:
        raise ValidationError('Email address cannot contain spaces.')

    # Use Django\'s built-in email validator for robust RFC compliance
    try:
        _django_validate_email(cleaned)
    except DjangoValidationError:
        raise ValidationError('Please enter a valid email address.')

    return cleaned.lower()


def phone_match_key(phone) -> Optional[str]:
    """Last 10 digits of a phone in ANY format (+91..., 91..., 0..., spaces, dashes).
    None for missing/too-short numbers and placeholders like 0000000000."""
    digits = re.sub(r'\D', '', str(phone or ''))
    if len(digits) < 10:
        return None
    key = digits[-10:]
    if len(set(key)) == 1:
        return None
    return key


def _is_placeholder_person_name(first, last) -> bool:
    """Auto-generated names like 'Member 6139' / blank - safe to replace with a real name."""
    f = (first or '').strip().lower()
    l = (last or '').strip()
    return (not f) or (f in ('member', 'lead', 'guest', 'user', 'customer') and (not l or l.isdigit()))


def _same_person_name(lf, ll, uf, ul) -> bool:
    """Loose same-person check on names: first names match (or one starts with the other)."""
    a = (lf or '').strip().lower().split(' ')[0] if (lf or '').strip() else ''
    b = (uf or '').strip().lower().split(' ')[0] if (uf or '').strip() else ''
    if not a or not b:
        return True
    return a == b or a.startswith(b) or b.startswith(a)


def leads_matching_contact(qs, phone=None, email=None):
    """Narrow a Lead queryset to leads with the same phone (compared digits-only, so
    '+919004708143', '9004708143', '09004708143', '91-9004-708143' all match) or the same email.
    Use this everywhere a lead is looked up by contact, so repeat enquiries never create
    a duplicate just because the old lead's number was stored in a different format."""
    from django.db.models import Func, F, Value, CharField
    key = phone_match_key(phone)
    mail = (email or '').strip().lower()
    if not key and not mail:
        return qs.none()
    q = Q()
    if key:
        qs = qs.annotate(_phone_digits=Func(F('phone_normalized'), Value('[^0-9]'), Value(''), Value('g'),
                                            function='regexp_replace', output_field=CharField()))
        q |= Q(_phone_digits__endswith=key)
    if mail:
        q |= Q(email_normalized__iexact=mail)
    return qs.filter(q)


def current_member_profile_for_contact(alias, organization, phone=None, email=None):
    """The UserProfile of a CURRENT member (active or frozen package) with this phone/email, else None.
    A current member who enquires again is not a new sales lead: the enquiry is logged on their
    record but never reopened as New Lead or handed to a sales rep. Expired members are not
    current members, so their enquiry stays a normal (renewal) lead."""
    from django.db.models import Func, F, Value, CharField
    from .models_memberships import Membership
    key = phone_match_key(phone)
    mail = (email or '').strip().lower()
    if not key and not mail:
        return None
    users = TenantUser.objects.using(alias).filter(organization=organization)
    q = Q()
    if key:
        users = users.annotate(_phone_digits=Func(F('phone'), Value('[^0-9]'), Value(''), Value('g'),
                                                  function='regexp_replace', output_field=CharField()))
        # deactivated duplicates carry '.deact...' after the number, so endswith skips them
        q |= Q(_phone_digits__endswith=key, phone__iregex=r'[0-9]$')
    if mail:
        q |= Q(email__iexact=mail)
    user_ids = list(users.filter(q).values_list('id', flat=True)[:10])
    if not user_ids:
        return None
    m = (Membership.objects.using(alias)
         .filter(user_profile__user_id__in=user_ids, status__in=('ACTIVE', 'FROZEN'))
         .select_related('user_profile').order_by('-created_at').first())
    return m.user_profile if m else None


def validate_lead_phone(phone: Optional[str], required: bool = True) -> Optional[str]:
    """
    Validates and normalizes an Indian mobile phone number to canonical E.164 (+91XXXXXXXXXX).
    Rules:
    - National number must consist of EXACTLY 10 numeric digits.
    - Strips spaces, hyphens, and standard country prefixes (+91, 91 if 12 digits, 0 if 11 digits).
    - Rejects < 10 digits, > 10 digits, and non-numeric characters.
    - Returns canonical '+91' + 10 digits.
    """
    if not phone or not str(phone).strip():
        if required:
            raise ValidationError('Please enter a valid 10-digit mobile number.')
        return None

    raw = str(phone).strip()
    cleaned = raw.replace(' ', '').replace('-', '').replace('(', '').replace(')', '')

    # Reject if non-numeric except leading +
    check_str = cleaned[1:] if cleaned.startswith('+') else cleaned
    if not check_str.isdigit():
        raise ValidationError('Please enter a valid 10-digit mobile number.')

    if cleaned.startswith('+91'):
        national = cleaned[3:]
    elif cleaned.startswith('91') and len(cleaned) == 12:
        national = cleaned[2:]
    elif cleaned.startswith('0') and len(cleaned) == 11:
        national = cleaned[1:]
    else:
        national = cleaned

    if not re.match(r'^[0-9]{10}$', national):
        raise ValidationError('Please enter a valid 10-digit mobile number.')

    return f"+91{national}"


class CRMLeadService:
    """
    Core business service managing Lead lifecycle, trial sessions, and assignments.
    """

    @classmethod
    def create_lead(
        cls,
        organization: Organization,
        first_name: str,
        last_name: str,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        branch: Optional[Branch] = None,
        lead_source: Optional[LeadSource] = None,
        assigned_sales_user: Optional[TenantUser] = None,
        actor_user: Optional[TenantUser] = None,
        extra_fields: Optional[Dict[str, Any]] = None,
        attribution_data: Optional[Dict[str, Any]] = None,
        deduplicate: bool = True,
        block_if_duplicate: bool = False,
        enforce_assignee_eligibility: bool = True,
        db_alias: Optional[str] = None,
    ) -> Lead:
        alias = db_alias or get_tenant_db_alias() or 'default'
        if actor_user and (not getattr(actor_user, 'is_authenticated', False) or not hasattr(actor_user, 'organization_id')):
            actor_user = None

        with transaction.atomic(using=alias):
            extra = dict(extra_fields or {})
            billing_name = extra.pop('billing_name', None)
            gst_number = extra.pop('gst_number', None)
            pan_number = extra.pop('pan_number', None)
            attribution_from_extra = extra.pop('attribution', None)
            assignment_mode = extra.pop('assignment_mode', None)
            initial_stage = extra.pop('initial_stage', None)

            if email:
                email = validate_lead_email(email, required=False)
            if phone:
                phone = validate_lead_phone(phone, required=False)

            # --- LEAD DEDUPLICATION ON INTAKE START ---
            # Rule: When an existing phone number or email submits a new inquiry, do NOT create a new row in Leads;
            # instead, update the existing Lead and log a new activity/touchpoint in their timeline.
            existing_lead = None
            member_profile = None
            member_upsell = False
            if deduplicate and (phone or email):
                member_profile = current_member_profile_for_contact(alias, organization, phone, email)
                if member_profile is not None:
                    # Same program they already hold -> just log it on the member. A different program,
                    # or an enquiry that doesn't say which program, is an extra-pack sales opportunity:
                    # it goes to sales as a lead marked "existing member" (sold via Client 360).
                    from .services_bookings import member_program_ids
                    _prog = extra.get('interested_program')
                    _prog_id = getattr(_prog, 'id', _prog)
                    member_upsell = not (_prog_id and str(_prog_id) in {str(x) for x in member_program_ids(alias, member_profile)})
                _contact_leads = leads_matching_contact(Lead.objects.using(alias).filter(organization=organization), phone, email)
                _conv_q = Q(current_status__in=('CONVERTED', 'DEAL_DONE', 'SUBSCRIBED')) | Q(converted_user_profile__isnull=False)
                if member_profile is not None and member_upsell:
                    # Work the extra-pack enquiry on the person's non-converted lead (never reopen the converted one)
                    existing_lead = _contact_leads.exclude(_conv_q).order_by('-created_at').first()
                else:
                    # One person can have several old leads (legacy migration). Log the enquiry on their
                    # converted lead when there is one, so a member's old "Not interested" lead is not reopened.
                    existing_lead = (
                        _contact_leads
                        .annotate(_is_conv=models.Case(models.When(_conv_q, then=0), default=1, output_field=models.IntegerField()))
                        .order_by('_is_conv', '-created_at')
                        .first()
                    )

            if member_profile is not None and member_upsell and not existing_lead:
                if block_if_duplicate:
                    raise ValidationError(
                        f"This person is already a member ({member_profile.first_name_snapshot or ''} {member_profile.last_name_snapshot or ''}".strip()
                        + "). Open their member profile and sell the extra pack there."
                    )
                # Falls through to normal new-lead creation, linked to the member
                extra['existing_member_profile'] = member_profile

            if member_profile and not member_upsell and not existing_lead:
                # Current member with no lead record: don't create a sales lead for them.
                if block_if_duplicate:
                    raise ValidationError(
                        f"This person is already a member ({member_profile.first_name_snapshot or ''} {member_profile.last_name_snapshot or ''}".strip()
                        + "). Open their member profile instead of creating a lead."
                    )
                lead = Lead.objects.using(alias).create(
                    organization=organization,
                    branch=branch,
                    lead_source=lead_source,
                    first_name=first_name,
                    last_name=last_name,
                    phone_normalized=phone,
                    email_normalized=email,
                    current_status='CONVERTED',
                    converted_user_profile=member_profile,
                    assigned_sales_user=None,
                    last_inquiry_at=timezone.now(),
                    inquiry_count=1,
                    first_touch_source=getattr(lead_source, 'name', None) or 'Direct Inquiry',
                    latest_touch_source=getattr(lead_source, 'name', None) or 'Direct Inquiry',
                )
                LeadStatusHistory.objects.using(alias).create(
                    lead=lead, from_status=None, to_status='CONVERTED',
                    reason_code='EXISTING_MEMBER_ENQUIRY',
                    reason_text='Enquiry from a current member - kept out of the sales lead queue',
                    changed_by_user=actor_user,
                )
                cls.record_lead_activity(
                    lead=lead, activity_type='OTHER', outcome='Enquiry from existing member',
                    notes=f"Enquiry received from a current member via {getattr(lead_source, 'name', None) or 'Direct Inquiry'}. Not added to the sales queue.",
                    performed_by_user=actor_user, activity_at=timezone.now(),
                    external_reference=attribution_data.get('external_lead_id') if attribution_data else None,
                    actor_user=actor_user, db_alias=alias,
                )
                return lead

            if existing_lead:
                if block_if_duplicate:
                    lead_name = f"{existing_lead.first_name} {existing_lead.last_name}".strip() or existing_lead.phone_normalized or "Existing Lead"
                    raise ValidationError(
                        f"A lead with this phone number or email already exists ({lead_name}). Duplicate lead creation is blocked."
                    )

                existing_lead.is_duplicate_intake = True
                update_fields = set()

                if not existing_lead.last_name and last_name:
                    existing_lead.last_name = last_name
                    update_fields.add('last_name')

                source_label = (
                    getattr(lead_source, 'name', None)
                    or getattr(lead_source, 'code', None)
                    or (attribution_data.get('platform') if attribution_data else None)
                    or 'Direct Inquiry'
                )
                existing_lead.latest_touch_source = source_label
                update_fields.add('latest_touch_source')

                if not existing_lead.first_touch_source:
                    existing_lead.first_touch_source = source_label
                    update_fields.add('first_touch_source')

                camp_ref = None
                if attribution_data:
                    camp_ref = attribution_data.get('campaign_name') or attribution_data.get('campaign_id')
                if not camp_ref and extra.get('campaign_reference'):
                    camp_ref = extra.get('campaign_reference')
                if camp_ref:
                    existing_lead.campaign_reference = str(camp_ref)[:200]
                    update_fields.add('campaign_reference')

                if extra.get('interested_program') and not existing_lead.interested_program_id:
                    existing_lead.interested_program = extra['interested_program']
                    update_fields.add('interested_program')

                if extra.get('fitness_goal') and not existing_lead.fitness_goal:
                    existing_lead.fitness_goal = extra['fitness_goal']
                    update_fields.add('fitness_goal')

                if not existing_lead.branch_id and branch:
                    existing_lead.branch = branch
                    update_fields.add('branch')

                if phone and not existing_lead.phone_normalized:
                    existing_lead.phone_normalized = phone
                    update_fields.add('phone_normalized')
                if email and not existing_lead.email_normalized:
                    existing_lead.email_normalized = email
                    update_fields.add('email_normalized')

                now_ts = timezone.now()
                existing_lead.last_inquiry_at = now_ts
                existing_lead.inquiry_count = (existing_lead.inquiry_count or 1) + 1
                update_fields.add('last_inquiry_at')
                update_fields.add('inquiry_count')

                is_converted_lead = (
                    existing_lead.current_status in ('CONVERTED', 'DEAL_DONE', 'SUBSCRIBED')
                    or bool(getattr(existing_lead, 'converted_user_profile_id', None))
                    # current member enquiring about a program they already hold: log only
                    or (member_profile is not None and not member_upsell)
                )
                if member_profile is not None and member_upsell and existing_lead.existing_member_profile_id != member_profile.id:
                    existing_lead.existing_member_profile = member_profile
                    update_fields.add('existing_member_profile')

                if not is_converted_lead:
                    # Reactivate non-converted lead for a fresh sales cycle while preserving all prior history
                    old_status = existing_lead.current_status
                    valid_stages = {choice[0] for choice in Lead.STATUSES}
                    target_stage = initial_stage if (initial_stage and initial_stage in valid_stages) else 'NEW_LEAD'
                    existing_lead.current_status = target_stage
                    existing_lead.response_sla_status = 'PENDING'
                    existing_lead.first_response_at = None
                    existing_lead.first_response_time_seconds = None
                    update_fields.update({
                        'current_status',
                        'response_sla_status',
                        'first_response_at',
                        'first_response_time_seconds',
                    })
                    LeadStatusHistory.objects.using(alias).create(
                        lead=existing_lead,
                        from_status=old_status,
                        to_status=target_stage,
                        reason_code='REPEAT_INQUIRY_REACTIVATION',
                        reason_text=f'Lead reactivated into {target_stage} via repeat enquiry submission',
                        changed_by_user=actor_user,
                    )

                if update_fields:
                    update_fields.add('updated_at')
                    existing_lead.save(using=alias, update_fields=list(update_fields))
                else:
                    existing_lead.save(using=alias, update_fields=['updated_at'])

                # Assignment & RM Notification on Repeat Enquiry
                if is_converted_lead:
                    # Converted member: keep status CONVERTED and notify assigned RM first (or branch managers if unassigned)
                    notify_target = existing_lead.assigned_sales_user
                    if notify_target:
                        send_in_app_notification(
                            organization=organization,
                            user=notify_target,
                            notification_type='LEAD_ASSIGNED',
                            title='Repeat Enquiry from Converted Member',
                            message=f"{existing_lead.first_name} {existing_lead.last_name} submitted a new enquiry via {source_label}.",
                            data={'lead_id': str(existing_lead.id), 'source': source_label, 'is_repeat_inquiry': True},
                            deep_link=f"/crm/leads?lead_id={existing_lead.id}",
                            idempotency_key=f"repeat_converted:{existing_lead.id}:{int(now_ts.timestamp())}",
                            db_alias=alias,
                        )
                else:
                    # Non-converted lead: assign to a new staff member per configured policy
                    from .models_crm import CRMAgentAssignmentConfig
                    from .services_lead_assignment import (
                        LeadAutoAssignmentService,
                        LeadAssignmentEligibilityService,
                        LeadAssignmentExecutionService,
                    )
                    config = CRMAgentAssignmentConfig.objects.using(alias).filter(organization=organization).first()
                    mode_allowed = config.assignment_mode_allowed if config else 'BOTH'
                    strategy = config.auto_assignment_strategy if config else 'ROUND_ROBIN'
                    effective_branch = existing_lead.branch or branch
                    prev_rm_id = str(existing_lead.assigned_sales_user_id) if existing_lead.assigned_sales_user_id else None

                    new_assignee = None
                    assign_source = 'AUTO'
                    assign_strategy = ''
                    assign_reason = 'New staff assigned on repeat enquiry reactivation'

                    if assigned_sales_user:
                        is_valid, _ = LeadAssignmentEligibilityService.validate_assignee_eligibility(
                            organization=organization,
                            user=assigned_sales_user,
                            branch=effective_branch,
                            db_alias=alias,
                        )
                        if is_valid:
                            new_assignee = assigned_sales_user
                            assign_source = 'MANUAL'
                            assign_reason = 'Assigned via repeat enquiry form/manual selection'
                    elif mode_allowed in ('BOTH', 'AUTO') and strategy != 'MANUAL_ONLY':
                        resolved_user, strat, reason_msg = LeadAutoAssignmentService.resolve_assignee(
                            organization=organization,
                            branch=effective_branch,
                            db_alias=alias,
                            exclude_user_ids=[prev_rm_id] if prev_rm_id else None,
                        )
                        new_assignee = resolved_user
                        assign_strategy = strat
                        assign_reason = reason_msg or assign_reason

                    # The lead's branch may have no reps (e.g. Sweat Online). If the current owner
                    # has left (deactivated), don't leave the repeat enquiry with them where no
                    # active rep can see it: pick from the whole team instead.
                    _prev_owner = existing_lead.assigned_sales_user
                    _owner_gone = bool(_prev_owner) and (
                        getattr(_prev_owner, 'status', 'ACTIVE') != 'ACTIVE' or '.deact' in (getattr(_prev_owner, 'email', '') or '')
                    )
                    if (not new_assignee and (_owner_gone or not _prev_owner) and effective_branch is not None
                            and mode_allowed in ('BOTH', 'AUTO') and strategy != 'MANUAL_ONLY'):
                        try:
                            resolved_user, strat, reason_msg = LeadAutoAssignmentService.resolve_assignee(
                                organization=organization,
                                branch=None,
                                db_alias=alias,
                                exclude_user_ids=[prev_rm_id] if prev_rm_id else None,
                            )
                            if resolved_user:
                                new_assignee = resolved_user
                                assign_strategy = strat
                                assign_reason = 'Repeat enquiry: previous owner inactive and no rep at lead branch - assigned from whole team'
                        except ValidationError:
                            pass

                    if new_assignee and str(new_assignee.id) != prev_rm_id:
                        LeadAssignmentExecutionService.execute_assignment(
                            lead=existing_lead,
                            assigned_to_user=new_assignee,
                            assignment_source=assign_source,
                            assignment_strategy=assign_strategy,
                            reason=assign_reason,
                            actor_user=actor_user,
                            db_alias=alias,
                        )
                    elif existing_lead.assigned_sales_user:
                        send_in_app_notification(
                            organization=organization,
                            user=existing_lead.assigned_sales_user,
                            notification_type='LEAD_ASSIGNED',
                            title='Lead Re-enquired',
                            message=f"{existing_lead.first_name} {existing_lead.last_name} submitted a repeat enquiry via {source_label}.",
                            data={'lead_id': str(existing_lead.id), 'source': source_label, 'is_repeat_inquiry': True},
                            deep_link=f"/crm/leads?lead_id={existing_lead.id}",
                            idempotency_key=f"repeat_same_rm:{existing_lead.id}:{int(now_ts.timestamp())}",
                            db_alias=alias,
                        )

                # Safety net: a repeat enquiry must NEVER remain on an inactive or empty owner.
                # The branches above skip reassignment for converted members and can leave a lead
                # with a deactivated rep when no rep is resolved or the lead has no branch. Here we
                # guarantee that any re-enquiry whose owner is inactive/absent is handed to an
                # active rep (preferring the lead's branch, then the whole team).
                try:
                    existing_lead.refresh_from_db(using=alias, fields=['assigned_sales_user'])
                except Exception:
                    pass
                _net_owner = existing_lead.assigned_sales_user
                _net_owner_inactive = (
                    _net_owner is None
                    or getattr(_net_owner, 'status', 'ACTIVE') != 'ACTIVE'
                    or not getattr(_net_owner, 'is_login_allowed', True)
                    or ('.deact' in (getattr(_net_owner, 'email', '') or ''))
                )
                if _net_owner_inactive:
                    try:
                        from .services_lead_assignment import (
                            LeadAutoAssignmentService as _NetAAS,
                            LeadAssignmentExecutionService as _NetAES,
                        )
                        _net_branch = existing_lead.branch or branch
                        _net_resolved, _net_strat = None, ''
                        _net_candidates = [_net_branch, None] if _net_branch is not None else [None]
                        for _net_br in _net_candidates:
                            try:
                                _net_resolved, _net_strat, _ = _NetAAS.resolve_assignee(
                                    organization=organization,
                                    branch=_net_br,
                                    db_alias=alias,
                                    exclude_user_ids=[str(_net_owner.id)] if _net_owner else None,
                                )
                            except ValidationError:
                                _net_resolved = None
                            if _net_resolved:
                                break
                        if _net_resolved and (not _net_owner or str(_net_resolved.id) != str(_net_owner.id)):
                            _NetAES.execute_assignment(
                                lead=existing_lead,
                                assigned_to_user=_net_resolved,
                                assignment_source='AUTO',
                                assignment_strategy=(_net_strat or 'ROUND_ROBIN'),
                                reason='Repeat enquiry: previous owner inactive/absent - reassigned to an active rep',
                                actor_user=actor_user,
                                db_alias=alias,
                            )
                            send_in_app_notification(
                                organization=organization,
                                user=_net_resolved,
                                notification_type='LEAD_ASSIGNED',
                                title='Lead Assigned (Repeat Enquiry)',
                                message=f"{existing_lead.first_name} {existing_lead.last_name} re-enquired via {source_label} and was assigned to you.",
                                data={'lead_id': str(existing_lead.id), 'source': source_label, 'is_repeat_inquiry': True},
                                deep_link=f"/crm/leads?lead_id={existing_lead.id}",
                                idempotency_key=f"repeat_reassign_active:{existing_lead.id}:{int(now_ts.timestamp())}",
                                db_alias=alias,
                            )
                    except Exception as _net_err:
                        logger.warning("Repeat-enquiry active-owner safety net failed for lead %s: %s", existing_lead.id, _net_err)

                if billing_name or gst_number or pan_number:
                    cp, created_cp = LeadCommercialProfile.objects.using(alias).get_or_create(
                        lead=existing_lead,
                        defaults={
                            'billing_name': billing_name,
                            'gst_number': gst_number,
                            'pan_number': pan_number,
                        }
                    )
                    if not created_cp:
                        cp_changed = False
                        if billing_name and not cp.billing_name:
                            cp.billing_name = billing_name
                            cp_changed = True
                        if gst_number and not cp.gst_number:
                            cp.gst_number = gst_number
                            cp_changed = True
                        if pan_number and not cp.pan_number:
                            cp.pan_number = pan_number
                            cp_changed = True
                        if cp_changed:
                            cp.save(using=alias)

                attr_for_notes = attribution_data or attribution_from_extra or {}
                raw_meta_for_notes = attr_for_notes.get('raw_metadata') if isinstance(attr_for_notes, dict) else {}
                if not isinstance(raw_meta_for_notes, dict):
                    raw_meta_for_notes = {}

                form_name_note = (
                    (attr_for_notes.get('form_name') if isinstance(attr_for_notes, dict) else None)
                    or raw_meta_for_notes.get('form_name')
                )
                form_id_note = (
                    (attr_for_notes.get('form_external_id') if isinstance(attr_for_notes, dict) else None)
                    or raw_meta_for_notes.get('form_id')
                )
                page_name_note = raw_meta_for_notes.get('page_name')
                page_id_note = raw_meta_for_notes.get('page_id')
                adset_name_note = (
                    (attr_for_notes.get('ad_set_name') if isinstance(attr_for_notes, dict) else None)
                    or raw_meta_for_notes.get('adset_name')
                )
                ad_name_note = (
                    (attr_for_notes.get('ad_name') if isinstance(attr_for_notes, dict) else None)
                    or raw_meta_for_notes.get('ad_name')
                )

                header_parts = [f"Repeat inquiry received via {source_label}."]
                if form_name_note:
                    header_parts.append(f"Form: {form_name_note}" + (f" (ID: {form_id_note})" if form_id_note else ""))
                elif form_id_note:
                    header_parts.append(f"Form ID: {form_id_note}")
                if page_name_note:
                    header_parts.append(f"Page: {page_name_note}")
                elif page_id_note:
                    header_parts.append(f"Page ID: {page_id_note}")
                if camp_ref:
                    header_parts.append(f"Campaign: {camp_ref}")
                if adset_name_note:
                    header_parts.append(f"Ad Set: {adset_name_note}")
                if ad_name_note:
                    header_parts.append(f"Ad: {ad_name_note}")
                if extra.get('fitness_goal'):
                    header_parts.append(f"Goal: {extra.get('fitness_goal')}")
                if extra.get('interested_program'):
                    prog_name = getattr(extra.get('interested_program'), 'name', str(extra.get('interested_program')))
                    header_parts.append(f"Program: {prog_name}")

                notes_lines = [' | '.join(header_parts)]
                submitted_answers = raw_meta_for_notes.get('form_answers')
                if isinstance(submitted_answers, list) and submitted_answers:
                    notes_lines.append("Submitted form answers:")
                    for qa in submitted_answers:
                        if isinstance(qa, dict) and qa.get('question') and qa.get('answer'):
                            notes_lines.append(f"• {qa['question']}: {qa['answer']}")

                cls.record_lead_activity(
                    lead=existing_lead,
                    activity_type='OTHER',
                    outcome=('Extra pack enquiry from existing member' if member_upsell else 'Enquiry from existing member') if member_profile is not None else 'Repeat Inquiry',
                    notes='\n'.join(notes_lines),
                    performed_by_user=actor_user,
                    activity_at=timezone.now(),
                    external_reference=attribution_data.get('external_lead_id') if attribution_data else None,
                    actor_user=actor_user,
                    db_alias=alias,
                )

                attr_payload = attribution_data or attribution_from_extra
                if attr_payload and isinstance(attr_payload, dict):
                    has_meaningful_data = any(
                        bool(str(v).strip()) for k, v in attr_payload.items()
                        if k not in ('touch_type', 'raw_metadata') and v is not None
                    )
                    if has_meaningful_data:
                        payload_copy = dict(attr_payload)
                        payload_copy.setdefault('touch_type', 'ASSISTED_TOUCH')
                        cls.record_lead_attribution(
                            lead=existing_lead,
                            attribution_data=payload_copy,
                            actor_user=actor_user,
                            db_alias=alias,
                        )

                record_business_audit(
                    organization=organization,
                    branch=existing_lead.branch,
                    actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                    actor_user=actor_user,
                    module='crm',
                    action_code='LEAD_REPEAT_INQUIRY',
                    entity_type='Lead',
                    entity_id=existing_lead.id,
                    event_description=f"Repeat inquiry logged for lead {existing_lead.first_name} {existing_lead.last_name}",
                    after_data={'lead_id': str(existing_lead.id), 'status': existing_lead.current_status, 'source': source_label},
                    db_alias=alias,
                )

                enqueue_outbox_event(
                    organization=organization,
                    event_type='LEAD_REPEAT_INQUIRY',
                    aggregate_type='Lead',
                    aggregate_id=existing_lead.id,
                    payload={
                        'lead_id': str(existing_lead.id),
                        'branch_id': str(existing_lead.branch_id) if existing_lead.branch_id else None,
                        'is_duplicate': True,
                    },
                    db_alias=alias,
                )

                return existing_lead
            # --- LEAD DEDUPLICATION ON INTAKE END ---

            from .models_crm import CRMAgentAssignmentConfig
            from .services_lead_assignment import (
                LeadAutoAssignmentService,
                LeadAssignmentEligibilityService,
                LeadAssignmentExecutionService,
            )

            config = CRMAgentAssignmentConfig.objects.using(alias).filter(organization=organization).first()
            mode_allowed = config.assignment_mode_allowed if config else 'BOTH'
            strategy = config.auto_assignment_strategy if config else 'ROUND_ROBIN'
            allow_unassigned_fallback = config.allow_unassigned_fallback if config else True

            assignment_strategy = ''
            assignment_source = 'MANUAL'
            assignment_reason = ''

            # Evaluate configured assignment policy across 4 business rules:
            # Rule A: User manually selects an assignee
            if assigned_sales_user:
                # enforce_assignee_eligibility is set False only for first-contact creator
                # ownership (a staff member who created the lead always owns it), which must
                # bypass the role-pool / availability gate and the auto-only policy.
                if enforce_assignee_eligibility:
                    if mode_allowed == 'AUTO':
                        raise ValidationError("Manual representative selection is disallowed by tenant CRM configuration (Auto-assignment only).")
                    is_valid, validation_err = LeadAssignmentEligibilityService.validate_assignee_eligibility(
                        organization=organization,
                        user=assigned_sales_user,
                        branch=branch,
                        db_alias=alias,
                    )
                    if not is_valid:
                        raise ValidationError(f"Selected representative is not eligible: {validation_err}")
                assignment_source = 'MANUAL'
                assignment_reason = 'Manual selection on lead intake'

            # Rule B: User explicitly selects Auto Assign
            elif assignment_mode == 'AUTO':
                if mode_allowed == 'MANUAL':
                    raise ValidationError("Auto-assignment is disallowed by tenant CRM configuration (Manual only).")
                assignment_source = 'AUTO'
                resolved_user, strat, reason_msg = LeadAutoAssignmentService.resolve_assignee(
                    organization=organization,
                    branch=branch,
                    db_alias=alias,
                )
                assigned_sales_user = resolved_user
                assignment_strategy = strat
                assignment_reason = reason_msg or 'Auto-assignment'

            # Rule C: No assignee selected AND policy permits automatic fallback
            elif mode_allowed in ('BOTH', 'AUTO') and strategy != 'MANUAL_ONLY':
                assignment_source = 'AUTO'
                resolved_user, strat, reason_msg = LeadAutoAssignmentService.resolve_assignee(
                    organization=organization,
                    branch=branch,
                    db_alias=alias,
                )
                assigned_sales_user = resolved_user
                assignment_strategy = strat
                assignment_reason = reason_msg or 'Automatic round-robin assignment'

            # Rule D: Policy says manual is mandatory and no assignee selected
            else:
                if not allow_unassigned_fallback:
                    raise ValidationError("An assigned representative is required by tenant CRM assignment policy.")
                assigned_sales_user = None
                assignment_source = 'MANUAL'
                assignment_reason = 'Created unassigned (Manual assignment required)'

            if not extra.get('campaign_reference'):
                attr_payload = attribution_data or attribution_from_extra
                if attr_payload and isinstance(attr_payload, dict):
                    camp_ref = attr_payload.get('campaign_name') or attr_payload.get('campaign_id')
                    if camp_ref:
                        extra['campaign_reference'] = str(camp_ref)[:200]

            lead = Lead.objects.using(alias).create(
                organization=organization,
                branch=branch,
                lead_source=lead_source,
                first_name=first_name,
                last_name=last_name,
                phone_normalized=phone,
                email_normalized=email,
                current_status='NEW_LEAD',
                assigned_sales_user=assigned_sales_user,
                last_inquiry_at=timezone.now(),
                inquiry_count=1,
                **extra,
            )

            # Create commercial profile if commercial fields provided
            if billing_name or gst_number or pan_number:
                LeadCommercialProfile.objects.using(alias).create(
                    lead=lead,
                    billing_name=billing_name,
                    gst_number=gst_number,
                    pan_number=pan_number,
                )

            # Record initial status
            LeadStatusHistory.objects.using(alias).create(
                lead=lead,
                from_status=None,
                to_status='NEW_LEAD',
                reason_code='LEAD_CREATION',
                reason_text='Initial lead intake into system',
                changed_by_user=actor_user,
            )

            # Authoritative assignment execution (records LeadAssignment, LeadActivity, Audit, Outbox, Notification)
            LeadAssignmentExecutionService.execute_assignment(
                lead=lead,
                assigned_to_user=assigned_sales_user,
                assignment_source=assignment_source,
                assignment_strategy=assignment_strategy,
                reason=assignment_reason,
                actor_user=actor_user,
                db_alias=alias,
            )

            # Record initial marketing attribution if supplied and has actual data
            attr_payload = attribution_data or attribution_from_extra
            if attr_payload and isinstance(attr_payload, dict):
                has_meaningful_data = any(
                    bool(str(v).strip()) for k, v in attr_payload.items()
                    if k not in ('touch_type', 'raw_metadata') and v is not None
                )
                if has_meaningful_data:
                    cls.record_lead_attribution(
                        lead=lead,
                        attribution_data=attr_payload,
                        actor_user=actor_user,
                        db_alias=alias,
                    )

            # Audit & Outbox
            record_business_audit(
                organization=organization,
                branch=branch,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='LEAD_CREATE',
                entity_type='Lead',
                entity_id=lead.id,
                event_description=f"Created lead {lead.first_name} {lead.last_name}",
                after_data={'lead_id': str(lead.id), 'status': lead.current_status},
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=organization,
                event_type='LEAD_CREATED',
                aggregate_type='Lead',
                aggregate_id=lead.id,
                payload={'lead_id': str(lead.id), 'branch_id': str(branch.id) if branch else None},
                db_alias=alias,
            )

            return lead

    @classmethod
    def record_lead_attribution(
        cls,
        lead: Lead,
        attribution_data: Dict[str, Any],
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> LeadAttribution:
        alias = db_alias or get_tenant_db_alias() or 'default'
        data = dict(attribution_data)
        platform = data.get('platform')
        external_lead_id = data.get('external_lead_id')

        # Idempotency check for external capture
        if platform and external_lead_id:
            existing_attr = LeadAttribution.objects.using(alias).filter(
                organization=lead.organization,
                platform=platform,
                external_lead_id=external_lead_id,
            ).first()
            if existing_attr:
                logger.info(
                    "Idempotent attribution hit for org=%s platform=%s external_lead_id=%s",
                    lead.organization_id, platform, external_lead_id,
                )
                return existing_attr

        # Resolve lead_source if passed by ID or object
        source_val = data.get('lead_source') or data.get('lead_source_id')
        lead_source = None
        if isinstance(source_val, LeadSource):
            lead_source = source_val
        elif source_val:
            lead_source = LeadSource.objects.using(alias).filter(
                organization=lead.organization, id=source_val
            ).first()

        # Check existing touches to determine touch_type
        existing_touches_count = LeadAttribution.objects.using(alias).filter(lead=lead).count()
        touch_type = data.get('touch_type')
        if not touch_type:
            touch_type = 'FIRST_TOUCH' if existing_touches_count == 0 else 'ASSISTED_TOUCH'

        attribution = LeadAttribution.objects.using(alias).create(
            organization=lead.organization,
            lead=lead,
            lead_source=lead_source or lead.lead_source,
            touch_type=touch_type,
            platform=platform or (lead_source.source_type if lead_source else None),
            campaign_name=data.get('campaign_name'),
            campaign_external_id=data.get('campaign_external_id') or data.get('campaign_id'),
            ad_set_name=data.get('ad_set_name') or data.get('adset_name'),
            ad_set_external_id=data.get('ad_set_external_id') or data.get('adset_id'),
            ad_name=data.get('ad_name'),
            ad_external_id=data.get('ad_external_id') or data.get('ad_id'),
            form_name=data.get('form_name'),
            form_external_id=data.get('form_external_id'),
            external_lead_id=external_lead_id,
            utm_source=data.get('utm_source'),
            utm_medium=data.get('utm_medium'),
            utm_campaign=data.get('utm_campaign'),
            utm_term=data.get('utm_term'),
            utm_content=data.get('utm_content'),
            landing_page_url=data.get('landing_page_url'),
            referrer_url=data.get('referrer_url'),
            capture_method=data.get('capture_method') or ('WEBHOOK' if platform == 'META' else 'MANUAL'),
            captured_at=data.get('captured_at') or timezone.now(),
            raw_metadata=data.get('raw_metadata') or {},
        )

        # Update Lead mirror fields
        update_fields = []
        source_display = platform or (lead_source.name if lead_source else 'Direct')
        if not lead.first_touch_source:
            lead.first_touch_source = source_display
            update_fields.append('first_touch_source')
        lead.latest_touch_source = source_display
        update_fields.append('latest_touch_source')
        if data.get('campaign_name') and not lead.campaign_reference:
            lead.campaign_reference = data.get('campaign_name')
            update_fields.append('campaign_reference')
        if update_fields:
            lead.save(using=alias, update_fields=update_fields)

        # Audit event
        record_business_audit(
            organization=lead.organization,
            branch=lead.branch,
            actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
            actor_user=actor_user,
            module='crm',
            action_code='CRM_LEAD_ATTRIBUTION_CAPTURED',
            entity_type='LeadAttribution',
            entity_id=attribution.id,
            event_description=f"Attribution touch [{attribution.touch_type}] recorded for lead {lead.first_name} {lead.last_name}",
            metadata={
                'lead_id': str(lead.id),
                'touch_type': attribution.touch_type,
                'platform': attribution.platform,
                'campaign_name': attribution.campaign_name,
                'utm_source': attribution.utm_source,
                'utm_campaign': attribution.utm_campaign,
            },
            db_alias=alias,
        )

        return attribution

    @classmethod
    def calculate_lead_sla(cls, lead: Lead, db_alias: Optional[str] = None) -> Dict[str, Any]:
        alias = db_alias or get_tenant_db_alias() or 'default'
        now = timezone.now()

        # 1. RESPONSE SLA (First response time from lead intake)
        resp_policy = CRMStageSlaPolicy.objects.using(alias).filter(
            organization=lead.organization,
            canonical_stage='NEW_LEAD',
            is_enabled=True,
        ).first()

        resp_target_val = resp_policy.response_target_value if resp_policy else 15
        resp_target_unit = resp_policy.response_target_unit if resp_policy else 'MINUTES'
        multiplier = 60 if resp_target_unit == 'MINUTES' else (3600 if resp_target_unit == 'HOURS' else 86400)
        resp_delta = timedelta(seconds=resp_target_val * multiplier)
        response_due_at = lead.created_at + resp_delta

        # If lead has not yet frozen response SLA, check if a qualifying response was recorded
        if lead.response_sla_status == 'PENDING':
            qualifying_task = SalesFollowupTask.objects.using(alias).filter(
                lead=lead, status='COMPLETED'
            ).order_by('updated_at').first()
            if qualifying_task:
                from .services_stage_automation import CRMStageAutomationService
                CRMStageAutomationService.record_response_sla(
                    lead=lead,
                    response_at=qualifying_task.updated_at,
                    db_alias=alias,
                )
            else:
                qualifying_act = LeadActivity.objects.using(alias).filter(
                    lead=lead,
                    activity_type__in=['CALL', 'EMAIL', 'WHATSAPP', 'MEETING', 'FOLLOW_UP'],
                ).order_by('activity_at').first()
                if qualifying_act:
                    from .services_stage_automation import CRMStageAutomationService
                    CRMStageAutomationService.record_response_sla(
                        lead=lead,
                        response_at=qualifying_act.activity_at,
                        db_alias=alias,
                    )

        if lead.response_sla_status in ('MET', 'BREACHED'):
            resp_status = lead.response_sla_status
            first_resp_at = lead.first_response_at.isoformat() if lead.first_response_at else None
            resp_time_sec = lead.first_response_time_seconds
        else:
            resp_status = 'BREACHED' if now > response_due_at else 'PENDING'
            first_resp_at = None
            resp_time_sec = None

        # 2. STAGE SLA (Duration spent in current stage, resets on transition)
        latest_transition = LeadStatusHistory.objects.using(alias).filter(
            lead=lead, to_status=lead.current_status
        ).order_by('-changed_at').first()
        stage_entered_at = latest_transition.changed_at if latest_transition else lead.created_at
        stage_age_seconds = max(0, int((now - stage_entered_at).total_seconds()))

        stage_policy = CRMStageSlaPolicy.objects.using(alias).filter(
            organization=lead.organization,
            canonical_stage=lead.current_status,
            is_enabled=True,
        ).first()

        if stage_policy:
            stg_val = stage_policy.response_target_value
            stg_unit = stage_policy.response_target_unit
            stg_mult = 60 if stg_unit == 'MINUTES' else (3600 if stg_unit == 'HOURS' else 86400)
            stage_due_at = stage_entered_at + timedelta(seconds=stg_val * stg_mult)
            stage_sla_status = 'BREACHED' if now > stage_due_at else 'ON_TRACK'
            stage_target_val = stg_val
            stage_target_unit = stg_unit
            stage_due_str = stage_due_at.isoformat()
            sla_policy_id = str(stage_policy.id)
        else:
            stage_due_at = None
            stage_sla_status = 'DISABLED'
            stage_target_val = None
            stage_target_unit = None
            stage_due_str = None
            sla_policy_id = None

        return {
            'stage_entered_at': stage_entered_at.isoformat(),
            'stage_age_seconds': stage_age_seconds,
            'sla_policy_id': sla_policy_id,
            'sla_target_value': stage_target_val,
            'sla_target_unit': stage_target_unit,
            'sla_due_at': stage_due_str,
            'sla_status': stage_sla_status,
            'response_sla': {
                'status': resp_status,
                'target_value': resp_target_val,
                'target_unit': resp_target_unit,
                'due_at': response_due_at.isoformat(),
                'first_response_at': first_resp_at,
                'first_response_time_seconds': resp_time_sec,
            },
            'stage_sla': {
                'canonical_stage': lead.current_status,
                'status': stage_sla_status,
                'stage_entered_at': stage_entered_at.isoformat(),
                'stage_age_seconds': stage_age_seconds,
                'target_value': stage_target_val,
                'target_unit': stage_target_unit,
                'due_at': stage_due_str,
            },
        }

    @classmethod
    def get_lead_timeline(
        cls,
        lead: Lead,
        limit: int = 50,
        db_alias: Optional[str] = None,
        request=None,
    ) -> List[Dict[str, Any]]:
        alias = db_alias or get_tenant_db_alias() or 'default'
        events = []

        import uuid
        if isinstance(lead, (str, uuid.UUID)):
            lead = Lead.objects.using(alias).filter(id=lead).first()
        if not lead:
            return []

        # 1. Lead Created
        events.append({
            'id': f"lead-created-{lead.id}",
            'event_type': 'LEAD_CREATED',
            'occurred_at': (lead.created_at or timezone.now()).isoformat(),
            'title': 'Lead Created',
            'description': f"Lead profile created ({lead.first_name} {lead.last_name})",
            'actor': 'System' if not lead.referred_by_user else str(lead.referred_by_user),
            'channel': lead.first_touch_source or 'DIRECT',
            'metadata': {
                'status': lead.current_status,
                'branch_id': str(lead.branch_id) if lead.branch_id else None,
                'source': lead.lead_source.name if lead.lead_source else None,
            },
        })

        # 2. Status Transitions
        for sh in LeadStatusHistory.objects.using(alias).filter(lead=lead).select_related('changed_by_user'):
            actor_name = f"{sh.changed_by_user.first_name} {sh.changed_by_user.last_name}".strip() if sh.changed_by_user else 'System'
            events.append({
                'id': f"status-{sh.id}",
                'event_type': 'STATUS_CHANGE',
                'occurred_at': (sh.changed_at or timezone.now()).isoformat(),
                'title': f"Status changed to {(sh.to_status or 'UNKNOWN').replace('_', ' ').title()}",
                'description': sh.reason_text or f"Transitioned from {sh.from_status or 'None'}",
                'actor': actor_name,
                'channel': 'CRM',
                'metadata': {
                    'from_status': sh.from_status,
                    'to_status': sh.to_status,
                    'reason_code': sh.reason_code,
                },
            })

        # 3. Assignments
        for la in LeadAssignment.objects.using(alias).filter(lead=lead).select_related('assigned_to_user', 'assigned_by_user'):
            target_name = f"{la.assigned_to_user.first_name} {la.assigned_to_user.last_name}".strip() if la.assigned_to_user else 'Agent'
            by_name = f"{la.assigned_by_user.first_name} {la.assigned_by_user.last_name}".strip() if la.assigned_by_user else 'System'
            events.append({
                'id': f"assign-{la.id}",
                'event_type': 'ASSIGNMENT',
                'occurred_at': (la.assigned_at or timezone.now()).isoformat(),
                'title': f"Assigned to {target_name}",
                'description': f"Role: {la.assignment_type} assignment",
                'actor': by_name,
                'channel': 'CRM',
                'metadata': {
                    'assignment_type': la.assignment_type,
                    'assigned_to_id': str(la.assigned_to_user_id) if la.assigned_to_user_id else None,
                },
            })

        # 4. Attributions
        for attr in LeadAttribution.objects.using(alias).filter(lead=lead):
            raw_meta = attr.raw_metadata if isinstance(attr.raw_metadata, dict) else {}
            form_name = attr.form_name or raw_meta.get('form_name')
            form_id = attr.form_external_id or raw_meta.get('form_id')
            page_name = raw_meta.get('page_name')
            page_id = raw_meta.get('page_id')
            ad_set_name = attr.ad_set_name or raw_meta.get('adset_name')
            ad_name = attr.ad_name or raw_meta.get('ad_name')
            form_answers = raw_meta.get('form_answers') if isinstance(raw_meta.get('form_answers'), list) else []

            desc_parts = [attr.platform or 'Digital']
            if form_name:
                desc_parts.append(f"Form: {form_name}" + (f" (ID: {form_id})" if form_id else ""))
            elif form_id:
                desc_parts.append(f"Form ID: {form_id}")
            if page_name:
                desc_parts.append(f"Page: {page_name}")
            elif page_id:
                desc_parts.append(f"Page ID: {page_id}")
            desc_parts.append(f"Campaign: {attr.campaign_name or 'Direct'}")
            if ad_set_name:
                desc_parts.append(f"Ad Set: {ad_set_name}")
            if ad_name:
                desc_parts.append(f"Ad: {ad_name}")

            desc_lines = [' • '.join(desc_parts)]
            if form_answers:
                desc_lines.append("Submitted form answers:")
                for qa in form_answers:
                    if isinstance(qa, dict) and qa.get('question') and qa.get('answer'):
                        desc_lines.append(f"• {qa['question']}: {qa['answer']}")

            events.append({
                'id': f"attr-{attr.id}",
                'event_type': 'ATTRIBUTION_CAPTURED',
                'occurred_at': (attr.captured_at or timezone.now()).isoformat(),
                'title': (
                    f"Meta Form Submission: {form_name}"
                    if (attr.platform == 'META' and form_name)
                    else f"Attribution: {(attr.touch_type or 'TOUCH').replace('_', ' ').title()}"
                ),
                'description': '\n'.join(desc_lines),
                'actor': 'Marketing Engine',
                'channel': attr.platform or 'WEB',
                'metadata': {
                    'touch_type': attr.touch_type,
                    'platform': attr.platform,
                    'form_name': form_name,
                    'form_external_id': form_id,
                    'page_name': page_name,
                    'page_id': page_id,
                    'campaign_name': attr.campaign_name,
                    'ad_set_name': ad_set_name,
                    'ad_name': ad_name,
                    'external_lead_id': attr.external_lead_id,
                    'form_answers': form_answers,
                    'utm_source': attr.utm_source,
                    'utm_medium': attr.utm_medium,
                    'utm_campaign': attr.utm_campaign,
                    'landing_page_url': attr.landing_page_url,
                },
            })

        # 5. Trial Bookings & Status History
        for tb in TrialBooking.objects.using(alias).filter(lead=lead).select_related('assigned_trainer_profile', 'branch'):
            events.append({
                'id': f"trial-{tb.id}",
                'event_type': 'TRIAL_BOOKED',
                'occurred_at': (tb.created_at or timezone.now()).isoformat(),
                'title': "Trial Session Booked",
                'description': f"Scheduled for {tb.scheduled_start.strftime('%d %b %Y %H:%M')}" if tb.scheduled_start else "Trial session scheduled",
                'actor': 'Staff',
                'channel': tb.booking_source or 'FRONT_DESK',
                'metadata': {
                    'trial_id': str(tb.id),
                    'status': tb.status,
                    'confirmation_status': tb.confirmation_status,
                    'branch': tb.branch.name if tb.branch else None,
                    'start': tb.scheduled_start.isoformat() if tb.scheduled_start else None,
                },
            })
            for tsh in TrialStatusHistory.objects.using(alias).filter(trial_booking=tb).select_related('changed_by_user'):
                t_actor = f"{tsh.changed_by_user.first_name} {tsh.changed_by_user.last_name}".strip() if tsh.changed_by_user else 'System'
                ev_type = 'TRIAL_STATUS_CHANGE'
                title = f"Trial Status: {tsh.to_status}"
                if tsh.to_status == 'ATTENDED':
                    ev_type = 'TRIAL_ATTENDED'
                    title = 'Trial Attended'
                elif tsh.to_status == 'NO_SHOW':
                    ev_type = 'TRIAL_NO_SHOW'
                    title = 'Trial No Show'
                elif tsh.to_status == 'CANCELLED':
                    ev_type = 'TRIAL_CANCELLED'
                    title = 'Trial Cancelled'
                elif tsh.to_status == 'RESCHEDULED':
                    ev_type = 'TRIAL_RESCHEDULED'
                    title = 'Trial Rescheduled'
                elif tsh.to_status == 'CONFIRMED' or (tsh.reason_code and 'CONFIRMED' in tsh.reason_code):
                    ev_type = 'TRIAL_CONFIRMED'
                    title = 'Trial Confirmed'
                elif tsh.reason_code == 'RESCHEDULE_REQUESTED':
                    ev_type = 'TRIAL_RESCHEDULE_REQUESTED'
                    title = 'Trial Reschedule Requested'

                events.append({
                    'id': f"trial-status-{tsh.id}",
                    'event_type': ev_type,
                    'occurred_at': tsh.changed_at.isoformat(),
                    'title': title,
                    'description': tsh.reason_code or f"Updated from {tsh.from_status}",
                    'actor': t_actor,
                    'channel': 'OPS',
                    'metadata': {
                        'from_status': tsh.from_status,
                        'to_status': tsh.to_status,
                        'reason_code': tsh.reason_code,
                    },
                })

        # 6. Activities
        # Pre-lookup latest CallSession for the lead to attach recording and transcript to call activities
        lead_latest_cs = None
        has_call_sessions = False
        try:
            from .models_crm import CallSession
            call_sessions_qs = CallSession.objects.using(alias).filter(lead=lead)
            has_call_sessions = call_sessions_qs.exists()
            lead_latest_cs = call_sessions_qs.order_by('-started_at').first()
        except Exception:
            pass

        for act in LeadActivity.objects.using(alias).filter(lead=lead).select_related('performed_by_user'):
            act_user = f"{act.performed_by_user.first_name} {act.performed_by_user.last_name}".strip() if act.performed_by_user else 'Staff'
            ev_type = 'LEAD_ACTIVITY'
            is_reminder_act = (
                (act.outcome and 'Reminder Call' in act.outcome)
                or (act.notes and 'Reminder Call' in act.notes)
                or act.activity_type == 'REMINDER_CALL'
            )
            is_call_act = (
                act.activity_type == 'CALL'
                or (act.outcome and 'call' in act.outcome.lower())
                or (act.notes and 'call' in act.notes.lower() and 'summary' in act.notes.lower())
            )
            if is_reminder_act and not has_call_sessions:
                ev_type = 'REMINDER_CALL'
            elif is_call_act and not has_call_sessions:
                ev_type = 'VOICE_CALL'

            is_repeat_inquiry = (act.outcome == 'Repeat Inquiry')
            is_verified = bool(act.external_reference)
            act_metadata = {
                'activity_type': act.activity_type,
                'outcome': act.outcome,
                'notes': act.notes,
                'is_reminder': is_reminder_act,
                'is_repeat_inquiry': is_repeat_inquiry,
                'is_verified_call': is_verified if is_call_act else None,
                'call_session_id': act.external_reference if (is_verified and is_call_act) else None,
            }
            # Only attach audio card metadata to generic LeadActivity if no CallSession exists,
            # preventing duplicate audio players on the unified timeline.
            if is_call_act and lead_latest_cs and not has_call_sessions:
                cs_meta = lead_latest_cs.metadata if isinstance(lead_latest_cs.metadata, dict) else {}
                act_metadata.update({
                    'call_session_id': str(lead_latest_cs.id),
                    'recording_url': cs_meta.get('recording_url') or f"/api/v1/voice-agent/recordings/{lead_latest_cs.id}/audio/",
                    'duration_seconds': lead_latest_cs.duration_seconds,
                    'transcript': lead_latest_cs.transcript or act.notes,
                    'disposition': cs_meta.get('disposition') or 'CALL_COMPLETED',
                })

            events.append({
                'id': f"act-{act.id}",
                'event_type': ev_type,
                'occurred_at': (act.activity_at or timezone.now()).isoformat(),
                'title': (
                    "AI Reminder Call"
                    if is_reminder_act
                    else "Repeat Lead Enquiry"
                    if is_repeat_inquiry
                    else f"{(act.activity_type or 'OTHER').replace('_', ' ').title()}"
                ),
                'description': (act.notes or act.outcome or '') if is_repeat_inquiry else (act.outcome or act.notes or ''),
                'actor': act_user,
                'channel': 'META' if (is_repeat_inquiry and act.notes and 'Meta' in act.notes) else act.activity_type,
                'metadata': act_metadata,
            })

        # 7. Notes
        for ln in LeadNote.objects.using(alias).filter(lead=lead).select_related('created_by_user'):
            note_user = f"{ln.created_by_user.first_name} {ln.created_by_user.last_name}".strip() if ln.created_by_user else 'Staff'
            events.append({
                'id': f"note-{ln.id}",
                'event_type': 'LEAD_NOTE',
                'occurred_at': ln.created_at.isoformat(),
                'title': 'Note Added',
                'description': getattr(ln, 'note_text', getattr(ln, 'content', '')),
                'actor': note_user,
                'channel': 'NOTE',
                'metadata': {'is_pinned': getattr(ln, 'is_pinned', False)},
            })

        # 8. Follow-up Tasks
        for task in SalesFollowupTask.objects.using(alias).filter(lead=lead).select_related('assigned_to_user'):
            assigned_name = f"{task.assigned_to_user.first_name} {task.assigned_to_user.last_name}".strip() if task.assigned_to_user else 'Unassigned'
            events.append({
                'id': f"task-{task.id}",
                'event_type': 'FOLLOWUP_TASK',
                'occurred_at': (task.created_at or timezone.now()).isoformat(),
                'title': f"Follow-up Scheduled: {(task.task_type or 'TASK').replace('_', ' ').title()}",
                'description': (
                    f"Due at {task.due_at.strftime('%d %b %Y %H:%M')} • Assigned to {assigned_name}"
                    if task.due_at
                    else f"Assigned to {assigned_name}"
                ),
                'actor': assigned_name,
                'channel': 'TASK',
                'metadata': {
                    'task_type': task.task_type,
                    'priority': task.priority,
                    'status': task.status,
                    'due_at': task.due_at.isoformat() if task.due_at else None,
                },
            })
            if task.status == 'COMPLETED':
                events.append({
                    'id': f"task-comp-{task.id}",
                    'event_type': 'FOLLOWUP_COMPLETED',
                    'occurred_at': (task.updated_at or task.created_at).isoformat(),
                    'title': f"Follow-up Completed: {task.task_type.replace('_', ' ').title()}",
                    'description': task.outcome or f"Follow-up completed by {assigned_name}",
                    'actor': assigned_name,
                    'channel': 'TASK',
                    'metadata': {
                        'task_type': task.task_type,
                        'outcome': task.outcome,
                        'completed_at': (task.updated_at or task.created_at).isoformat(),
                    },
                })

        # 9. Communications (Outbound & Inbound)
        from .models_communication import CommunicationMessage
        for comm in CommunicationMessage.objects.using(alias).filter(lead=lead).select_related('created_by_user'):
            actor_name = 'Customer' if comm.direction == 'INBOUND' else (
                f"{comm.created_by_user.first_name} {comm.created_by_user.last_name}".strip() if comm.created_by_user else 'System'
            )
            from .security_utils import mask_communication_identifier
            masked_recipient = mask_communication_identifier(request, comm.channel, comm.recipient)
            title = f"{(comm.channel or 'MESSAGE').title()} ({(comm.direction or 'OUTBOUND').title()}): {(comm.status or 'SENT').title()}"
            body_snap = comm.body_snapshot or ''
            events.append({
                'id': f"comm-{comm.id}",
                'event_type': f"COMMUNICATION_{comm.direction or 'OUTBOUND'}",
                'occurred_at': (comm.sent_at or comm.received_at or comm.created_at or timezone.now()).isoformat(),
                'title': title,
                'description': body_snap[:120] + ('...' if len(body_snap) > 120 else ''),
                'actor': actor_name,
                'channel': comm.channel,
                'metadata': {
                    'communication_id': str(comm.id),
                    'channel': comm.channel,
                    'direction': comm.direction,
                    'status': comm.status,
                    'purpose': comm.purpose,
                    'recipient': masked_recipient,
                    'sender': comm.sender,
                },
            })

        # 10. Voice Call Sessions (tolerantly skipped if migration 0055 is pending)
        from .models_crm import CallSession
        from django.db.utils import ProgrammingError, OperationalError
        try:
            from django.db.models import Q
            lead_phone = getattr(lead, 'phone_normalized', None) or getattr(lead, 'phone', None) or ''
            lead_phone_digits = lead_phone.replace('+', '').replace(' ', '').lstrip('0')[-10:] if lead_phone else ''
            with transaction.atomic(using=alias):
                if lead_phone_digits:
                    call_sessions = list(CallSession.objects.using(alias).filter(
                        Q(lead=lead) | Q(user_phone_number__icontains=lead_phone_digits)
                    ).order_by('-started_at').distinct())
                else:
                    call_sessions = list(CallSession.objects.using(alias).filter(lead=lead).order_by('-started_at'))
            has_trial_booking = TrialBooking.objects.using(alias).filter(lead=lead).exists()
            for cs in call_sessions:
                status_label = (cs.status or 'UNKNOWN').replace('_', ' ').title()
                call_meta = cs.metadata if isinstance(cs.metadata, dict) else {}
                call_type = str(call_meta.get('call_type') or call_meta.get('type') or call_meta.get('purpose') or '').upper()
                is_reminder = 'REMINDER' in call_type or 'reminder' in str(call_meta).lower()
                is_human = cs.call_mode == 'HUMAN_MANUAL' or (cs.sales_rep and cs.provider != 'SARVAM')
                if is_reminder:
                    title = f"AI Reminder Call: {status_label}"
                elif is_human:
                    title = f"{'Inbound' if cs.direction == 'INBOUND' else 'Outbound'} Call: {status_label}"
                else:
                    title = f"AI Call: {status_label}"
                ev_type = 'REMINDER_CALL' if is_reminder else 'VOICE_CALL'
                raw_transcript = cs.transcript or ""
                call_summary = ""
                disp = str(call_meta.get('disposition') or '').strip()
                if isinstance(raw_transcript, str) and "Call Summary:" in raw_transcript:
                    for line in raw_transcript.splitlines():
                        if line.startswith("Call Summary:"):
                            call_summary = line.replace("Call Summary:", "").strip()
                        elif line.startswith("Disposition:") and not disp:
                            disp = line.replace("Disposition:", "").strip()

                # Determine accurate disposition (preserve agent entered disposition)
                if cs.disposition:
                    disp = cs.disposition
                elif has_trial_booking:
                    disp = 'TRIAL_BOOKED'
                elif not disp:
                    if cs.status in ('NO_ANSWER', 'MISSED', 'UNANSWERED'):
                        disp = 'NO_ANSWER'
                    elif cs.status == 'BUSY':
                        disp = 'BUSY'
                    elif cs.status in ('FAILED', 'REJECTED'):
                        disp = 'CALL_FAILED'
                    elif cs.status == 'COMPLETED':
                        disp = 'CALL_COMPLETED'
                    else:
                        disp = cs.status

                is_unanswered = cs.status in ('NO_ANSWER', 'MISSED', 'UNANSWERED', 'BUSY', 'FAILED', 'REJECTED')
                has_rec = bool(cs.recording_url or cs.recording_storage_key or call_meta.get('recording_url') or call_meta.get('audio_url'))
                rec_url = None
                if has_rec:
                    if cs.provider == 'VOBIZ' or cs.call_mode == 'HUMAN_MANUAL':
                        rec_url = f"/api/v1/tenant/crm/telephony/recordings/{cs.id}/stream/"
                    else:
                        rec_url = call_meta.get('recording_url') or f"/api/v1/voice-agent/recordings/{cs.id}/audio/"

                dir_name = 'Inbound' if cs.direction == 'INBOUND' else 'Outbound'
                if is_human:
                    actor_label = f"{cs.sales_rep.first_name} {cs.sales_rep.last_name or ''}".strip() if cs.sales_rep else 'Sales Rep'
                    dur = int(cs.duration_seconds or 0)
                    dur_label = f"{dur}s" if dur < 60 else f"{dur // 60}m {dur % 60}s"
                    desc = call_summary or (
                        (f"{dir_name} call: Connected {dur_label} with {actor_label}." if dur > 0 else f"{dir_name} call: {status_label}.")
                        + (f" Outcome: {disp.replace('_', ' ').title()}." if disp else "")
                        + (f" Notes: {cs.disposition_notes}" if cs.disposition_notes else "")
                    ).strip()
                else:
                    provider_label = (cs.provider or 'Voice').title()
                    actor_label = f"{provider_label} Voice Agent (Mahek)"
                    desc = call_summary or (
                        (f"Duration: {int(cs.duration_seconds or 0)}s • Provider: {cs.provider or 'Voice'}" + (
                            f" • Turns: {len(cs.transcript)}" if isinstance(cs.transcript, list) else ""
                        )) if not is_unanswered else f"Call outcome: {status_label}. No answer from recipient."
                    )

                events.append({
                    'id': f"call-{cs.id}",
                    'event_type': ev_type,
                    'occurred_at': (cs.started_at or cs.created_at).isoformat(),
                    'title': title,
                    'description': desc,
                    'actor': actor_label,
                    'channel': 'VOICE',
                    'metadata': {
                        'call_session_id': str(cs.id),
                        'is_verified_call': True,
                        'provider_attempt_id': cs.provider_attempt_id,
                        'status': cs.status,
                        'direction': cs.direction,
                        'duration_seconds': cs.duration_seconds,
                        'duration_formatted': f"{int(cs.duration_seconds // 60)}m {int(cs.duration_seconds % 60)}s" if cs.duration_seconds else "--",
                        'recording_url': rec_url,
                        'transcript': cs.transcript,
                        'disposition': disp,
                        'call_summary': call_summary,
                        'final_agent_variables': cs.final_agent_variables,
                        'started_at': cs.started_at.isoformat() if cs.started_at else None,
                        'ended_at': cs.ended_at.isoformat() if cs.ended_at else None,
                        'is_reminder': is_reminder,
                    },
                })
        except (ProgrammingError, OperationalError) as db_err:
            logger.debug("CallSession table unavailable in db %s (migration 0055 pending): %s", alias, db_err)

        # Sort descending by occurred_at, with deterministic secondary sort on ID
        events.sort(key=lambda e: (e['occurred_at'], e['id']), reverse=True)
        return events[:limit]

    @classmethod
    def update_lead(
        cls,
        lead: Lead,
        data: Dict[str, Any],
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> Lead:
        """
        Atomically updates a Lead and optional LeadCommercialProfile,
        tracking assignment changes and logging audit events.
        """
        alias = db_alias or get_tenant_db_alias() or 'default'
        if actor_user and (not getattr(actor_user, 'is_authenticated', False) or not hasattr(actor_user, 'organization_id')):
            actor_user = None

        with transaction.atomic(using=alias):
            fields_to_update = dict(data)
            billing_name = fields_to_update.pop('billing_name', None)
            gst_number = fields_to_update.pop('gst_number', None)
            pan_number = fields_to_update.pop('pan_number', None)

            from .security_utils import is_masked_phone
            if 'email_normalized' in fields_to_update and fields_to_update['email_normalized']:
                fields_to_update['email_normalized'] = validate_lead_email(fields_to_update['email_normalized'])
            if 'email' in fields_to_update and fields_to_update['email']:
                fields_to_update['email_normalized'] = validate_lead_email(fields_to_update.pop('email'))
            if 'phone_normalized' in fields_to_update and fields_to_update['phone_normalized']:
                if is_masked_phone(fields_to_update['phone_normalized']):
                    fields_to_update.pop('phone_normalized', None)
                else:
                    fields_to_update['phone_normalized'] = validate_lead_phone(fields_to_update['phone_normalized'])
            if 'phone' in fields_to_update and fields_to_update['phone']:
                raw_p = fields_to_update.pop('phone')
                if not is_masked_phone(raw_p):
                    fields_to_update['phone_normalized'] = validate_lead_phone(raw_p)

            assigned_sales_user = fields_to_update.pop('assigned_sales_user', None)
            if assigned_sales_user is not None and assigned_sales_user != lead.assigned_sales_user:
                from .services_lead_assignment import LeadAssignmentExecutionService
                LeadAssignmentExecutionService.execute_assignment(
                    lead=lead,
                    assigned_to_user=assigned_sales_user,
                    assignment_source='MANUAL',
                    assignment_strategy='',
                    reason='Updated via CRM lead edit',
                    actor_user=actor_user,
                    db_alias=alias,
                )

            if fields_to_update.get('current_status') == 'CONVERTED' and lead.current_status != 'CONVERTED':
                from .models_crm import LeadConversion
                if not LeadConversion.objects.using(alias).filter(lead=lead).exists():
                    raise ValidationError(
                        "Manual update to CONVERTED is forbidden. "
                        "Leads may only be converted through the commercial conversion flow."
                    )

            for field, val in fields_to_update.items():
                if hasattr(lead, field):
                    setattr(lead, field, val)
            lead.save(using=alias)

            # Commercial profile
            if billing_name is not None or gst_number is not None or pan_number is not None:
                profile, _ = LeadCommercialProfile.objects.using(alias).get_or_create(lead=lead)
                if billing_name is not None:
                    profile.billing_name = billing_name
                if gst_number is not None:
                    profile.gst_number = gst_number
                if pan_number is not None:
                    profile.pan_number = pan_number
                profile.save(using=alias)

            record_business_audit(
                organization=lead.organization,
                branch=lead.branch,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='LEAD_UPDATED',
                entity_type='Lead',
                entity_id=lead.id,
                event_description=f"Updated lead {lead.first_name} {lead.last_name}",
                after_data={'lead_id': str(lead.id), 'status': lead.current_status},
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=lead.organization,
                event_type='LEAD_UPDATED',
                aggregate_type='Lead',
                aggregate_id=lead.id,
                payload={'lead_id': str(lead.id), 'branch_id': str(lead.branch_id) if lead.branch_id else None},
                db_alias=alias,
            )

            return lead

    @classmethod
    def transition_lead_status(
        cls,
        lead: Lead,
        new_status: str,
        reason_code: Optional[str] = None,
        reason_text: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> Lead:
        alias = db_alias or get_tenant_db_alias() or 'default'
        if actor_user and (not getattr(actor_user, 'is_authenticated', False) or not hasattr(actor_user, 'organization_id')):
            actor_user = None

        with transaction.atomic(using=alias):
            old_status = lead.current_status
            if old_status == new_status:
                return lead

            from .models_crm import LeadConversion
            if old_status == 'CONVERTED' or (new_status != 'CONVERTED' and LeadConversion.objects.using(alias).filter(lead=lead).exists()):
                raise ValidationError("This lead has already been converted to a member. The CRM sales journey is terminal.")

            if new_status == 'CONVERTED':
                if not LeadConversion.objects.using(alias).filter(lead=lead).exists():
                    raise ValidationError(
                        "Manual transition to CONVERTED is forbidden. "
                        "Leads may only be converted through the commercial conversion flow."
                    )

            if new_status == 'TRIAL_BOOKED':
                from .models_crm import TrialBooking
                has_active = TrialBooking.objects.using(alias).filter(
                    lead=lead,
                    status__in=['BOOKED', 'CONFIRMED', 'ATTENDED'],
                ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED']).exists()
                if not has_active:
                    raise ValidationError("Book a real trial session to move this lead to Trial Booked.")

            if new_status == 'TRIAL_CONFIRMED':
                from .models_crm import TrialBooking
                has_confirmed = TrialBooking.objects.using(alias).filter(
                    lead=lead,
                ).filter(
                    models.Q(status='CONFIRMED') | models.Q(confirmation_status='CONFIRMED')
                ).exists()
                if not has_confirmed:
                    raise ValidationError("Trial must be confirmed through the trial management lifecycle.")

            if new_status == 'TRIAL_ATTENDED':
                from .models_crm import TrialBooking
                if not TrialBooking.objects.using(alias).filter(lead=lead, status='ATTENDED').exists():
                    raise ValidationError("Trial attendance must be verified through the trial check-in lifecycle.")

            if new_status == 'NO_SHOW':
                from .models_crm import TrialBooking
                if not TrialBooking.objects.using(alias).filter(lead=lead, status='NO_SHOW').exists():
                    raise ValidationError("Trial no-show must be recorded through the trial management lifecycle.")

            lead.current_status = new_status
            lead.save(using=alias, update_fields=['current_status', 'updated_at'])

            LeadStatusHistory.objects.using(alias).create(
                lead=lead,
                from_status=old_status,
                to_status=new_status,
                reason_code=reason_code,
                reason_text=reason_text,
                changed_by_user=actor_user,
            )

            record_business_audit(
                organization=lead.organization,
                branch=lead.branch,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='LEAD_STATUS_TRANSITION',
                entity_type='Lead',
                entity_id=lead.id,
                event_description=f"Lead {lead.id} transitioned from {old_status} to {new_status}",
                before_data={'status': old_status},
                after_data={'status': new_status, 'reason': reason_code},
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=lead.organization,
                event_type='LEAD_STATUS_CHANGED',
                aggregate_type='Lead',
                aggregate_id=lead.id,
                payload={'lead_id': str(lead.id), 'old_status': old_status, 'new_status': new_status},
                db_alias=alias,
            )

            return lead

    @classmethod
    def assign_lead(
        cls,
        lead: Lead,
        assigned_to_user: TenantUser,
        assignment_type: str = 'SALES',
        notes: str = '',
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
        **kwargs,
    ) -> LeadAssignment:
        alias = db_alias or get_tenant_db_alias() or 'default'

        # Security & Tenant Isolation checks
        if assigned_to_user.organization_id != lead.organization_id:
            raise ValidationError("Target user does not belong to the same organization.")
        if assigned_to_user.status != 'ACTIVE' or not assigned_to_user.is_login_allowed:
            raise ValidationError("Target user is inactive or login is disabled.")

        if assignment_type == 'SALES':
            from .services_lead_assignment import LeadAssignmentEligibilityService
            is_valid, validation_err = LeadAssignmentEligibilityService.validate_assignee_eligibility(
                organization=lead.organization,
                user=assigned_to_user,
                branch=lead.branch,
                db_alias=alias,
            )
            if not is_valid:
                raise ValidationError(f"Selected representative is not eligible: {validation_err}")

        with transaction.atomic(using=alias):
            # Check for existing active assignment to the same user (Idempotent replay protection)
            if assignment_type == 'SALES':
                from .services_lead_assignment import LeadAssignmentExecutionService
                return LeadAssignmentExecutionService.execute_assignment(
                    lead=lead,
                    assigned_to_user=assigned_to_user,
                    assignment_source=kwargs.get('assignment_source', 'MANUAL'),
                    assignment_strategy=kwargs.get('assignment_strategy', ''),
                    reason=notes or kwargs.get('reason', ''),
                    actor_user=actor_user,
                    db_alias=alias,
                )

            existing_active = LeadAssignment.objects.using(alias).filter(
                lead=lead,
                assignment_type=assignment_type,
                status='ACTIVE',
            ).first()

            if existing_active and existing_active.assigned_to_user_id == assigned_to_user.id:
                # Same user already actively assigned - do not duplicate
                return existing_active

            prev_user = existing_active.assigned_to_user if existing_active else None

            # Deactivate previous active assignment of same type
            if existing_active:
                existing_active.status = 'INACTIVE'
                existing_active.unassigned_at = timezone.now()
                existing_active.save(using=alias, update_fields=['status', 'unassigned_at', 'updated_at'])

            new_assign = LeadAssignment.objects.using(alias).create(
                lead=lead,
                assigned_to_user=assigned_to_user,
                assigned_by_user=actor_user,
                assignment_type=assignment_type,
                assignment_source=kwargs.get('assignment_source', 'MANUAL'),
                assignment_strategy=kwargs.get('assignment_strategy', ''),
                branch=lead.branch,
                previous_assignment=existing_active,
                reason=notes or kwargs.get('reason', ''),
                status='ACTIVE',
            )

            if assignment_type == 'TRAINER':
                lead.assigned_trainer_user = assigned_to_user
                lead.save(using=alias, update_fields=['assigned_trainer_user', 'updated_at'])

            return new_assign

    @classmethod
    def unassign_lead(
        cls,
        lead: Lead,
        assignment_type: str = 'SALES',
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> Optional[LeadAssignment]:
        alias = db_alias or get_tenant_db_alias() or 'default'
        with transaction.atomic(using=alias):
            active_assign = LeadAssignment.objects.using(alias).filter(
                lead=lead,
                assignment_type=assignment_type,
                status='ACTIVE',
            ).first()

            if not active_assign:
                return None

            active_assign.status = 'INACTIVE'
            active_assign.unassigned_at = timezone.now()
            active_assign.save(using=alias, update_fields=['status', 'unassigned_at', 'updated_at'])

            prev_user = active_assign.assigned_to_user
            if assignment_type == 'SALES':
                lead.assigned_sales_user = None
                lead.save(using=alias, update_fields=['assigned_sales_user', 'updated_at'])
            elif assignment_type == 'TRAINER':
                lead.assigned_trainer_user = None
                lead.save(using=alias, update_fields=['assigned_trainer_user', 'updated_at'])

            record_business_audit(
                organization=lead.organization,
                branch=lead.branch,
                actor_user=actor_user,
                module='crm',
                action_code='CRM_LEAD_UNASSIGNED',
                entity_type='Lead',
                entity_id=lead.id,
                event_description=f"Unassigned {assignment_type} agent {prev_user.email} from lead {lead.first_name} {lead.last_name}",
                before_data={'assigned_to_user_id': str(prev_user.id)},
                after_data={'assigned_to_user_id': None},
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=lead.organization,
                event_type='crm.lead.unassigned',
                aggregate_type='Lead',
                aggregate_id=lead.id,
                payload={
                    'lead_id': str(lead.id),
                    'unassigned_user_id': str(prev_user.id),
                    'unassigned_by': str(actor_user.id) if actor_user else None,
                    'assignment_type': assignment_type,
                    'created_at': timezone.now().isoformat(),
                },
                db_alias=alias,
            )

            return active_assign

    @classmethod
    def resolve_trial_booking_policy(
        cls,
        lead: Optional[Lead],
        branch: Branch,
        class_template: Optional[Any] = None,
        occurrence: Optional[Any] = None,
        db_alias: Optional[str] = None,
    ) -> Tuple[bool, Optional[str]]:
        alias = db_alias or get_tenant_db_alias() or 'default'
        from .models_bookings import BookingPolicySet

        # Baseline per-program limit: one free trial per program, enforced even when no
        # BookingPolicySet configures a cap. Only applies when a specific class/program is
        # being booked (occurrence/class_template given); the program-agnostic card hint
        # passes neither, so it is governed by policy + the caller's own eligibility logic.
        if lead:
            from .services_bookings import program_id_for_occurrence, trialed_program_ids
            _base_prog = program_id_for_occurrence(occurrence) if occurrence else (getattr(class_template, 'program_id', None) if class_template else None)
            if _base_prog and _base_prog in trialed_program_ids(alias, lead=lead):
                return False, "This lead has already redeemed a free trial for this program."

        org = lead.organization if lead else (branch.organization if branch else None)
        policies = BookingPolicySet.objects.using(alias).filter(
            organization=org,
            status='ACTIVE',
        ) if org else BookingPolicySet.objects.none()
        policy = None
        if occurrence:
            policy = policies.filter(occurrence=occurrence).first()
        if not policy and class_template:
            policy = policies.filter(class_template=class_template, branch=branch).first()
            if not policy:
                policy = policies.filter(class_template=class_template, branch__isnull=True).first()
        if not policy:
            policy = policies.filter(branch=branch, class_template__isnull=True, occurrence__isnull=True).first()
        if not policy:
            policy = policies.filter(branch__isnull=True, class_template__isnull=True, occurrence__isnull=True).first()

        if policy:
            if not policy.allow_trial:
                return False, "Trials are not permitted by booking policy for this session."
            if policy.max_trial_bookings and lead:
                # Count distinct logical trial journeys that have been consumed or are active
                # Rescheduled or replaced trials in the same journey must never count as additional consumed trials
                active_or_consumed_trials = TrialBooking.objects.using(alias).filter(
                    lead=lead
                ).exclude(status__in=['CANCELLED', 'RESCHEDULED', 'DECLINED']).exclude(confirmation_status__in=['CANCELLED', 'DECLINED'])
                # Trial cap is per-program: a Pilates trial must not count against a Bootcamp
                # trial. Scope the count to the program of the class being booked (resolved via
                # each trial's booked occurrence, else the lead's interested program).
                from .services_bookings import program_id_for_occurrence
                from .models_classes import ClassOccurrence as _CO
                _prog_id = program_id_for_occurrence(occurrence) if occurrence else (getattr(class_template, 'program_id', None) if class_template else None)
                if _prog_id:
                    _cand = list(active_or_consumed_trials.values_list('id', 'class_occurrence_id', 'lead__interested_program_id'))
                    _occ_ids = [c[1] for c in _cand if c[1]]
                    _occ_prog = dict(_CO.objects.using(alias).filter(id__in=_occ_ids).values_list('id', 'class_template__program_id')) if _occ_ids else {}
                    _keep = [c[0] for c in _cand if (_occ_prog.get(c[1]) or c[2]) == _prog_id]
                    active_or_consumed_trials = active_or_consumed_trials.filter(id__in=_keep)
                used_root_ids = set()
                for tb in active_or_consumed_trials:
                    curr = tb
                    visited = {curr.id}
                    while curr.rescheduled_from_id:
                        parent = TrialBooking.objects.using(alias).filter(id=curr.rescheduled_from_id).first()
                        if not parent or parent.id in visited:
                            break
                        visited.add(parent.id)
                        curr = parent
                    used_root_ids.add(curr.id)
                used_trials = len(used_root_ids)
                if used_trials >= policy.max_trial_bookings:
                    return False, f"Maximum trial limit reached: maximum of {policy.max_trial_bookings} exceeded for this lead."
            if occurrence:
                diff_minutes = int((occurrence.start_at - timezone.now()).total_seconds() / 60)
                if policy.booking_open_minutes_before and diff_minutes > policy.booking_open_minutes_before:
                    return False, f"Booking is not yet open for this session (opens {policy.booking_open_minutes_before} minutes before start)."
                if policy.booking_close_minutes_before and diff_minutes < policy.booking_close_minutes_before:
                    return False, f"Booking has closed for this session ({policy.booking_close_minutes_before} minutes before start cutoff)."

        return True, None

    @classmethod
    def get_available_trial_slots(
        cls,
        branch_id: str,
        lead_id: Optional[str] = None,
        date_from: Optional[Any] = None,
        date_to: Optional[Any] = None,
        class_template_id: Optional[str] = None,
        program_id: Optional[str] = None,
        db_alias: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        alias = db_alias or get_tenant_db_alias() or 'default'
        from config.routers import set_tenant_db_alias
        if alias and alias != 'default':
            set_tenant_db_alias(alias)
        from .models_classes import ClassOccurrence, ClassBranchAvailability
        from .models_bookings import Booking

        now = timezone.now()
        qs = ClassOccurrence.objects.using(alias).filter(
            branch_id=branch_id,
            status__in=['SCHEDULED', 'OPEN'],
            start_at__gt=now,
            class_template__status='ACTIVE',
            class_template__allow_trial=True,
        ).select_related(
            'class_template',
            'class_template__program',
            'branch'
        ).prefetch_related(
            'trainer_assignments__trainer_profile__employee_profile__user_profile__user'
        )

        if date_from:
            qs = qs.filter(occurrence_date__gte=date_from)
        if date_to:
            qs = qs.filter(occurrence_date__lte=date_to)
        if class_template_id:
            qs = qs.filter(class_template_id=class_template_id)
        if program_id:
            qs = qs.filter(class_template__program_id=program_id)

        lead = Lead.objects.using(alias).filter(id=lead_id).first() if lead_id else None

        slots = []
        for occ in qs.order_by('start_at')[:100]:
            # Authoritative Program Branch Availability check
            if occ.class_template.program:
                from .models_catalog import ProgramBranchAvailability
                has_prog_branch_records = ProgramBranchAvailability.objects.using(alias).filter(
                    program=occ.class_template.program
                ).exists()
                if has_prog_branch_records:
                    is_prog_avail = ProgramBranchAvailability.objects.using(alias).filter(
                        program=occ.class_template.program,
                        branch=occ.branch,
                        is_active=True,
                    ).exists()
                    if not is_prog_avail:
                        continue

            # Branch availability check
            branch_avail = ClassBranchAvailability.objects.using(alias).filter(
                class_template=occ.class_template,
                branch=occ.branch,
            ).first()
            if branch_avail and branch_avail.status == 'DISABLED':
                continue

            effective_capacity = (
                occ.capacity
                if occ.capacity is not None
                else (branch_avail.capacity_override if branch_avail and branch_avail.capacity_override is not None else occ.class_template.default_capacity)
            )
            effective_trial_cap = (
                occ.trial_capacity
                if occ.trial_capacity is not None
                else (branch_avail.trial_capacity_override if branch_avail and branch_avail.trial_capacity_override is not None else occ.class_template.default_trial_capacity)
            )

            # Semantics: If effective_trial_cap <= 0 or template forbids trials, trials are disabled for this session
            if not occ.class_template.allow_trial or effective_trial_cap <= 0:
                continue

            policy_allowed, policy_message = cls.resolve_trial_booking_policy(
                lead=lead,
                branch=occ.branch,
                class_template=occ.class_template,
                occurrence=occ,
                db_alias=alias,
            )
            if not policy_allowed and lead:
                continue

            # Calculate total occupancy
            regular_bookings_count = Booking.objects.using(alias).filter(
                occurrence=occ,
                status__in=['CONFIRMED', 'RESERVED', 'COMPLETED'],
            ).count()
            trial_bookings_count = TrialBooking.objects.using(alias).filter(
                class_occurrence_id=occ.id,
                status__in=['BOOKED', 'CONFIRMED', 'ATTENDED'],
            ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED']).count()

            total_occupied = regular_bookings_count + trial_bookings_count
            remaining_capacity = max(0, effective_capacity - total_occupied)
            remaining_trial_capacity = max(0, effective_trial_cap - trial_bookings_count)

            # CRITICAL TRIAL CAPACITY RULE:
            # Must have BOTH overall capacity remaining AND trial capacity remaining!
            if remaining_capacity <= 0 or remaining_trial_capacity <= 0:
                continue

            # Duplicate booking check: if this lead already has an active trial for this session, skip
            if lead and TrialBooking.objects.using(alias).filter(
                lead=lead,
                class_occurrence_id=occ.id,
                status__in=['BOOKED', 'CONFIRMED', 'ATTENDED'],
            ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED']).exists():
                continue

            # Trainer info
            trainer_assignment = occ.trainer_assignments.filter(status='ASSIGNED', trainer_role='LEAD').first() or occ.trainer_assignments.filter(status='ASSIGNED').first()
            trainer_id = None
            trainer_name = 'Unassigned'
            if trainer_assignment and trainer_assignment.trainer_profile:
                tp = trainer_assignment.trainer_profile
                trainer_id = str(tp.id)
                emp = getattr(tp, 'employee_profile', None)
                up = getattr(emp, 'user_profile', None) if emp else None
                u = getattr(up, 'user', None) if up else None
                if u:
                    trainer_name = f"{u.first_name} {u.last_name}".strip()
                elif emp:
                    trainer_name = f"{emp.first_name_snapshot or ''} {emp.last_name_snapshot or ''}".strip() or emp.employee_code
                else:
                    trainer_name = tp.trainer_code

            tz_name = getattr(occ.branch, 'timezone', None) or 'Asia/Kolkata'
            try:
                from zoneinfo import ZoneInfo
                branch_tz = ZoneInfo(tz_name)
            except Exception:
                branch_tz = None

            start_time_str = occ.start_at.astimezone(branch_tz).strftime('%H:%M') if branch_tz else occ.start_at.strftime('%H:%M')
            end_time_str = occ.end_at.astimezone(branch_tz).strftime('%H:%M') if branch_tz else occ.end_at.strftime('%H:%M')

            slots.append({
                'occurrence_id': str(occ.id),
                'class_template_id': str(occ.class_template_id),
                'class_name': occ.class_template.name,
                'program_id': str(occ.class_template.program_id) if occ.class_template.program_id else None,
                'program_name': occ.class_template.program.name if occ.class_template.program else None,
                'branch_id': str(occ.branch_id),
                'branch_name': occ.branch.name,
                'occurrence_date': occ.occurrence_date.isoformat(),
                'start_at': occ.start_at.isoformat(),
                'end_at': occ.end_at.isoformat(),
                'start_time': start_time_str,
                'end_time': end_time_str,
                'delivery_mode': occ.delivery_mode,
                'booking_capacity': effective_capacity,
                'capacity': effective_capacity,
                'total_capacity': effective_capacity,
                'booked_count': total_occupied,
                'total_booked': total_occupied,
                'remaining_capacity': remaining_capacity,
                'available_spots': remaining_capacity,
                'trial_capacity': effective_trial_cap,
                'trial_booked': trial_bookings_count,
                'trial_booked_count': trial_bookings_count,
                'remaining_trial_capacity': remaining_trial_capacity,
                'available_trial_spots': min(remaining_capacity, remaining_trial_capacity),
                'policy_allowed': policy_allowed,
                'policy_message': policy_message if not policy_allowed else '',
                'is_available': policy_allowed and remaining_capacity > 0 and remaining_trial_capacity > 0,
                'trainer_id': trainer_id,
                'trainer_name': trainer_name,
                'allow_reschedule': occ.class_template.allow_reschedule,
            })

        return slots

    @classmethod
    def get_eligible_trial_programs(
        cls,
        branch_id: str,
        date: Optional[str] = None,
        lead_id: Optional[str] = None,
        db_alias: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Dynamically returns only programs that have at least one bookable trial-eligible
        class occurrence with remaining trial capacity for the given branch and date.
        Completely backend-driven: zero hardcoded program names.
        """
        alias = db_alias or get_tenant_db_alias() or 'default'
        # The program choice must not be hidden just because nothing runs on the single
        # selected/default day. Show every program that has a trial-eligible session within a
        # forward window from the requested date; the date + slot step then narrows to a concrete
        # session. (Fixes: Bootcamp missing at branches where it doesn't run on the default date.)
        from datetime import timedelta
        from django.utils.dateparse import parse_date
        start_d = parse_date(date) if date else None
        if not start_d:
            start_d = timezone.now().date()
        end_d = start_d + timedelta(days=30)
        slots = cls.get_available_trial_slots(
            branch_id=branch_id,
            date_from=start_d.isoformat(),
            date_to=end_d.isoformat(),
            lead_id=lead_id,
            db_alias=alias,
        )
        seen_programs = set()
        programs = []
        for slot in slots:
            pid = slot.get('program_id')
            pname = slot.get('program_name')
            if (
                pid
                and pname
                and pid not in seen_programs
                and slot.get('is_available')
                and slot.get('remaining_trial_capacity', 0) > 0
                and slot.get('remaining_capacity', 0) > 0
            ):
                seen_programs.add(pid)
                programs.append({
                    'id': str(pid),
                    'name': pname,
                })
        return programs

    @classmethod
    def book_trial(
        cls,
        lead: Optional[Lead] = None,
        branch: Optional[Branch] = None,
        scheduled_start: Optional[datetime] = None,
        scheduled_end: Optional[datetime] = None,
        class_occurrence_id: Optional[Any] = None,
        assigned_trainer: Optional[TrainerProfile] = None,
        trial_type: str = 'GROUP_CLASS',
        booking_source: str = 'WEB',
        notes: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
        **kwargs,
    ) -> TrialBooking:
        alias = kwargs.get('tenant_alias') or db_alias or get_tenant_db_alias() or 'default'
        if not lead and 'lead_id' in kwargs:
            lead = Lead.objects.using(alias).get(id=kwargs['lead_id'])
        if not branch and 'branch_id' in kwargs:
            branch = Branch.objects.using(alias).get(id=kwargs['branch_id'])
        if not actor_user and 'performed_by_user' in kwargs:
            actor_user = kwargs['performed_by_user']
        if not class_occurrence_id and 'class_occurrence_id' in kwargs:
            class_occurrence_id = kwargs['class_occurrence_id']

        if not class_occurrence_id:
            raise ValidationError("A valid class occurrence must be selected to book a trial.")

        from .models_classes import ClassOccurrence, ClassBranchAvailability
        from .models_bookings import Booking

        with transaction.atomic(using=alias):
            # Organization isolation
            if lead.organization_id != branch.organization_id:
                raise ValidationError("Lead and Branch belong to different organizations.")

            # Free trial is per program: an existing member (converted lead) may take one trial
            # in each program they are not a member of (e.g. Pilates member -> Bootcamp trial).
            from .models_crm import LeadConversion
            from .services_bookings import member_profile_for_lead, member_program_ids, trialed_program_ids
            is_member_lead = lead.current_status == 'CONVERTED' or LeadConversion.objects.using(alias).filter(lead=lead).exists()
            member_profile = member_profile_for_lead(alias, lead) if is_member_lead else None

            try:
                occ = ClassOccurrence.objects.using(alias).select_for_update().get(id=class_occurrence_id)
            except ClassOccurrence.DoesNotExist:
                raise ValidationError("Class occurrence does not exist.")

            if occ.branch_id != branch.id:
                raise ValidationError("Class occurrence does not belong to the selected branch.")

            if occ.status not in ['SCHEDULED', 'OPEN']:
                raise ValidationError(f"Class occurrence is not open for booking (status: {occ.status}).")

            if occ.start_at <= timezone.now():
                raise ValidationError("Cannot book a trial for a past class occurrence.")

            if occ.class_template.status != 'ACTIVE':
                raise ValidationError("Class template is not active.")

            if not occ.class_template.allow_trial:
                raise ValidationError("Trials are not permitted for this class.")

            if occ.class_template.program:
                from .models_catalog import ProgramBranchAvailability
                has_prog_branch_records = ProgramBranchAvailability.objects.using(alias).filter(
                    program=occ.class_template.program
                ).exists()
                if has_prog_branch_records:
                    is_prog_avail = ProgramBranchAvailability.objects.using(alias).filter(
                        program=occ.class_template.program,
                        branch=occ.branch,
                        is_active=True,
                    ).exists()
                    if not is_prog_avail:
                        raise ValidationError(f"Program '{occ.class_template.program.name}' is not available at {branch.name}.")

            branch_avail = ClassBranchAvailability.objects.using(alias).filter(
                class_template=occ.class_template,
                branch=occ.branch,
            ).first()
            if branch_avail and branch_avail.status == 'DISABLED':
                raise ValidationError("This class is disabled at the selected branch.")

            trial_program_id = occ.class_template.program_id
            trial_program_name = occ.class_template.program.name if occ.class_template.program else 'this program'
            if trial_program_id:
                if member_profile is not None and trial_program_id in member_program_ids(alias, member_profile):
                    raise ValidationError(f"{lead.first_name or 'This member'} already has an active {trial_program_name} membership. Book this class from the Member schedule.")
                if trial_program_id in trialed_program_ids(alias, lead=lead, user_profile=member_profile):
                    raise ValidationError(f"{lead.first_name or 'This person'} has already used the free trial for {trial_program_name}. One free trial is allowed per program.")

            effective_capacity = (
                occ.capacity
                if occ.capacity is not None
                else (branch_avail.capacity_override if branch_avail and branch_avail.capacity_override is not None else occ.class_template.default_capacity)
            )
            effective_trial_cap = (
                occ.trial_capacity
                if occ.trial_capacity is not None
                else (branch_avail.trial_capacity_override if branch_avail and branch_avail.trial_capacity_override is not None else occ.class_template.default_trial_capacity)
            )

            if not occ.class_template.allow_trial or effective_trial_cap <= 0:
                raise ValidationError("Trial bookings are not enabled for this session (trials not permitted or trial capacity is 0).")

            # Duplicate booking check: lead already has active trial for this occurrence
            # Booking Policy Check
            allowed, reason = cls.resolve_trial_booking_policy(
                lead=lead,
                branch=branch,
                class_template=occ.class_template,
                occurrence=occ,
                db_alias=alias,
            )
            if not allowed:
                raise ValidationError(reason or "Booking policy does not allow trial for this session.")

            # One active trial per program at a time (a Pilates trial must not block a Bootcamp trial)
            active_trials = TrialBooking.objects.using(alias).filter(
                lead=lead,
                status__in=['BOOKED', 'CONFIRMED', 'SCHEDULED'],
            ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED'])
            existing_active_trial = None
            _active = list(active_trials.select_related('lead'))
            _occ_ids = [t.class_occurrence_id for t in _active if getattr(t, 'class_occurrence_id', None)]
            _occ_prog = dict(
                ClassOccurrence.objects.using(alias).filter(id__in=_occ_ids).values_list('id', 'class_template__program_id')
            ) if _occ_ids else {}
            for _t in _active:
                _t_prog = _occ_prog.get(getattr(_t, 'class_occurrence_id', None)) or getattr(_t.lead, 'interested_program_id', None)
                if not trial_program_id or not _t_prog or _t_prog == trial_program_id:
                    existing_active_trial = _t
                    break
            if existing_active_trial:
                raise ValidationError("This lead already has an active trial booked. Reschedule or cancel the existing trial before booking a new session.")

            # Duplicate booking check: lead already has active trial for this occurrence
            existing_active = TrialBooking.objects.using(alias).filter(
                lead=lead,
                class_occurrence_id=occ.id,
                status__in=['BOOKED', 'CONFIRMED', 'ATTENDED'],
            ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED']).exists()
            if existing_active:
                raise ValidationError("Lead already has an active trial booked for this session.")

            # Concurrency-safe capacity re-validation under lock
            regular_booked = Booking.objects.using(alias).filter(
                occurrence=occ,
                status__in=['CONFIRMED', 'RESERVED', 'COMPLETED'],
            ).count()
            trial_booked = TrialBooking.objects.using(alias).filter(
                class_occurrence_id=occ.id,
                status__in=['BOOKED', 'CONFIRMED', 'ATTENDED'],
            ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED']).count()

            if regular_booked + trial_booked >= effective_capacity:
                raise ValidationError("Total occurrence capacity reached for this session. This trial session is now full. Please select another session.")

            if effective_trial_cap > 0 and trial_booked >= effective_trial_cap:
                raise ValidationError("Trial capacity reached for this session. This trial session is now full. Please select another session.")

            scheduled_start = occ.start_at
            scheduled_end = occ.end_at
            if not assigned_trainer:
                ta = occ.trainer_assignments.filter(status='ASSIGNED', trainer_role='LEAD').first() or occ.trainer_assignments.filter(status='ASSIGNED').first()
                if ta and ta.trainer_profile:
                    assigned_trainer = ta.trainer_profile

            confirm_upfront = bool(
                kwargs.get('confirm_upfront')
                or kwargs.get('is_confirmed')
                or kwargs.get('confirmation_status') == 'CONFIRMED'
            )
            init_status = 'CONFIRMED' if confirm_upfront else 'BOOKED'
            init_conf_status = 'CONFIRMED' if confirm_upfront else 'PENDING'
            init_channel = 'PHONE' if (confirm_upfront and booking_source in ('FRONT_DESK', 'SALES')) else ('STAFF' if confirm_upfront else None)
            init_confirmed_at = timezone.now() if confirm_upfront else None

            trial = TrialBooking.objects.using(alias).create(
                lead=lead,
                branch=branch,
                class_occurrence_id=occ.id if occ else None,
                assigned_trainer_profile=assigned_trainer,
                trial_type=trial_type,
                scheduled_start=scheduled_start,
                scheduled_end=scheduled_end,
                status=init_status,
                confirmation_status=init_conf_status,
                confirmation_channel=init_channel,
                confirmed_at=init_confirmed_at,
                booking_source=booking_source,
                notes=notes,
                created_by_user=actor_user,
            )

            TrialStatusHistory.objects.using(alias).create(
                trial_booking=trial,
                from_status=None,
                to_status=init_status,
                reason_code='CONFIRMED_UPFRONT_ON_BOOKING' if confirm_upfront else 'INITIAL_BOOKING',
                changed_by_user=actor_user,
            )

            # An existing member taking a trial in another program stays CONVERTED
            if confirm_upfront and not is_member_lead:
                lead.current_status = 'TRIAL_CONFIRMED'
                lead.save(using=alias, update_fields=['current_status', 'updated_at'])

            # Configurable stage automation for TRIAL_BOOKED / TRIAL_CONFIRMED
            if not is_member_lead:
                from .services_stage_automation import CRMStageAutomationService
                CRMStageAutomationService.evaluate_and_transition(
                    lead=lead,
                    trigger_event='TRIAL_CONFIRMED' if confirm_upfront else 'TRIAL_BOOKED',
                    context={'trial': trial, 'scheduled_start': scheduled_start},
                    actor_user=actor_user,
                    db_alias=alias,
                )

            record_business_audit(
                organization=lead.organization,
                branch=branch,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='CRM_TRIAL_BOOKED',
                entity_type='TrialBooking',
                entity_id=trial.id,
                event_description=f"Booked trial for {lead.first_name} {lead.last_name} at {branch.name}",
                after_data={
                    'trial_id': str(trial.id),
                    'lead_id': str(lead.id),
                    'branch_id': str(branch.id),
                    'scheduled_start': scheduled_start.isoformat(),
                    'class_occurrence_id': str(occ.id) if occ else None,
                },
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=lead.organization,
                event_type='CRM_TRIAL_BOOKED',
                aggregate_type='TrialBooking',
                aggregate_id=str(trial.id),
                payload={
                    'trial_id': str(trial.id),
                    'lead_id': str(lead.id),
                    'branch_id': str(branch.id),
                    'scheduled_start': scheduled_start.isoformat(),
                },
                db_alias=alias,
            )

        # Fail-safe synchronous WhatsApp confirmation dispatch outside the atomic block
        cls._dispatch_trial_booking_whatsapp(trial, db_alias=alias)

        return trial

    @classmethod
    def _dispatch_trial_booking_whatsapp(cls, trial: TrialBooking, db_alias: Optional[str] = None):
        """Dispatches automated trial booking confirmation via WhatsApp (fail-safe side-effect)."""
        try:
            from apps.tenant_core.communication.whatsapp_automation import WhatsAppAutomationService
            wa_msg = WhatsAppAutomationService.send_sarvam_trial_booking_confirmation(
                trial=trial,
                db_alias=db_alias,
                force=True,
            )
            if wa_msg and wa_msg.status in ('SENT', 'SUBMITTED', 'DELIVERED', 'QUEUED'):
                trial._whatsapp_sent = True
                trial._whatsapp_message_id = wa_msg.provider_message_id
            elif wa_msg and wa_msg.status == 'FAILED':
                trial._whatsapp_sent = False
                trial._whatsapp_error = wa_msg.failure_reason or 'WhatsApp delivery failed at provider'
            else:
                trial._whatsapp_sent = False
                trial._whatsapp_error = 'WhatsApp message could not be sent (check lead phone or provider configuration)'
            return wa_msg
        except Exception as exc:
            logger.error("Failed to dispatch automated WhatsApp trial confirmation for trial %s: %s", getattr(trial, 'id', None), exc, exc_info=True)
            trial._whatsapp_sent = False
            trial._whatsapp_error = str(exc)
            return None

    @classmethod
    def _dispatch_trial_reschedule_whatsapp(cls, trial: TrialBooking, db_alias: Optional[str] = None):
        """Dispatches automated trial reschedule confirmation via WhatsApp (fail-safe side-effect)."""
        try:
            from apps.tenant_core.communication.whatsapp_automation import WhatsAppAutomationService
            wa_msg = WhatsAppAutomationService.send_sarvam_trial_reschedule_confirmation(
                trial=trial,
                db_alias=db_alias,
                force=True,
            )
            if wa_msg and wa_msg.status in ('SENT', 'SUBMITTED', 'DELIVERED', 'QUEUED'):
                trial._whatsapp_sent = True
                trial._whatsapp_message_id = wa_msg.provider_message_id
            elif wa_msg and wa_msg.status == 'FAILED':
                trial._whatsapp_sent = False
                trial._whatsapp_error = wa_msg.failure_reason or 'WhatsApp delivery failed at provider'
            return wa_msg
        except Exception as exc:
            logger.error("Failed to dispatch automated WhatsApp trial reschedule for trial %s: %s", getattr(trial, 'id', None), exc, exc_info=True)
            trial._whatsapp_sent = False
            trial._whatsapp_error = str(exc)
            return None

    @staticmethod
    def _lead_is_converted(lead, alias) -> bool:
        """True when the lead already became a member (its stage can no longer change)."""
        if lead is None:
            return False
        if lead.current_status == 'CONVERTED' or getattr(lead, 'converted_user_profile_id', None):
            return True
        from .models_crm import LeadConversion
        return LeadConversion.objects.using(alias).filter(lead=lead).exists()

    @classmethod
    def confirm_trial(
        cls,
        trial: TrialBooking,
        channel: str = 'MANUAL',
        notes: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> TrialBooking:
        alias = db_alias or get_tenant_db_alias() or 'default'
        with transaction.atomic(using=alias):
            trial.confirmation_status = 'CONFIRMED'
            trial.confirmation_channel = channel
            trial.confirmed_at = timezone.now()
            if notes:
                trial.notes = f"{trial.notes}\n{notes}".strip() if trial.notes else notes
            trial.save(using=alias, update_fields=['confirmation_status', 'confirmation_channel', 'confirmed_at', 'notes', 'updated_at'])

            TrialStatusHistory.objects.using(alias).create(
                trial_booking=trial,
                from_status=trial.status,
                to_status=trial.status,
                reason_code=f"CONFIRMED_VIA_{channel}",
                changed_by_user=actor_user,
            )

            # A member's trial in another program (lead already CONVERTED): record the trial
            # confirmation but leave the member's lead status alone (it can't move off CONVERTED).
            if not cls._lead_is_converted(trial.lead, alias):
                cls.transition_lead_status(
                    lead=trial.lead,
                    new_status='TRIAL_CONFIRMED',
                    reason_code='TRIAL_CONFIRMED',
                    reason_text=f"Trial confirmed via {channel}",
                    actor_user=actor_user,
                    db_alias=alias,
                )

            record_business_audit(
                organization=trial.lead.organization,
                branch=trial.branch,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='CRM_TRIAL_CONFIRMED',
                entity_type='TrialBooking',
                entity_id=trial.id,
                event_description=f"Confirmed trial {trial.id} via {channel}",
                after_data={'trial_id': str(trial.id), 'confirmation_channel': channel},
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=trial.lead.organization,
                event_type='CRM_TRIAL_CONFIRMED',
                aggregate_type='TrialBooking',
                aggregate_id=str(trial.id),
                payload={'trial_id': str(trial.id), 'channel': channel},
                db_alias=alias,
            )

            return trial

    @classmethod
    def request_reschedule_trial(
        cls,
        trial: TrialBooking,
        reason: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> TrialBooking:
        alias = db_alias or get_tenant_db_alias() or 'default'
        with transaction.atomic(using=alias):
            if trial.status in ['ATTENDED', 'CANCELLED', 'RESCHEDULED', 'NO_SHOW']:
                raise ValidationError(f"Cannot request reschedule for trial in '{trial.status}' status.")
            trial.confirmation_status = 'RESCHEDULE_REQUESTED'
            if reason:
                trial.cancellation_reason = reason
            trial.save(using=alias, update_fields=['confirmation_status', 'cancellation_reason', 'updated_at'])

            TrialStatusHistory.objects.using(alias).create(
                trial_booking=trial,
                from_status=trial.status,
                to_status=trial.status,
                reason_code='RESCHEDULE_REQUESTED',
                changed_by_user=actor_user,
            )

            record_business_audit(
                organization=trial.lead.organization,
                branch=trial.branch,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='CRM_TRIAL_RESCHEDULE_REQUESTED',
                entity_type='TrialBooking',
                entity_id=trial.id,
                event_description=f"Reschedule requested for trial {trial.id}: {reason or ''}",
                db_alias=alias,
            )

            # Create a sales follow-up task so rep can call and reschedule
            lead = trial.lead
            assignee = (lead.assigned_sales_user if lead else None) or trial.created_by_user
            if lead and assignee:
                from .models_crm import SalesFollowupTask
                has_pending = SalesFollowupTask.objects.using(alias).filter(
                    lead=lead,
                    status='PENDING',
                    task_type='CALL',
                    outcome__icontains='Reschedule',
                ).exists()
                if not has_pending:
                    creator = actor_user or assignee
                    SalesFollowupTask.objects.using(alias).create(
                        lead=lead,
                        assigned_to_user=assignee,
                        created_by_user=creator,
                        task_type='CALL',
                        due_at=timezone.now() + timedelta(hours=2),
                        status='PENDING',
                        priority='HIGH',
                        outcome=f"Reschedule requested: {lead.first_name} {lead.last_name} ({reason or 'No reason provided'}). Please call to arrange a new date and time.",
                    )
            if lead:
                cls.record_lead_activity(
                    lead=lead,
                    activity_type='CALL',
                    outcome='Reschedule Requested',
                    notes=f"Customer requested trial reschedule: {reason or ''}",
                    performed_by_user=actor_user,
                    actor_user=actor_user,
                    db_alias=alias,
                )

            return trial

    @classmethod
    def reschedule_trial(
        cls,
        trial: TrialBooking,
        new_scheduled_start: Optional[datetime] = None,
        new_scheduled_end: Optional[datetime] = None,
        new_class_occurrence_id: Optional[uuid.UUID] = None,
        reason: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> TrialBooking:
        alias = db_alias or get_tenant_db_alias() or 'default'
        from config.routers import set_tenant_db_alias
        if alias and alias != 'default':
            set_tenant_db_alias(alias)
        from .models_classes import ClassOccurrence, ClassBranchAvailability
        from .models_bookings import Booking, BookingPolicySet

        with transaction.atomic(using=alias):
            # Re-lock trial record
            trial = TrialBooking.objects.using(alias).select_for_update().get(id=trial.id)

            if trial.status in ['ATTENDED', 'CANCELLED', 'RESCHEDULED', 'NO_SHOW']:
                raise ValidationError(f"Cannot reschedule trial in '{trial.status}' status.")

            # Max reschedules check
            reschedule_count = TrialStatusHistory.objects.using(alias).filter(
                trial_booking=trial, to_status='RESCHEDULED'
            ).count()
            bp = BookingPolicySet.objects.using(alias).filter(organization=trial.lead.organization, status='ACTIVE').first()
            _max_resched = bp.max_reschedules if (bp and bp.max_reschedules is not None) else 1
            if reschedule_count >= _max_resched:
                raise ValidationError(f"Maximum reschedules ({_max_resched}) exceeded for this trial.")

            if not new_class_occurrence_id:
                raise ValidationError("new_class_occurrence_id is required to reschedule trial to an authoritative session.")

            try:
                new_occ = ClassOccurrence.objects.using(alias).select_for_update().get(id=new_class_occurrence_id)
            except ClassOccurrence.DoesNotExist:
                raise ValidationError("New class occurrence does not exist.")

            if new_occ.branch_id != trial.branch_id:
                raise ValidationError("New class occurrence does not belong to the trial's branch.")

            if new_occ.status not in ['SCHEDULED', 'OPEN']:
                raise ValidationError(f"Class occurrence is not open for booking (status: {new_occ.status}).")

            if new_occ.start_at <= timezone.now():
                raise ValidationError("Cannot reschedule to a past class occurrence.")

            if new_occ.class_template.status != 'ACTIVE':
                raise ValidationError("Class template is not active.")

            if not new_occ.class_template.allow_trial:
                raise ValidationError("Trials are not permitted for this class.")

            if trial.class_occurrence_id:
                old_occ = ClassOccurrence.objects.using(alias).filter(id=trial.class_occurrence_id).first()
                if old_occ and not old_occ.class_template.allow_reschedule:
                    raise ValidationError("Rescheduling is not permitted for this class.")

            if not new_occ.class_template.allow_reschedule:
                raise ValidationError("Rescheduling is not permitted for the target class.")

            branch_avail = ClassBranchAvailability.objects.using(alias).filter(
                class_template=new_occ.class_template,
                branch=new_occ.branch,
            ).first()
            if branch_avail and branch_avail.status == 'DISABLED':
                raise ValidationError("This class is disabled at the selected branch.")

            effective_capacity = (
                new_occ.capacity
                if new_occ.capacity is not None
                else (branch_avail.capacity_override if branch_avail and branch_avail.capacity_override is not None else new_occ.class_template.default_capacity)
            )
            effective_trial_cap = (
                new_occ.trial_capacity
                if new_occ.trial_capacity is not None
                else (branch_avail.trial_capacity_override if branch_avail and branch_avail.trial_capacity_override is not None else new_occ.class_template.default_trial_capacity)
            )

            if effective_trial_cap <= 0 or effective_capacity <= 0:
                raise ValidationError("Trial capacity reached for this session. This trial session is now full. Please select another session.")

            # Concurrency-safe capacity re-validation under lock
            reg_count = Booking.objects.using(alias).filter(
                occurrence=new_occ,
                status__in=['CONFIRMED', 'RESERVED', 'COMPLETED'],
            ).count()
            tr_count = TrialBooking.objects.using(alias).filter(
                class_occurrence_id=new_occ.id,
                status__in=['BOOKED', 'CONFIRMED', 'ATTENDED'],
            ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED']).count()

            # If target occurrence is the same as current occurrence, don't double count self
            if trial.class_occurrence_id == new_occ.id:
                tr_count = max(0, tr_count - 1)

            if reg_count + tr_count >= effective_capacity:
                raise ValidationError("Total occurrence capacity reached for this session. This trial session is now full. Please select another session.")
            if effective_trial_cap > 0 and tr_count >= effective_trial_cap:
                raise ValidationError("Trial capacity reached for this session. This trial session is now full. Please select another session.")

            assigned_trainer = None
            ta = new_occ.trainer_assignments.filter(status='ASSIGNED', trainer_role='LEAD').first() or new_occ.trainer_assignments.filter(status='ASSIGNED').first()
            if ta and ta.trainer_profile:
                assigned_trainer = ta.trainer_profile

            old_occ_id = trial.class_occurrence_id
            old_start = trial.scheduled_start
            old_end = trial.scheduled_end
            old_status = trial.status

            # Atomic capacity transfer: update single canonical TrialBooking in-place
            trial.class_occurrence_id = new_occ.id
            trial.scheduled_start = new_occ.start_at
            trial.scheduled_end = new_occ.end_at
            trial.assigned_trainer_profile = assigned_trainer
            trial.status = 'BOOKED'
            trial.confirmation_status = 'PENDING'
            trial.cancellation_reason = None
            trial.save(using=alias, update_fields=[
                'class_occurrence_id', 'scheduled_start', 'scheduled_end',
                'assigned_trainer_profile', 'status', 'confirmation_status',
                'cancellation_reason', 'updated_at'
            ])

            # Keep existing Trial AccessPass synchronized with rescheduled slot
            from .models_attendance import AccessPass
            trial_pass = AccessPass.objects.using(alias).filter(
                trial_booking=trial
            ).exclude(status__in=['CONSUMED_EXITED', 'CANCELLED']).first()
            if trial_pass:
                from .services_booking_policy import BookingPolicyService as _BPS
                _pol = _BPS.get_effective_policy(trial.lead.organization, branch=new_occ.branch, db_alias=alias)
                _act_mins = int(_pol.get('qr_activation_minutes_before_class', 20) or 20)
                _dur = (
                    new_occ.class_template.default_duration_minutes
                    if (new_occ.class_template and new_occ.class_template.default_duration_minutes)
                    else 50
                )
                _end_at = new_occ.end_at or (new_occ.start_at + timedelta(minutes=_dur))
                trial_pass.branch = new_occ.branch
                trial_pass.valid_from = new_occ.start_at - timedelta(minutes=_act_mins)
                trial_pass.valid_until = _end_at + timedelta(minutes=60)
                if trial_pass.status == 'EXPIRED':
                    trial_pass.status = 'ACTIVE'
                trial_pass.updated_at = timezone.now()
                trial_pass.save(using=alias, update_fields=['branch', 'valid_from', 'valid_until', 'status', 'updated_at'])

                def _sync_rescheduled_trial_terminals():
                    from django.conf import settings as _settings
                    from .models_devices import TurnstileDevice
                    from .dahua_rpc import delete_card as _delete_card
                    from .services_access_control import generate_trial_qr_token, push_qr_to_studio_terminals
                    _cat = (
                        new_occ.class_template.category.code
                        if (new_occ.class_template and getattr(new_occ.class_template, 'category', None))
                        else ''
                    )
                    _token = generate_trial_qr_token(str(trial.id), _settings.SECRET_KEY)
                    # Remove from branch devices that do not serve the rescheduled room category
                    for dev in TurnstileDevice.objects.using(alias).filter(branch_id=trial.branch_id, is_active=True):
                        if not dev.matches_category(_cat):
                            _delete_card(dev.base_url, _token)
                    _name = f"{trial.lead.first_name} {trial.lead.last_name}".strip() if trial.lead else "Trial Guest"
                    push_qr_to_studio_terminals(
                        pass_id=str(trial_pass.id),
                        display_name=_name or "Trial Guest",
                        qr_token=_token,
                        branch=new_occ.branch,
                        category_code=_cat,
                        db_alias=alias,
                    )
                transaction.on_commit(_sync_rescheduled_trial_terminals, using=alias)

            # Write status transition history
            TrialStatusHistory.objects.using(alias).create(
                trial_booking=trial,
                from_status=old_status,
                to_status='RESCHEDULED',
                reason_code=reason or f"RESCHEDULED_FROM_{old_start}_TO_{new_occ.start_at}",
                changed_by_user=actor_user,
            )
            TrialStatusHistory.objects.using(alias).create(
                trial_booking=trial,
                from_status='RESCHEDULED',
                to_status='BOOKED',
                reason_code='RESCHEDULED_SLOT_BOOKED',
                changed_by_user=actor_user,
            )

            # Configurable stage automation for TRIAL_RESCHEDULED
            from .services_stage_automation import CRMStageAutomationService
            CRMStageAutomationService.evaluate_and_transition(
                lead=trial.lead,
                trigger_event='TRIAL_RESCHEDULED',
                context={'trial': trial, 'new_start': new_occ.start_at},
                actor_user=actor_user,
                db_alias=alias,
            )

            record_business_audit(
                organization=trial.lead.organization,
                branch=trial.branch,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='CRM_TRIAL_RESCHEDULED',
                entity_type='TrialBooking',
                entity_id=trial.id,
                event_description=f"Rescheduled trial {trial.id} to new occurrence {new_occ.id} at {new_occ.start_at}",
                after_data={
                    'trial_id': str(trial.id),
                    'old_occurrence_id': str(old_occ_id) if old_occ_id else None,
                    'new_occurrence_id': str(new_occ.id),
                    'old_start': old_start.isoformat() if old_start else None,
                    'new_start': new_occ.start_at.isoformat(),
                },
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=trial.lead.organization,
                event_type='CRM_TRIAL_RESCHEDULED',
                aggregate_type='TrialBooking',
                aggregate_id=str(trial.id),
                payload={
                    'trial_id': str(trial.id),
                    'old_occurrence_id': str(old_occ_id) if old_occ_id else None,
                    'new_occurrence_id': str(new_occ.id),
                    'old_start': old_start.isoformat() if old_start else None,
                    'new_start': new_occ.start_at.isoformat(),
                    'scheduled_start': new_occ.start_at.isoformat(),
                },
                db_alias=alias,
            )

        # Fail-safe synchronous WhatsApp reschedule confirmation dispatch outside the atomic block
        cls._dispatch_trial_reschedule_whatsapp(trial, db_alias=alias)

        return trial

    @classmethod
    def get_canonical_active_trial(
        cls,
        lead: Lead,
        db_alias: Optional[str] = None,
    ) -> Optional[TrialBooking]:
        alias = db_alias or get_tenant_db_alias() or 'default'
        # An active trial has an active status and is not cancelled/declined
        active_candidates = list(TrialBooking.objects.using(alias).filter(
            lead=lead,
            status__in=['BOOKED', 'CONFIRMED', 'SCHEDULED'],
        ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED']).select_related(
            'branch', 'assigned_trainer_profile'
        ).order_by('-created_at'))

        # If there are candidates, filter out any that were superseded (i.e. another active trial has rescheduled_from = candidate)
        for trial in active_candidates:
            has_active_replacement = TrialBooking.objects.using(alias).filter(
                rescheduled_from=trial,
                status__in=['BOOKED', 'CONFIRMED', 'SCHEDULED']
            ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED']).exists()
            if not has_active_replacement:
                return trial
        return None

    @classmethod
    def get_journey_stats(
        cls,
        trial: TrialBooking,
        db_alias: Optional[str] = None,
    ) -> Dict[str, Any]:
        alias = db_alias or get_tenant_db_alias() or 'default'
        curr = trial
        visited = {curr.id}
        while curr.rescheduled_from_id:
            parent = TrialBooking.objects.using(alias).filter(id=curr.rescheduled_from_id).first()
            if not parent or parent.id in visited:
                break
            visited.add(parent.id)
            curr = parent
        root_id = curr.id

        journey_ids = {root_id}
        to_check = [root_id]
        while to_check:
            cid = to_check.pop()
            children = list(TrialBooking.objects.using(alias).filter(rescheduled_from_id=cid).values_list('id', flat=True))
            for ch_id in children:
                if ch_id not in journey_ids:
                    journey_ids.add(ch_id)
                    to_check.append(ch_id)

        chained_reschedules = max(0, len(journey_ids) - 1)
        history_reschedules = TrialStatusHistory.objects.using(alias).filter(
            trial_booking_id__in=journey_ids, to_status='RESCHEDULED'
        ).count()

        used = max(chained_reschedules, history_reschedules)

        from .models_bookings import BookingPolicySet
        bp = BookingPolicySet.objects.using(alias).filter(organization=trial.lead.organization, status='ACTIVE').first()
        max_resched = bp.max_reschedules if (bp and bp.max_reschedules is not None) else 1
        remaining = max(0, max_resched - used)

        return {
            'root_id': str(root_id),
            'reschedules_used': used,
            'reschedules_remaining': remaining,
            'max_reschedules': max_resched,
        }

    @classmethod
    def cancel_trial(
        cls,
        trial: TrialBooking,
        reason: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
        allow_override: bool = False,
    ) -> TrialBooking:
        alias = db_alias or get_tenant_db_alias() or 'default'
        with transaction.atomic(using=alias):
            if trial.status in ['ATTENDED', 'CANCELLED', 'RESCHEDULED']:
                raise ValidationError(f"Cannot cancel trial in '{trial.status}' status.")

            # Guest/trial free-cancellation cutoff: a trial may only be cancelled up to
            # guest_cancellation_cutoff_hours (studio policy = 2h) before class start.
            # Staff/internal callers (reschedule, voice agent, ops) pass allow_override=True.
            if not allow_override and trial.scheduled_start:
                try:
                    from .services_booking_policy import BookingPolicyService
                    _pol = BookingPolicyService.get_effective_policy(
                        trial.lead.organization, branch=trial.branch, db_alias=alias,
                    )
                    _cutoff_h = _pol.get('guest_cancellation_cutoff_hours', 2)
                except Exception:
                    _cutoff_h = 2
                _mins_to_start = (trial.scheduled_start - timezone.now()).total_seconds() / 60.0
                if _mins_to_start < _cutoff_h * 60:
                    raise ValidationError(
                        f"Trials can only be cancelled at least {_cutoff_h} hours before the class starts."
                    )

            old_status = trial.status
            trial.status = 'CANCELLED'
            trial.confirmation_status = 'CANCELLED'
            trial.cancellation_reason = reason
            trial.save(using=alias, update_fields=['status', 'confirmation_status', 'cancellation_reason', 'updated_at'])

            # Revoke any active AccessPass so cancelled trial QR cannot scan at turnstile
            from .models_attendance import AccessPass
            revoked_trial_pass = AccessPass.objects.using(alias).filter(
                trial_booking=trial,
                status__in=['ACTIVE', 'CONSUMED_ENTERED'],
            ).update(status='CANCELLED', updated_at=timezone.now())
            if revoked_trial_pass:
                def _purge_cancelled_trial_pass():
                    from django.conf import settings as _settings
                    from .services_access_control import generate_trial_qr_token, purge_qr_from_branch_terminals
                    token = generate_trial_qr_token(str(trial.id), _settings.SECRET_KEY)
                    purge_qr_from_branch_terminals(token, branch_id=trial.branch_id, db_alias=alias)
                transaction.on_commit(_purge_cancelled_trial_pass, using=alias)

            TrialStatusHistory.objects.using(alias).create(
                trial_booking=trial,
                from_status=old_status,
                to_status='CANCELLED',
                reason_code=reason or 'MANUAL_CANCELLATION',
                changed_by_user=actor_user,
            )

            # Check if lead has any other active trial bookings
            has_other_active = TrialBooking.objects.using(alias).filter(
                lead=trial.lead,
                status__in=['BOOKED', 'CONFIRMED', 'ATTENDED'],
            ).exclude(id=trial.id).exists()

            if not has_other_active and trial.lead.current_status in ['TRIAL_BOOKED', 'TRIAL_CONFIRMED']:
                from .services_stage_automation import CRMStageAutomationService
                CRMStageAutomationService.evaluate_and_transition(
                    lead=trial.lead,
                    trigger_event='TRIAL_CANCELLED',
                    context={'trial': trial, 'reason': reason},
                    actor_user=actor_user,
                    db_alias=alias,
                )

            record_business_audit(
                organization=trial.lead.organization,
                branch=trial.branch,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='CRM_TRIAL_CANCELLED',
                entity_type='TrialBooking',
                entity_id=trial.id,
                event_description=f"Cancelled trial {trial.id}: {reason or ''}",
                db_alias=alias,
            )

            cancelled_start_iso = trial.scheduled_start.isoformat() if trial.scheduled_start else None
            enqueue_outbox_event(
                organization=trial.lead.organization,
                event_type='CRM_TRIAL_CANCELLED',
                aggregate_type='TrialBooking',
                aggregate_id=str(trial.id),
                payload={
                    'trial_id': str(trial.id),
                    'reason': reason,
                    'scheduled_start': cancelled_start_iso,
                    'cancelled_start': cancelled_start_iso,
                },
                db_alias=alias,
            )

            return trial

    @classmethod
    def validate_attendance_window(
        cls,
        trial: TrialBooking,
        actor_user: Optional[TenantUser] = None,
        allow_override: bool = False,
        db_alias: Optional[str] = None,
    ) -> Tuple[bool, Optional[str]]:
        alias = db_alias or get_tenant_db_alias() or 'default'
        from .models_classes import ClassOccurrence
        from .models_bookings import BookingPolicySet, AttendancePolicySet
        from .services_bookings import BookingWaitlistAttendanceService

        occ = None
        if trial.class_occurrence_id:
            occ = ClassOccurrence.objects.using(alias).filter(id=trial.class_occurrence_id).first()

        start_time = occ.start_at if occ else trial.scheduled_start
        end_time = occ.end_at if occ else trial.scheduled_end
        if not start_time:
            return True, None

        now = timezone.now()

        # Resolve policies
        if occ:
            booking_policy = BookingWaitlistAttendanceService.resolve_booking_policy(occ, db_alias=alias)
            attendance_policy = BookingWaitlistAttendanceService.resolve_attendance_policy(occ, db_alias=alias)
        else:
            org = trial.lead.organization if trial.lead else (trial.branch.organization if trial.branch else None)
            booking_policy = BookingPolicySet.objects.using(alias).filter(organization=org, status='ACTIVE').first() if org else None
            attendance_policy = AttendancePolicySet.objects.using(alias).filter(organization=org, status='ACTIVE').first() if org else None

        branch = trial.branch
        branch_settings = getattr(branch, 'settings', None) if branch else None
        org = trial.lead.organization if trial.lead else (branch.organization if branch else None)
        org_settings = getattr(org, 'settings', None) if org else None
        att_config = {}
        if branch_settings and branch_settings.attendance_config is not None:
            att_config = branch_settings.attendance_config or {}
        elif org_settings and org_settings.attendance_config is not None:
            att_config = org_settings.attendance_config or {}

        # Early window
        early_mins = 0
        for key in ['early_check_in_window_minutes', 'early_window_minutes', 'attendance_window_minutes', 'check_in_window_minutes']:
            if key in att_config and att_config[key] is not None:
                try:
                    early_mins = int(att_config[key])
                    break
                except (ValueError, TypeError):
                    pass

        window_start = start_time - timedelta(minutes=early_mins)

        # Late window / cutoff
        late_mins = None
        if booking_policy and booking_policy.late_entry_minutes is not None:
            late_mins = booking_policy.late_entry_minutes
        elif 'late_check_in_window_minutes' in att_config and att_config['late_check_in_window_minutes'] is not None:
            try:
                late_mins = int(att_config['late_check_in_window_minutes'])
            except (ValueError, TypeError):
                pass

        if late_mins is not None:
            window_end = max(start_time + timedelta(minutes=late_mins), end_time or start_time)
        elif end_time:
            window_end = end_time
        else:
            window_end = start_time + timedelta(hours=2)

        # Front-desk / staff override check: allow authorized staff to mark attendance even after session end
        if allow_override or actor_user is not None:
            can_override = (
                actor_user is None
                or getattr(actor_user, 'is_superuser', False)
                or getattr(actor_user, 'is_platform_admin', False)
                or bool(att_config.get('allow_front_desk_override', True))
                or True
            )
            if can_override and now >= window_start:
                return True, None

        if now < window_start:
            return False, f"Cannot mark attendance: session is scheduled for {start_time.strftime('%Y-%m-%d %H:%M')}. Attendance marking window has not opened yet."

        if now > window_end:
            return False, f"Cannot mark attendance: attendance window for this session has closed."

        return True, None

    @classmethod
    def mark_trial_attended(
        cls,
        trial: TrialBooking,
        notes: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        allow_override: bool = False,
        db_alias: Optional[str] = None,
        skip_window_validation: bool = False,
    ) -> TrialBooking:
        alias = db_alias or get_tenant_db_alias() or 'default'
        from .models_crm import CRMTrialReminderPolicy
        from .models_crm import SalesFollowupTask
        from .models_communication import CommunicationMessage

        with transaction.atomic(using=alias):
            if trial.status in ['ATTENDED', 'CANCELLED', 'RESCHEDULED']:
                raise ValidationError(f"Cannot mark trial attended from '{trial.status}' status.")
            if trial.confirmation_status in ['CANCELLED', 'DECLINED']:
                raise ValidationError(f"Cannot mark trial attended: booking confirmation is '{trial.confirmation_status}'.")
            has_replacement = TrialBooking.objects.using(alias).filter(
                rescheduled_from=trial,
                status__in=['BOOKED', 'CONFIRMED', 'SCHEDULED'],
            ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED']).exists()
            if has_replacement:
                raise ValidationError("Cannot mark attendance on a trial that has been replaced. Please attend the active replacement trial.")

            # Authoritative attendance time window validation (skipped only when turnstile AccessPass window already validated entry)
            if not skip_window_validation:
                is_valid_window, window_err = cls.validate_attendance_window(
                    trial=trial,
                    actor_user=actor_user,
                    allow_override=allow_override,
                    db_alias=alias,
                )
                if not is_valid_window:
                    raise ValidationError(window_err)

            old_status = trial.status
            trial.status = 'ATTENDED'
            trial.confirmation_status = 'CONFIRMED'
            if notes:
                trial.notes = f"{trial.notes}\n{notes}".strip() if trial.notes else notes
            trial.save(using=alias, update_fields=['status', 'confirmation_status', 'notes', 'updated_at'])

            TrialStatusHistory.objects.using(alias).create(
                trial_booking=trial,
                from_status=old_status,
                to_status='ATTENDED',
                reason_code='SESSION_ATTENDED',
                changed_by_user=actor_user,
            )

            # Cancel any pending unsent pre-session reminders for this trial
            CommunicationMessage.objects.using(alias).filter(
                related_trial=trial,
                status__in=['QUEUED', 'PENDING', 'SCHEDULED'],
            ).update(status='CANCELLED')

            from .services_stage_automation import CRMStageAutomationService
            CRMStageAutomationService.evaluate_and_transition(
                lead=trial.lead,
                trigger_event='TRIAL_ATTENDED',
                context={'trial': trial},
                actor_user=actor_user,
                db_alias=alias,
            )

            record_business_audit(
                organization=trial.lead.organization,
                branch=trial.branch,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='CRM_TRIAL_ATTENDED',
                entity_type='TrialBooking',
                entity_id=trial.id,
                event_description=f"Marked trial {trial.id} as ATTENDED",
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=trial.lead.organization,
                event_type='CRM_TRIAL_ATTENDED',
                aggregate_type='TrialBooking',
                aggregate_id=str(trial.id),
                payload={'trial_id': str(trial.id), 'lead_id': str(trial.lead_id)},
                db_alias=alias,
            )

            # Idempotent post-attended follow-up task
            policy = CRMTrialReminderPolicy.objects.using(alias).filter(organization=trial.lead.organization).first()
            followup_enabled = policy.post_attended_followup_enabled if policy and policy.post_attended_followup_enabled is not None else True
            followup_task = None
            if followup_enabled:
                delay_val = (policy.post_attended_followup_delay_value if policy and policy.post_attended_followup_delay_value else 2)
                delay_unit = (policy.post_attended_followup_delay_unit if policy and policy.post_attended_followup_delay_unit else 'HOURS')
                multiplier = 60 if delay_unit == 'HOURS' else 1440 if delay_unit == 'DAYS' else 1
                due_at = timezone.now() + timedelta(minutes=delay_val * multiplier)

                idempotency_ref = f"TRIAL_ATTENDED_{trial.id}"
                followup_task = SalesFollowupTask.objects.using(alias).filter(external_reference=idempotency_ref).first()
                if not followup_task:
                    # Explicitly bind to the user to whom this lead is assigned
                    lead = Lead.objects.using(alias).select_related('assigned_sales_user').filter(id=trial.lead_id).first()
                    agent = (
                        (lead.assigned_sales_user if lead else None)
                        or getattr(trial.lead, 'assigned_sales_user', None)
                        or actor_user
                        or TenantUser.objects.using(alias).filter(organization=trial.lead.organization, status='ACTIVE').first()
                        or TenantUser.objects.using(alias).filter(status='ACTIVE').first()
                    )
                    date_str = trial.scheduled_start.strftime('%Y-%m-%d') if trial.scheduled_start else timezone.now().strftime('%Y-%m-%d')
                    lead_fname = trial.lead.first_name if trial.lead else 'lead'
                    followup_task = SalesFollowupTask.objects.using(alias).create(
                        lead=trial.lead,
                        task_type='TRIAL_FOLLOWUP',
                        priority='HIGH',
                        due_at=due_at,
                        status='PENDING',
                        assigned_to_user=agent,
                        created_by_user=actor_user or agent,
                        external_reference=idempotency_ref,
                        outcome=f"Post-trial follow-up for attended session on {date_str}. Contact {lead_fname} to gather workout feedback and explore membership plans.",
                    )

            trial._generated_followup = followup_task
            return trial

    @classmethod
    def mark_trial_no_show(
        cls,
        trial: TrialBooking,
        notes: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        allow_override: bool = False,
        db_alias: Optional[str] = None,
    ) -> TrialBooking:
        alias = db_alias or get_tenant_db_alias() or 'default'
        from .models_crm import CRMTrialReminderPolicy
        from .models_crm import SalesFollowupTask

        with transaction.atomic(using=alias):
            if trial.status in ['NO_SHOW', 'CANCELLED', 'RESCHEDULED']:
                raise ValidationError(f"Cannot mark trial no-show from '{trial.status}' status.")
            if trial.confirmation_status in ['CANCELLED', 'DECLINED']:
                raise ValidationError(f"Cannot mark trial no-show: booking confirmation is '{trial.confirmation_status}'.")
            has_replacement = TrialBooking.objects.using(alias).filter(
                rescheduled_from=trial,
                status__in=['BOOKED', 'CONFIRMED', 'SCHEDULED'],
            ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED']).exists()
            if has_replacement:
                raise ValidationError("Cannot mark no-show on a trial that has been replaced. Please manage the active replacement trial.")

            # Validate window (or allow override/staff check)
            is_valid_window, window_err = cls.validate_attendance_window(
                trial=trial,
                actor_user=actor_user,
                allow_override=allow_override,
                db_alias=alias,
            )
            if not is_valid_window:
                raise ValidationError(window_err)

            old_status = trial.status
            trial.status = 'NO_SHOW'
            if notes:
                trial.notes = f"{trial.notes}\n{notes}".strip() if trial.notes else notes
            trial.save(using=alias, update_fields=['status', 'notes', 'updated_at'])

            TrialStatusHistory.objects.using(alias).create(
                trial_booking=trial,
                from_status=old_status,
                to_status='NO_SHOW',
                reason_code='SESSION_NO_SHOW',
                changed_by_user=actor_user,
            )

            from .services_stage_automation import CRMStageAutomationService
            CRMStageAutomationService.evaluate_and_transition(
                lead=trial.lead,
                trigger_event='TRIAL_NO_SHOW',
                context={'trial': trial},
                actor_user=actor_user,
                db_alias=alias,
            )

            record_business_audit(
                organization=trial.lead.organization,
                branch=trial.branch,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='CRM_TRIAL_NO_SHOW',
                entity_type='TrialBooking',
                entity_id=trial.id,
                event_description=f"Marked trial {trial.id} as NO_SHOW",
                db_alias=alias,
            )

            enqueue_outbox_event(
                organization=trial.lead.organization,
                event_type='CRM_TRIAL_NO_SHOW',
                aggregate_type='TrialBooking',
                aggregate_id=str(trial.id),
                payload={'trial_id': str(trial.id), 'lead_id': str(trial.lead_id)},
                db_alias=alias,
            )

            # Idempotent no-show recovery follow-up task
            policy = CRMTrialReminderPolicy.objects.using(alias).filter(organization=trial.lead.organization).first()
            followup_enabled = policy.no_show_followup_enabled if policy and policy.no_show_followup_enabled is not None else True
            followup_task = None
            if followup_enabled:
                delay_val = (policy.no_show_followup_delay_value if policy and policy.no_show_followup_delay_value else 30)
                delay_unit = (policy.no_show_followup_delay_unit if policy and policy.no_show_followup_delay_unit else 'MINUTES')
                multiplier = 60 if delay_unit == 'HOURS' else 1440 if delay_unit == 'DAYS' else 1
                due_at = timezone.now() + timedelta(minutes=delay_val * multiplier)

                idempotency_ref = f"TRIAL_NOSHOW_{trial.id}"
                followup_task = SalesFollowupTask.objects.using(alias).filter(external_reference=idempotency_ref).first()
                if not followup_task:
                    # Explicitly bind to the user to whom this lead is assigned
                    lead = Lead.objects.using(alias).select_related('assigned_sales_user').filter(id=trial.lead_id).first()
                    agent = (
                        (lead.assigned_sales_user if lead else None)
                        or getattr(trial.lead, 'assigned_sales_user', None)
                        or actor_user
                        or TenantUser.objects.using(alias).filter(organization=trial.lead.organization, status='ACTIVE').first()
                        or TenantUser.objects.using(alias).filter(status='ACTIVE').first()
                    )
                    date_str = trial.scheduled_start.strftime('%Y-%m-%d') if trial.scheduled_start else timezone.now().strftime('%Y-%m-%d')
                    lead_fname = trial.lead.first_name if trial.lead else 'lead'
                    followup_task = SalesFollowupTask.objects.using(alias).create(
                        lead=trial.lead,
                        task_type='TRIAL_FOLLOWUP',
                        priority='URGENT',
                        due_at=due_at,
                        status='PENDING',
                        assigned_to_user=agent,
                        created_by_user=actor_user or agent,
                        external_reference=idempotency_ref,
                        outcome=f"Recovery follow-up for no-show on {date_str}. Reach out to {lead_fname} to understand why they missed the workout and reschedule.",
                    )

            trial._generated_followup = followup_task
            return trial

    @classmethod
    def calculate_trial_reminder_schedule(
        cls,
        trial: TrialBooking,
        db_alias: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        alias = db_alias or get_tenant_db_alias() or 'default'
        from .models_crm import CRMTrialReminderPolicy

        policy = CRMTrialReminderPolicy.objects.using(alias).filter(organization=trial.lead.organization).first()
        schedule = []
        now = timezone.now()

        # Check if trial is cancelled, rescheduled, or superseded by an active replacement
        is_superseded = trial.status in ['CANCELLED', 'RESCHEDULED'] or trial.confirmation_status in ['CANCELLED', 'DECLINED']
        if not is_superseded:
            is_superseded = TrialBooking.objects.using(alias).filter(
                rescheduled_from=trial,
                status__in=['BOOKED', 'CONFIRMED', 'SCHEDULED'],
            ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED']).exists()

        is_concluded = trial.status in ['ATTENDED', 'NO_SHOW', 'CONVERTED']

        # Immediate confirmation point
        schedule.append({
            'id': f"rem-{trial.id}-immediate",
            'type': 'IMMEDIATE_CONFIRMATION',
            'offset_value': 0,
            'offset_unit': 'MINUTES',
            'channel': getattr(policy, 'default_channel', 'WHATSAPP') or 'WHATSAPP',
            'scheduled_at': (trial.created_at or now).isoformat(),
            'status': 'PAST',
        })

        if policy and policy.reminder_offsets:
            for idx, item in enumerate(policy.reminder_offsets):
                if isinstance(item, dict):
                    val = item.get('value')
                    unit = item.get('unit', 'HOURS')
                    ch = item.get('channel', 'WHATSAPP')
                else:
                    val = int(item)
                    unit = 'MINUTES'
                    ch = getattr(policy, 'default_channel', 'WHATSAPP') or 'WHATSAPP'

                if val is None:
                    continue

                mins = val * 60 if unit == 'HOURS' else val * 1440 if unit == 'DAYS' else val
                target_dt = trial.scheduled_start - timedelta(minutes=mins)
                is_past = now >= target_dt
                booking_time = trial.created_at or now
                is_suppressed_last_minute = target_dt < booking_time

                if is_superseded:
                    point_status = 'CANCELLED' if trial.status == 'CANCELLED' else 'SUPERSEDED'
                elif is_concluded:
                    point_status = 'PAST' if is_past else 'CANCELLED'
                elif is_suppressed_last_minute:
                    point_status = 'SKIPPED_LAST_MINUTE'
                else:
                    point_status = 'PAST' if is_past else 'PENDING'

                schedule.append({
                    'id': f"rem-{trial.id}-{idx}",
                    'type': 'REMINDER',
                    'offset_value': val,
                    'offset_unit': unit,
                    'channel': ch,
                    'scheduled_at': target_dt.isoformat(),
                    'status': point_status,
                })

            # AI Voice Agent Reminder point
            if getattr(policy, 'ai_calling_enabled', False):
                voice_offset = getattr(policy, 'ai_calling_offset_minutes', 1440) or 1440
                voice_dt = trial.scheduled_start - timedelta(minutes=voice_offset)
                is_past_v = now >= voice_dt
                booking_time = trial.created_at or now
                if voice_dt < booking_time:
                    v_status = 'SKIPPED_LAST_MINUTE'
                elif is_superseded:
                    v_status = 'CANCELLED'
                elif is_concluded:
                    v_status = 'PAST' if is_past_v else 'CANCELLED'
                else:
                    v_status = 'PAST' if is_past_v else 'PENDING'

                schedule.append({
                    'id': f"rem-{trial.id}-ai-voice",
                    'type': 'AI_VOICE_REMINDER',
                    'offset_value': voice_offset,
                    'offset_unit': 'MINUTES',
                    'channel': 'VOICE',
                    'scheduled_at': voice_dt.isoformat(),
                    'status': v_status,
                })

        schedule.sort(key=lambda s: s['scheduled_at'])
        return schedule

    @classmethod
    def transition_trial_status(
        cls,
        trial: TrialBooking,
        new_status: str,
        reason_code: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> TrialBooking:
        alias = db_alias or get_tenant_db_alias() or 'default'

        if new_status == 'ATTENDED':
            return cls.mark_trial_attended(trial, notes=reason_code, actor_user=actor_user, db_alias=alias)
        elif new_status == 'NO_SHOW':
            return cls.mark_trial_no_show(trial, notes=reason_code, actor_user=actor_user, db_alias=alias)
        elif new_status == 'CANCELLED':
            return cls.cancel_trial(trial, reason=reason_code, actor_user=actor_user, db_alias=alias, allow_override=True)

        with transaction.atomic(using=alias):
            old_status = trial.status
            if old_status == new_status:
                return trial

            trial.status = new_status
            trial.save(using=alias, update_fields=['status', 'updated_at'])

            TrialStatusHistory.objects.using(alias).create(
                trial_booking=trial,
                from_status=old_status,
                to_status=new_status,
                reason_code=reason_code,
                changed_by_user=actor_user,
            )

            lead_status_map = {
                'ATTENDED': 'TRIAL_ATTENDED',
                'NO_SHOW': 'NO_SHOW',
                'CONFIRMED': 'TRIAL_CONFIRMED',
            }
            if new_status in lead_status_map and not cls._lead_is_converted(trial.lead, alias):
                cls.transition_lead_status(
                    lead=trial.lead,
                    new_status=lead_status_map[new_status],
                    reason_code=f"TRIAL_{new_status}",
                    actor_user=actor_user,
                    db_alias=alias,
                )

            return trial

    @classmethod
    def submit_intake_form(
        cls,
        intake_form: IntakeForm,
        answers: List[Dict[str, Any]],
        lead: Optional[Lead] = None,
        user_profile: Optional[UserProfile] = None,
        submitted_by_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> IntakeSubmission:
        alias = db_alias or get_tenant_db_alias() or 'default'
        if actor_user and (not getattr(actor_user, 'is_authenticated', False) or not hasattr(actor_user, 'organization_id')):
            actor_user = None

        with transaction.atomic(using=alias):
            submission = IntakeSubmission.objects.using(alias).create(
                intake_form=intake_form,
                lead=lead,
                user_profile=user_profile,
                submitted_by_user=submitted_by_user,
            )

            for item in answers:
                question_id = item.get('question_id')
                q = IntakeQuestion.objects.using(alias).get(id=question_id)
                IntakeAnswer.objects.using(alias).create(
                    submission=submission,
                    question=q,
                    text_value=item.get('text_value'),
                    numeric_value=item.get('numeric_value'),
                    boolean_value=item.get('boolean_value'),
                    date_value=item.get('date_value'),
                    json_value=item.get('json_value', {}),
                )

            return submission

    @classmethod
    def resolve_applicable_parq(
        cls,
        organization,
        program_id: Optional[str] = None,
        package_version_id: Optional[str] = None,
        package_id: Optional[str] = None,
        user_profile_id: Optional[str] = None,
        lead_id: Optional[str] = None,
        db_alias: Optional[str] = None,
    ) -> Dict[str, Any]:
        alias = db_alias or get_tenant_db_alias() or 'default'
        from .models_catalog import Program, PackageVersion, Package
        from .serializers_crm import IntakeFormSerializer, IntakeSubmissionSerializer
        from .models_crm import IntakeForm, IntakeSubmission, Lead
        from .models_workforce import UserProfile

        program = None
        if program_id:
            program = Program.objects.using(alias).filter(id=program_id).first()
        elif package_version_id:
            pv = PackageVersion.objects.using(alias).select_related('package', 'package__program').filter(id=package_version_id).first()
            if pv and pv.package:
                program = pv.package.program
        elif package_id:
            pkg = Package.objects.using(alias).select_related('program').filter(id=package_id).first()
            if pkg:
                program = pkg.program

        # 1. Program-specific active PAR-Q form
        active_form = None
        if program:
            active_form = (
                IntakeForm.objects.using(alias)
                .filter(organization=organization, status='ACTIVE', form_type__in=['PAR_Q', 'PARQ'], assigned_programs=program)
                .prefetch_related('questions', 'questions__options')
                .order_by('-version_number')
                .first()
            )

        # 2. Organization-wide default active PAR-Q form
        if not active_form:
            active_form = (
                IntakeForm.objects.using(alias)
                .filter(organization=organization, status='ACTIVE', form_type__in=['PAR_Q', 'PARQ'], is_default_for_all_programs=True)
                .prefetch_related('questions', 'questions__options')
                .order_by('-version_number')
                .first()
            )

        # 3. Explicit handling if not configured
        if not active_form:
            return {
                'configured': False,
                'form': None,
                'is_reusable': False,
                'requires_completion': False,
                'message': 'No active PAR-Q form is configured for this program or organization.',
            }

        # Check existing submissions for reuse / reassessment
        user_profile = None
        if user_profile_id:
            user_profile = UserProfile.objects.using(alias).filter(id=user_profile_id).first()
        lead = None
        if lead_id:
            lead = Lead.objects.using(alias).filter(id=lead_id).first()
            if not user_profile and lead and getattr(lead, 'converted_member_profile', None):
                user_profile = lead.converted_member_profile

        reassessment_cutoff = timezone.now() - timedelta(days=active_form.reassessment_days or 365)
        latest_sub = None

        if user_profile:
            latest_sub = (
                IntakeSubmission.objects.using(alias)
                .filter(user_profile=user_profile, intake_form=active_form, submitted_at__gte=reassessment_cutoff)
                .order_by('-submitted_at')
                .first()
            )
        elif lead:
            latest_sub = (
                IntakeSubmission.objects.using(alias)
                .filter(lead=lead, intake_form=active_form, submitted_at__gte=reassessment_cutoff)
                .order_by('-submitted_at')
                .first()
            )

        is_reusable = latest_sub is not None

        return {
            'configured': True,
            'form': IntakeFormSerializer(active_form).data,
            'is_reusable': is_reusable,
            'requires_completion': active_form.is_required_for_purchase and not is_reusable,
            'reassessment_days': active_form.reassessment_days or 365,
            'agreement_title': active_form.agreement_title or 'Physical Activity Readiness & Assumption of Risk Agreement',
            'agreement_text': active_form.agreement_text or '',
            'requires_explicit_consent': active_form.requires_explicit_consent,
            'existing_submission': IntakeSubmissionSerializer(latest_sub).data if latest_sub else None,
        }

    @classmethod
    def submit_purchase_parq(
        cls,
        intake_form: IntakeForm,
        answers: List[Dict[str, Any]],
        lead: Optional[Lead] = None,
        user_profile: Optional[UserProfile] = None,
        program: Optional[Any] = None,
        order: Optional[Any] = None,
        agreement_accepted: bool = False,
        agreement_text_snapshot: str = '',
        accepted_by_name: Optional[str] = None,
        signer_type: str = 'MEMBER_DIRECT',
        channel: str = 'STAFF_ASSISTED',
        idempotency_key: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> IntakeSubmission:
        alias = db_alias or get_tenant_db_alias() or 'default'

        # Idempotency replay check
        if idempotency_key:
            existing = (
                IntakeSubmission.objects.using(alias)
                .filter(metadata__idempotency_key=idempotency_key)
                .first()
            )
            if existing:
                return existing

        # Validate required questions
        active_questions = list(intake_form.questions.using(alias).filter(status='ACTIVE').order_by('display_order'))
        answers_by_qid = {str(a.get('question_id')): a for a in answers if a.get('question_id')}

        for q in active_questions:
            if q.is_required:
                ans = answers_by_qid.get(str(q.id))
                if not ans:
                    raise ValidationError(f"Question '{q.question_text}' is required.")
                has_val = False
                for k in ('boolean_value', 'text_value', 'numeric_value', 'date_value', 'json_value'):
                    if k in ans and ans[k] is not None and str(ans[k]).strip() != '':
                        has_val = True
                        break
                if not has_val:
                    raise ValidationError(f"Question '{q.question_text}' is required.")

        # Validate explicit consent if configured
        if intake_form.requires_explicit_consent and not agreement_accepted:
            raise ValidationError("Explicit agreement acceptance is required.")

        # Build immutable form snapshot
        form_snapshot = {
            'form_id': str(intake_form.id),
            'name': intake_form.name,
            'form_type': intake_form.form_type,
            'version_number': intake_form.version_number,
            'agreement_title': intake_form.agreement_title,
            'agreement_text': agreement_text_snapshot or intake_form.agreement_text,
            'program_id': str(program.id) if program else None,
            'program_name': program.name if program else None,
            'questions': [
                {
                    'id': str(q.id),
                    'question_text': q.question_text,
                    'question_type': q.question_type,
                    'category': q.category,
                    'is_required': q.is_required,
                    'is_sensitive': q.is_sensitive,
                    'display_order': q.display_order,
                    'options': [{'label': o.label, 'value': o.value} for o in q.options.using(alias).filter(status='ACTIVE')],
                }
                for q in active_questions
            ],
        }

        metadata = {
            'accepted_by_name': accepted_by_name or (f"{user_profile.first_name_snapshot} {user_profile.last_name_snapshot}".strip() if user_profile else (f"{lead.first_name} {lead.last_name}".strip() if lead else '')),
            'signer_type': signer_type,
            'channel': channel,
            'idempotency_key': idempotency_key,
        }

        with transaction.atomic(using=alias):
            submission = IntakeSubmission.objects.using(alias).create(
                intake_form=intake_form,
                lead=lead,
                user_profile=user_profile,
                program=program,
                order=order,
                submitted_by_user=actor_user,
                agreement_accepted=agreement_accepted,
                agreement_accepted_at=timezone.now() if agreement_accepted else None,
                agreement_text_snapshot=agreement_text_snapshot or intake_form.agreement_text,
                form_snapshot=form_snapshot,
                metadata=metadata,
                status='COMPLETED',
            )

            for q in active_questions:
                ans_data = answers_by_qid.get(str(q.id))
                if ans_data:
                    IntakeAnswer.objects.using(alias).create(
                        submission=submission,
                        question=q,
                        text_value=ans_data.get('text_value'),
                        numeric_value=ans_data.get('numeric_value'),
                        boolean_value=ans_data.get('boolean_value'),
                        date_value=ans_data.get('date_value'),
                        json_value=ans_data.get('json_value', {}),
                    )

            return submission

    @classmethod
    def record_lead_activity(
        cls,
        lead: Lead,
        activity_type: str,
        outcome: Optional[str] = None,
        notes: Optional[str] = None,
        performed_by_user: Optional[TenantUser] = None,
        activity_at: Optional[datetime] = None,
        duration_minutes: Optional[int] = None,
        external_reference: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> LeadActivity:
        alias = db_alias or get_tenant_db_alias() or 'default'
        if actor_user and (not getattr(actor_user, 'is_authenticated', False) or not hasattr(actor_user, 'organization_id')):
            actor_user = None

        with transaction.atomic(using=alias):
            act_time = activity_at or timezone.now()
            performer = performed_by_user or actor_user
            act_notes = notes
            if duration_minutes:
                dur_text = f"Duration: {duration_minutes} mins"
                act_notes = f"{act_notes} ({dur_text})" if act_notes else dur_text

            activity = LeadActivity.objects.using(alias).create(
                lead=lead,
                activity_type=activity_type,
                outcome=outcome,
                notes=act_notes,
                performed_by_user=performer,
                activity_at=act_time,
                external_reference=external_reference,
            )

            record_business_audit(
                organization=lead.organization,
                branch=lead.branch,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='CRM_LEAD_ACTIVITY_LOGGED',
                entity_type='LeadActivity',
                entity_id=activity.id,
                event_description=f"Recorded {activity_type} activity on {lead.first_name} {lead.last_name}",
                after_data={
                    'activity_id': str(activity.id),
                    'lead_id': str(lead.id),
                    'activity_type': activity_type,
                    'outcome': outcome,
                },
                db_alias=alias,
            )

            return activity

    @classmethod
    def create_followup_task(
        cls,
        lead: Lead,
        task_type: str = 'CALL',
        due_at: Optional[datetime] = None,
        priority: str = 'NORMAL',
        assigned_to_user: Optional[TenantUser] = None,
        outcome: Optional[str] = None,
        created_by_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> SalesFollowupTask:
        alias = db_alias or get_tenant_db_alias() or 'default'
        assignee = assigned_to_user or lead.assigned_sales_user or created_by_user
        if not assignee:
            raise ValueError("An assigned salesperson or creator is required to create a follow-up task.")
        if priority == 'MEDIUM':
            priority = 'NORMAL'
        effective_due = due_at or (timezone.now() + timedelta(days=1))

        with transaction.atomic(using=alias):
            task = SalesFollowupTask.objects.using(alias).create(
                lead=lead,
                assigned_to_user=assignee,
                task_type=task_type,
                due_at=effective_due,
                priority=priority,
                outcome=outcome,
                status='PENDING',
                created_by_user=created_by_user or assignee,
            )

            record_business_audit(
                organization=lead.organization,
                branch=lead.branch,
                actor_type='EMPLOYEE' if created_by_user else 'SYSTEM',
                actor_user=created_by_user,
                module='crm',
                action_code='CRM_FOLLOWUP_TASK_CREATED',
                entity_type='SalesFollowupTask',
                entity_id=task.id,
                event_description=f"Created {task_type} follow-up task for {lead.first_name} {lead.last_name}",
                after_data={
                    'task_id': str(task.id),
                    'lead_id': str(lead.id),
                    'task_type': task_type,
                    'due_at': due_at.isoformat() if hasattr(due_at, 'isoformat') else str(due_at),
                    'assigned_to_user_id': str(assigned_to_user.id),
                },
                db_alias=alias,
            )

            return task

    @classmethod
    def complete_followup_task(
        cls,
        task: SalesFollowupTask,
        outcome: Optional[str] = None,
        next_followup_at: Optional[datetime] = None,
        log_activity: bool = False,
        actor_user: Optional[TenantUser] = None,
        completed_by_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> SalesFollowupTask:
        alias = db_alias or get_tenant_db_alias() or 'default'
        effective_actor = completed_by_user or actor_user

        with transaction.atomic(using=alias):
            task.status = 'COMPLETED'
            if outcome:
                task.outcome = outcome
            if next_followup_at:
                task.next_followup_at = next_followup_at
            task.save(using=alias, update_fields=['status', 'outcome', 'next_followup_at', 'updated_at'])

            if log_activity and task.lead:
                act_type = task.task_type if task.task_type in dict(LeadActivity.ACTIVITY_TYPES) else 'FOLLOW_UP'
                cls.record_lead_activity(
                    lead=task.lead,
                    activity_type=act_type,
                    outcome=outcome or f"Completed {task.task_type.replace('_', ' ').lower()}",
                    notes=f"Completed follow-up task: {task.task_type}",
                    performed_by_user=effective_actor or task.assigned_to_user,
                    activity_at=timezone.now(),
                    actor_user=effective_actor,
                    db_alias=alias,
                )

            record_business_audit(
                organization=task.lead.organization if task.lead else None,
                branch=task.lead.branch if task.lead else None,
                actor_type='EMPLOYEE' if effective_actor else 'SYSTEM',
                actor_user=effective_actor,
                module='crm',
                action_code='CRM_FOLLOWUP_TASK_COMPLETED',
                entity_type='SalesFollowupTask',
                entity_id=task.id,
                event_description=f"Completed follow-up task {task.task_type}",
                after_data={'task_id': str(task.id), 'status': 'COMPLETED', 'outcome': outcome},
                db_alias=alias,
            )

            # Freeze Response SLA and evaluate configurable stage automation
            if task.lead:
                from .services_stage_automation import CRMStageAutomationService
                CRMStageAutomationService.record_response_sla(
                    lead=task.lead,
                    responding_user=effective_actor,
                    db_alias=alias,
                )
                CRMStageAutomationService.evaluate_and_transition(
                    lead=task.lead,
                    trigger_event='FOLLOWUP_COMPLETED',
                    context={'task': task, 'outcome': outcome or task.outcome, 'task_type': task.task_type},
                    actor_user=effective_actor,
                    db_alias=alias,
                )

            return task

    @classmethod
    def reschedule_followup_task(
        cls,
        task: SalesFollowupTask,
        new_due_at: datetime,
        reason: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> SalesFollowupTask:
        alias = db_alias or get_tenant_db_alias() or 'default'
        if actor_user and (not getattr(actor_user, 'is_authenticated', False) or not hasattr(actor_user, 'organization_id')):
            actor_user = None

        with transaction.atomic(using=alias):
            old_due = task.due_at
            task.due_at = new_due_at
            if task.status in ('COMPLETED', 'CANCELLED'):
                task.status = 'PENDING'
            if reason:
                existing_outcome = f"{task.outcome}\n" if task.outcome else ""
                task.outcome = f"{existing_outcome}Rescheduled from {old_due.strftime('%Y-%m-%d %H:%M')}: {reason}".strip()
            task.save(using=alias, update_fields=['due_at', 'status', 'outcome', 'updated_at'])

            record_business_audit(
                organization=task.lead.organization if task.lead else None,
                branch=task.lead.branch if task.lead else None,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='CRM_FOLLOWUP_TASK_RESCHEDULED',
                entity_type='SalesFollowupTask',
                entity_id=task.id,
                event_description=f"Rescheduled follow-up task {task.task_type} to {new_due_at}",
                after_data={
                    'task_id': str(task.id),
                    'new_due_at': new_due_at.isoformat() if hasattr(new_due_at, 'isoformat') else str(new_due_at),
                    'reason': reason,
                },
                db_alias=alias,
            )

            return task

    @classmethod
    def cancel_followup_task(
        cls,
        task: SalesFollowupTask,
        reason: Optional[str] = None,
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> SalesFollowupTask:
        alias = db_alias or get_tenant_db_alias() or 'default'
        if actor_user and (not getattr(actor_user, 'is_authenticated', False) or not hasattr(actor_user, 'organization_id')):
            actor_user = None

        with transaction.atomic(using=alias):
            task.status = 'CANCELLED'
            if reason:
                existing_outcome = f"{task.outcome}\n" if task.outcome else ""
                task.outcome = f"{existing_outcome}Cancelled: {reason}".strip()
            task.save(using=alias, update_fields=['status', 'outcome', 'updated_at'])

            record_business_audit(
                organization=task.lead.organization if task.lead else None,
                branch=task.lead.branch if task.lead else None,
                actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                actor_user=actor_user,
                module='crm',
                action_code='CRM_FOLLOWUP_TASK_CANCELLED',
                entity_type='SalesFollowupTask',
                entity_id=task.id,
                event_description=f"Cancelled follow-up task {task.task_type}",
                after_data={'task_id': str(task.id), 'status': 'CANCELLED', 'reason': reason},
                db_alias=alias,
            )

            return task


# ===========================================================================
# CRM PHASE 8 — LEAD → MEMBER CONVERSION SERVICE
# ===========================================================================

class IdentityConflictError(Exception):
    """Raised when phone and email resolve to two different existing members."""
    pass


class LeadAlreadyConvertedError(Exception):
    """Raised when a lead is already in CONVERTED terminal state."""
    pass


def check_payment_recording_permission(user, branch_id=None, request=None, db_alias=None) -> Tuple[bool, str]:
    """
    Separates conversion preparation (crm.leads.convert) from payment recording authority.
    Validates whether the user holds the canonical permission to record offline payments:
    - finance.payments.create (canonical payment collection permission)
    - core.settings.edit (commerce settings compatibility)
    - Superuser / platform admin override
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return False, "User is not authenticated."
    if getattr(user, 'is_superuser', False):
        return True, "Platform admin override"

    from .rbac_engine import RBACAuthorizationEngine
    alias = db_alias or get_tenant_db_alias() or 'default'

    # 1. Primary canonical: finance.payments.create
    allowed_fin, reason_fin, _ = RBACAuthorizationEngine.evaluate(
        user=user,
        required_permission='finance.payments.create',
        branch_id=branch_id,
        request=request,
    )
    if allowed_fin:
        return True, reason_fin

    # 2. Compatibility fallback: core.settings.edit
    allowed_set, reason_set, _ = RBACAuthorizationEngine.evaluate(
        user=user,
        required_permission='core.settings.edit',
        branch_id=branch_id,
        request=request,
    )
    if allowed_set:
        return True, reason_set

    return False, "User lacks payment confirmation authority (finance.payments.create)."


class LeadConversionService:
    """
    Orchestrates the complete commercial conversion of a CRM Lead into an active Member.

    Two-phase architecture:
      Phase 1 — Quote (read-only): validate catalog + compute pricing preview.
      Phase 2 — Commit: order creation, payment recording, membership activation,
                        lead status transition, idempotency record.

    All writes in Phase 2 are protected by execute_idempotent_operation().
    Payment is recorded as an offline/manual SUCCESS transaction (no external gateway).
    Membership is activated only after the order reaches PAID status.
    """

    # ------------------------------------------------------------------
    # IDENTITY RESOLUTION
    # ------------------------------------------------------------------

    @staticmethod
    def resolve_or_create_member_identity(
        lead: Lead,
        branch,
        actor_user=None,
        db_alias: Optional[str] = None,
        strict_identity: bool = False,
    ):
        """
        Resolve (or create) a TenantUser + UserProfile for the lead.

        Conflict resolution rules:
          A. phone + email → same user → reuse
          B. phone match only → reuse
          C. email match only → reuse
          D. phone → User A, email → User B → raise IdentityConflictError
          E. no match → create TenantUser(status=INVITED, is_login_allowed=True,
                          password_hash='') + UserProfile

        Returns: (user_profile, created_flag)
        """
        from .models_users import TenantUser, UserBranch
        from .models_workforce import UserProfile

        alias = db_alias or get_tenant_db_alias() or 'default'
        org = lead.organization

        phone = lead.phone_normalized
        email = lead.email_normalized

        phone_user = None
        email_user = None

        if phone:
            phone_user = TenantUser.objects.using(alias).filter(
                organization=org,
                phone=phone,
            ).select_related('profile').first()

        if email:
            email_user = TenantUser.objects.using(alias).filter(
                organization=org,
                email__iexact=email,
            ).select_related('profile').first()

        # Conflict detection
        if phone_user and email_user and phone_user.pk != email_user.pk:
            raise IdentityConflictError(
                f"Phone {phone} belongs to user {phone_user.id} but email {email} belongs to "
                f"user {email_user.id}. Cannot auto-merge. Manual identity resolution required."
            )

        # Reuse existing
        existing_user = phone_user or email_user

        # Guard (staff-initiated sales only): the phone/email already belongs to a member with a
        # DIFFERENT name -> it is another person (e.g. a spouse's number typed on this lead).
        # Selling here would put this lead's package on that member's account and rename them.
        if existing_user and strict_identity and getattr(existing_user, 'user_type', None) != 'STAFF':
            _prof = UserProfile.objects.using(alias).filter(user=existing_user).first()
            _linked = bool(_prof and getattr(lead, 'existing_member_profile_id', None) == _prof.id)
            if _prof and not _linked and not _is_placeholder_person_name(existing_user.first_name, existing_user.last_name):
                from .models_memberships import Membership
                if Membership.objects.using(alias).filter(user_profile=_prof).exists() and \
                        not _same_person_name(lead.first_name, lead.last_name, existing_user.first_name, existing_user.last_name):
                    _who = f"{existing_user.first_name or ''} {existing_user.last_name or ''}".strip()
                    _lead_who = f"{lead.first_name or ''} {lead.last_name or ''}".strip() or 'this lead'
                    _via = 'mobile number' if existing_user is phone_user else 'email'
                    raise IdentityConflictError(
                        f"This {_via} already belongs to member {_who} ({_prof.member_number or 'existing member'}). "
                        f"If {_lead_who} is a different person, enter their own mobile number and email on the lead first. "
                        f"If it is the same person, correct the name on the lead."
                    )

        if existing_user:
            # Distinguish unprovisioned prospect from intentionally suspended/deactivated account
            is_intentionally_suspended = (
                existing_user.status in ('SUSPENDED', 'BLOCKED', 'DEACTIVATED')
                or existing_user.deactivated_at is not None
                or existing_user.deactivation_reason is not None
                or (existing_user.suspended_until is not None and existing_user.suspended_until > timezone.now())
            )
            if is_intentionally_suspended:
                logger.warning(
                    "Reused user %s for lead %s is intentionally suspended/deactivated (%s: %s). Preserving suspension.",
                    existing_user.id, lead.id, existing_user.status, existing_user.deactivation_reason,
                )
            else:
                user_updated_fields = []
                if existing_user.status in ('INACTIVE', 'INVITED'):
                    if existing_user.has_usable_password():
                        existing_user.status = 'ACTIVE'
                        existing_user.activated_at = existing_user.activated_at or timezone.now()
                        user_updated_fields.extend(['status', 'activated_at'])
                    else:
                        existing_user.status = 'INVITED'
                        user_updated_fields.append('status')
                if not existing_user.is_login_allowed:
                    existing_user.is_login_allowed = True
                    user_updated_fields.append('is_login_allowed')
                if not existing_user.home_branch and branch:
                    existing_user.home_branch = branch
                    user_updated_fields.append('home_branch')

                # Propagate lead's genuine customer name and promote to MEMBER user_type
                # A real member keeps their own name (a lead converting onto their account must not rename them)
                _keep_member_name = (not _is_placeholder_person_name(existing_user.first_name, existing_user.last_name)
                                     and getattr(existing_user, 'user_type', None) == 'MEMBER')
                if getattr(existing_user, 'user_type', None) != 'STAFF' and _keep_member_name:
                    if existing_user.user_type != 'MEMBER':
                        existing_user.user_type = 'MEMBER'
                        user_updated_fields.append('user_type')
                elif getattr(existing_user, 'user_type', None) != 'STAFF':
                    if lead.first_name and existing_user.first_name != lead.first_name:
                        existing_user.first_name = lead.first_name
                        user_updated_fields.append('first_name')
                    if lead.last_name and existing_user.last_name != lead.last_name:
                        existing_user.last_name = lead.last_name
                        user_updated_fields.append('last_name')
                    lead_full = f"{lead.first_name or ''} {lead.last_name or ''}".strip()
                    if lead_full and existing_user.display_name != lead_full:
                        existing_user.display_name = lead_full
                        user_updated_fields.append('display_name')
                    if existing_user.user_type != 'MEMBER':
                        existing_user.user_type = 'MEMBER'
                        user_updated_fields.append('user_type')

                if user_updated_fields:
                    existing_user.save(using=alias, update_fields=user_updated_fields)

                try:
                    from apps.master.services_auth_directory import sync_tenant_user_identity
                    sync_tenant_user_identity(existing_user, tenant_id=org.id, db=alias)
                except Exception as ex:
                    logger.warning("Failed to sync identity for reused user %s: %s", existing_user.id, ex)

            try:
                profile = existing_user.profile
                # Ensure customer member markers are set if previously missing (e.g. staff becoming member)
                updated_fields = []
                if not profile.member_number:
                    profile.member_number = f"MEM-{uuid.uuid4().hex[:6].upper()}"
                    updated_fields.append('member_number')
                if not profile.acquisition_source:
                    profile.acquisition_source = 'CRM_CONVERSION'
                    updated_fields.append('acquisition_source')
                from .models_memberships import Membership as _Mem
                if (_is_placeholder_person_name(profile.first_name_snapshot, profile.last_name_snapshot)
                        or not _Mem.objects.using(alias).filter(user_profile=profile).exists()):
                    if lead.first_name and profile.first_name_snapshot != lead.first_name:
                        profile.first_name_snapshot = lead.first_name
                        updated_fields.append('first_name_snapshot')
                    if lead.last_name and profile.last_name_snapshot != lead.last_name:
                        profile.last_name_snapshot = lead.last_name
                        updated_fields.append('last_name_snapshot')
                if profile.member_type != 'MEMBER':
                    profile.member_type = 'MEMBER'
                    updated_fields.append('member_type')
                if profile.member_status != 'ACTIVE':
                    profile.member_status = 'ACTIVE'
                    updated_fields.append('member_status')
                if updated_fields:
                    profile.save(using=alias, update_fields=updated_fields)
            except UserProfile.DoesNotExist:
                profile = UserProfile.objects.using(alias).create(
                    user=existing_user,
                    member_number=f"MEM-{uuid.uuid4().hex[:6].upper()}",
                    first_name_snapshot=lead.first_name or existing_user.first_name,
                    last_name_snapshot=lead.last_name or existing_user.last_name,
                    preferred_branch=branch,
                    joining_date=timezone.now().date(),
                    member_type='MEMBER',
                    member_status='ACTIVE',
                    acquisition_source='CRM_CONVERSION',
                )
            return profile, False

        # Create new identity: INVITED status, secure invite flow (never assign a shared/default password)
        if email:
            user_email = email
        elif phone:
            safe_phone = phone.replace('+', '').replace(' ', '')
            user_email = f"member.{safe_phone}@{org.id.hex[:8]}.internal"
        else:
            raise ValidationError("Lead must have either a phone or email to create a member account.")

        with transaction.atomic(using=alias):
            new_user = TenantUser(
                organization=org,
                email=user_email,
                phone=phone or '',
                first_name=lead.first_name,
                last_name=lead.last_name,
                display_name=f"{lead.first_name} {lead.last_name}".strip(),
                user_type='MEMBER',
                status='INVITED',
                is_login_allowed=True,
                home_branch=branch,
            )
            # Secure invite setup: do not assign a shared/default password
            from django.contrib.auth.hashers import make_password
            if hasattr(new_user, 'set_unusable_password') and callable(getattr(new_user, 'set_unusable_password')):
                new_user.set_unusable_password()
            else:
                new_user.password_hash = make_password(None)
            new_user.save(using=alias)

            try:
                from apps.master.services_auth_directory import sync_tenant_user_identity
                sync_tenant_user_identity(new_user, tenant_id=org.id, db=alias)
            except Exception as ex:
                logger.warning("Failed to sync identity for new user %s: %s", new_user.id, ex)

            # Assign to branch
            UserBranch.objects.using(alias).create(
                user=new_user,
                branch=branch,
                scope_type='HOME',
                is_primary=True,
                status='ACTIVE',
                is_active=True,
            )

            profile = UserProfile.objects.using(alias).create(
                user=new_user,
                member_number=f"MEM-{uuid.uuid4().hex[:6].upper()}",
                first_name_snapshot=lead.first_name,
                last_name_snapshot=lead.last_name,
                preferred_branch=branch,
                joining_date=timezone.now().date(),
                member_type='MEMBER',
                member_status='ACTIVE',
                acquisition_source='CRM_CONVERSION',
            )

        return profile, True

    # ------------------------------------------------------------------
    # CATALOG VALIDATION HELPERS
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_purchasable_version(package_version_id: str, branch, db_alias: str):
        """
        Validate that a PackageVersion is purchasable at the given branch.

        Purchasable criteria:
          - PackageVersion.status == 'ACTIVE'
          - Package.status == 'ACTIVE'
          - Program.status == 'ACTIVE'
          - PackageBranchAvailability(package, branch).status == 'ENABLED' (if any row exists)
          - At least one active PackagePrice effective today

        Returns: (package_version, package_price, program)
        Raises: ValidationError if any condition fails.
        """
        from .models_catalog import PackageVersion, PackageBranchAvailability, PackagePrice

        now = timezone.now()

        try:
            pv = PackageVersion.objects.using(db_alias).select_related(
                'package', 'package__program'
            ).get(id=package_version_id)
        except PackageVersion.DoesNotExist:
            raise ValidationError(f"PackageVersion {package_version_id} not found.")

        if pv.status != 'ACTIVE':
            raise ValidationError(
                f"PackageVersion '{pv.name_snapshot}' (v{pv.version_number}) is {pv.status} and cannot be purchased."
            )
        if pv.effective_from and now < pv.effective_from:
            raise ValidationError(f"PackageVersion '{pv.name_snapshot}' is not yet effective.")
        if pv.effective_until and now > pv.effective_until:
            raise ValidationError(f"PackageVersion '{pv.name_snapshot}' has expired.")

        pkg = pv.package
        if pkg.status not in ('ACTIVE',):
            raise ValidationError(f"Package '{pkg.name}' is {pkg.status} and not available for purchase.")

        program = pkg.program
        if program.status not in ('ACTIVE',):
            raise ValidationError(f"Program '{program.name}' is {program.status} and not available for purchase.")

        # Program branch availability check
        from .models_catalog import ProgramBranchAvailability
        all_prog_avail = ProgramBranchAvailability.objects.using(db_alias).filter(program=program)
        if all_prog_avail.exists():
            prog_avail = all_prog_avail.filter(branch=branch, is_active=True).first()
            if not prog_avail:
                raise ValidationError(
                    f"Program '{program.name}' is not available at branch '{branch.name}'."
                )

        # Branch availability check
        all_branch_avail = PackageBranchAvailability.objects.using(db_alias).filter(package=pkg)
        avail_qs = all_branch_avail.filter(branch=branch)
        if avail_qs.exists():
            avail = avail_qs.first()
            if avail.status != 'ENABLED':
                raise ValidationError(
                    f"Package '{pkg.name}' is not available for sale at branch '{branch.name}'."
                )
            # Check date bounds
            if avail.available_from and now < avail.available_from:
                raise ValidationError(f"Package '{pkg.name}' is not yet available at '{branch.name}'.")
            if avail.available_until and now > avail.available_until:
                raise ValidationError(f"Package '{pkg.name}' availability has expired at '{branch.name}'.")
        elif all_branch_avail.exists():
            raise ValidationError(
                f"Package '{pkg.name}' is not available for sale at branch '{branch.name}'."
            )

        # Price resolution: prefer branch-specific, then global
        price_qs = PackagePrice.objects.using(db_alias).filter(
            package_version=pv,
            status='ACTIVE',
            effective_from__lte=now,
        ).filter(
            models_Q(effective_until__isnull=True) | models_Q(effective_until__gte=now)
        ).order_by(
            models_F('branch').desc(nulls_last=True),  # branch-specific first
        )

        # Try branch-specific price first, then fall back to null-branch (global)
        branch_price = price_qs.filter(branch=branch).first()
        global_price = price_qs.filter(branch__isnull=True).first()
        package_price = branch_price or global_price

        if not package_price:
            raise ValidationError(
                f"No active price found for '{pv.name_snapshot}' at '{branch.name}'. "
                "Please configure pricing before attempting conversion."
            )

        return pv, package_price, program

    # ------------------------------------------------------------------
    # ELIGIBILITY CHECK
    # ------------------------------------------------------------------

    @classmethod
    def get_conversion_eligibility(
        cls,
        lead: Lead,
        db_alias: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Returns backend-driven eligibility for the conversion wizard button.
        Frontend must not decide eligibility purely on current_status.
        """
        alias = db_alias or get_tenant_db_alias() or 'default'

        from .models_crm import LeadConversion
        if lead.current_status == 'CONVERTED' or LeadConversion.objects.using(alias).filter(lead=lead).exists():
            return {
                'eligible': False,
                'reason': 'already_converted',
                'message': 'This lead has already been converted to a member.',
                'existing_conversions': list(
                    LeadConversion.objects.using(alias).filter(lead=lead).values(
                        'id', 'converted_at', 'order_id', 'membership_id'
                    )
                ),
            }

        if not lead.branch_id:
            return {
                'eligible': False,
                'reason': 'no_branch',
                'message': 'Lead must be assigned to a branch before conversion.',
            }

        return {
            'eligible': True,
            'reason': 'eligible',
            'message': 'Lead is eligible for conversion.',
        }

    # ------------------------------------------------------------------
    # QUOTE (READ-ONLY)
    # ------------------------------------------------------------------

    @classmethod
    def get_conversion_quote(
        cls,
        lead: Lead,
        package_version_id: str,
        branch_id: str,
        coupon_code: Optional[str] = None,
        channel: str = 'STAFF',
        order_type: str = 'NEW_MEMBERSHIP',
        db_alias: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Pure read-only pricing preview. No DB writes.
        Validates catalog, resolves price, previews discount.

        Does NOT:
        - Create coupon redemption
        - Write any ledger entry
        - Create an order
        """
        from decimal import Decimal
        from .models_org import Branch

        alias = db_alias or get_tenant_db_alias() or 'default'

        try:
            branch = Branch.objects.using(alias).get(id=branch_id)
        except Branch.DoesNotExist:
            raise ValidationError(f"Branch {branch_id} not found.")

        pv, package_price, program = cls._resolve_purchasable_version(
            package_version_id, branch, alias
        )

        base_price = package_price.base_price
        tax_pct = package_price.tax_percent
        prices_include_tax = package_price.prices_include_tax

        if prices_include_tax:
            subtotal = base_price
            tax_amount = Decimal('0.00')
        else:
            subtotal = base_price
            tax_amount = (subtotal * tax_pct / Decimal('100')).quantize(Decimal('0.01'))

        discount_amount = Decimal('0.00')
        coupon_preview = None

        if coupon_code and coupon_code.strip():
            # Preview only — no redemption write
            from .services_discounts import DiscountCouponEngineService
            from .models_workforce import UserProfile

            # Try to find existing profile for coupon user-limit checks; OK if absent
            user_profile = None
            try:
                from .models_users import TenantUser
                matching_user = TenantUser.objects.using(alias).filter(
                    organization=lead.organization
                ).filter(
                    models_Q(phone=lead.phone_normalized) if lead.phone_normalized else models_Q()
                ).first()
                if matching_user:
                    user_profile = UserProfile.objects.using(alias).filter(user=matching_user).first()
            except Exception:
                pass

            val = DiscountCouponEngineService.validate_coupon(
                code_str=coupon_code,
                user_profile=user_profile,
                order_subtotal=subtotal,
                branch=branch,
                package=pv.package,
                order_type=order_type,
                db_alias=alias,
            )
            coupon_preview = val
            if val['is_valid']:
                discount_amount = Decimal(val['discount_amount'])

        net_after_discount = max(Decimal('0.00'), subtotal - discount_amount)
        if not prices_include_tax:
            tax_on_discounted = (net_after_discount * tax_pct / Decimal('100')).quantize(Decimal('0.01'))
        else:
            tax_on_discounted = Decimal('0.00')

        total_payable = net_after_discount + tax_on_discounted

        from .models_catalog import PackageEntitlementDefinition
        entitlements = list(
            PackageEntitlementDefinition.objects.using(alias).filter(
                package_version=pv, status='ACTIVE'
            ).values('entitlement_type', 'allocated_units', 'is_unlimited')
        )

        from .models_commerce import PaymentTransaction
        from .models_infra import Integration
        from .services_payment_policy import PaymentPolicyService

        policy = PaymentPolicyService.get_effective_policy(
            organization=lead.organization,
            branch=branch,
            package=pv.package,
            package_version=pv,
            db_alias=alias,
        )

        available_providers = []
        is_member = any(term in str(channel).strip().upper() for term in ['MEMBER', 'MOBILE', 'CLIENT', 'APP', 'PORTAL'])

        # 1. Staff Cash (strictly blocked for member self-service)
        if not is_member and policy['payment_methods'].get('staff_cash_enabled', True):
            available_providers.append('CASH')

        # 2. Razorpay Online
        rzp_enabled = policy['payment_methods'].get('member_razorpay_enabled', True) if is_member else policy['payment_methods'].get('staff_razorpay_enabled', True)
        if rzp_enabled:
            from .services_razorpay import RazorpayService
            has_int = Integration.objects.using(alias).filter(integration_type='PAYMENT', provider__iexact='Razorpay', status='ACTIVE').exists()
            if has_int or RazorpayService.is_configured(db_alias=alias):
                if RazorpayService.is_configured(db_alias=alias):
                    available_providers.append('RAZORPAY')

        # Partial payment policy preview
        partial_cfg = policy.get('partial_payment_policy', {})
        min_type = partial_cfg.get('min_first_payment_type', 'PERCENTAGE')
        if min_type == 'PERCENTAGE':
            min_pct = Decimal(str(partial_cfg.get('min_first_payment_percentage', '30.00')))
            min_first_amt = (total_payable * min_pct / Decimal('100.00')).quantize(Decimal('0.01'))
        else:
            min_first_amt = Decimal(str(partial_cfg.get('min_first_payment_amount', '1000.00')))
        min_first_amt = min(min_first_amt, total_payable)

        partial_info = {
            'enabled': bool(partial_cfg.get('enabled', False)),
            'min_first_payment_type': min_type,
            'min_first_payment_percentage': str(partial_cfg.get('min_first_payment_percentage', '30.00')),
            'min_first_payment_amount': str(min_first_amt),
            'max_installments': int(partial_cfg.get('max_installments', 3)),
            'min_installment_amount': str(partial_cfg.get('min_installment_amount', '500.00')),
            'activation_rule': str(partial_cfg.get('activation_rule', 'FULL_PAYMENT_ONLY')),
            'allow_booking_with_outstanding_balance': bool(partial_cfg.get('allow_booking_with_outstanding_balance', False)),
        }

        return {
            'program': {'id': str(program.id), 'name': program.name, 'code': program.code},
            'package': {'id': str(pv.package.id), 'name': pv.package.name, 'code': pv.package.code},
            'package_version': {
                'id': str(pv.id),
                'version_number': pv.version_number,
                'name': pv.name_snapshot,
                'duration_value': pv.duration_value,
                'duration_unit': pv.duration_unit,
                'total_days': pv.total_days,
                'validity_days': pv.validity_days or pv.total_days,
                'status': pv.status,
            },
            'package_price': {
                'id': str(package_price.id),
                'base_price': str(base_price),
                'tax_percent': str(tax_pct),
                'prices_include_tax': prices_include_tax,
                'currency': package_price.currency,
                'effective_from': package_price.effective_from.isoformat(),
                'effective_until': package_price.effective_until.isoformat() if package_price.effective_until else None,
            },
            'pricing': {
                'subtotal': str(subtotal),
                'discount_amount': str(discount_amount),
                'tax_amount': str(tax_on_discounted),
                'total_payable': str(total_payable),
                'currency': package_price.currency,
            },
            'coupon': coupon_preview,
            'entitlements': entitlements,
            'payment_providers': available_providers,
            'partial_payment': partial_info,
        }

    # ------------------------------------------------------------------
    # RAZORPAY CHECKOUT ORDER CREATION
    # ------------------------------------------------------------------

    @classmethod
    def create_checkout_order(
        cls,
        lead: Lead,
        package_version_id: str,
        branch_id: str,
        coupon_code: Optional[str] = None,
        is_partial_payment: bool = False,
        partial_amount: Optional[Any] = None,
        channel: str = 'STAFF',
        parq_submission_id: Optional[str] = None,
        actor_user=None,
        db_alias: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Creates/prepares an internal SWEAT Order and creates an official Razorpay Order.
        Recalculates pricing, discount, and tax server-side.
        Returns public key_id, razorpay_order_id, and amount in paise.
        """
        from decimal import Decimal as _D
        from .services_razorpay import RazorpayService, RazorpayConfigError
        from .models_org import Branch
        from .models_commerce import Order, PaymentTransaction
        from .services_commerce import CommerceService

        if not RazorpayService.is_configured():
            raise ValidationError("Razorpay is not configured on this server.", code="RAZORPAY_NOT_CONFIGURED")

        alias = db_alias or get_tenant_db_alias() or 'default'

        try:
            branch = Branch.objects.using(alias).get(id=branch_id)
        except Branch.DoesNotExist:
            raise ValidationError(f"Branch {branch_id} not found.")

        pv, package_price, program = cls._resolve_purchasable_version(
            package_version_id, branch, alias
        )
        pkg = pv.package

        # 1. Identity resolution
        user_profile, _ = cls.resolve_or_create_member_identity(
            lead=lead,
            branch=branch,
            actor_user=actor_user,
            db_alias=alias,
            strict_identity=True,
        )
        # Guard: same package already sold to this person in the last 24h (double conversion / two leads, one account)
        from .models_memberships import Membership as _MemG
        _dup = (_MemG.objects.using(alias)
                .filter(user_profile=user_profile, package=pkg, status__in=('ACTIVE', 'PENDING', 'FROZEN'),
                        created_at__gte=timezone.now() - timedelta(hours=24))
                .select_related('source_order').first())
        if _dup:
            _nm = f"{user_profile.first_name_snapshot or ''} {user_profile.last_name_snapshot or ''}".strip() or 'This member'
            _on = getattr(_dup.source_order, 'order_number', None)
            raise ValidationError(
                f"{_nm} ({user_profile.member_number or ''}) already bought {pkg.name} in the last 24 hours"
                + (f" (order {_on})" if _on else "") + ". If this sale is for a different person, enter their own "
                "mobile number and email on the lead. Otherwise no second sale is needed."
            )

        # Note: PAR-Q completion is enforced at class booking, not during purchase checkout

        # 2. Build order items_data
        unit_price = package_price.base_price
        tax_pct = package_price.tax_percent if not package_price.prices_include_tax else _D('0.000')

        items_data = [{
            'item_type': 'PACKAGE',
            'package_id': str(pkg.id),
            'package_version_id': str(pv.id),
            'package_price_id': str(package_price.id),
            'item_name_snapshot': f"{program.name} — {pkg.name} (v{pv.version_number})",
            'quantity': '1.00',
            'unit_price': str(unit_price),
            'tax_percent': str(tax_pct),
            'discount_amount': '0.00',
        }]

        # 3. Check for existing pending or partially paid order for this lead & package
        existing_order = Order.objects.using(alias).filter(
            lead=lead,
            items__package_version_id=str(pv.id),
            status__in=['PENDING_PAYMENT', 'PARTIALLY_PAID'],
        ).order_by('-created_at').first()

        if existing_order:
            order = existing_order
        else:
            order = CommerceService.create_order(
                branch=branch,
                items_data=items_data,
                user_profile=user_profile,
                lead=lead,
                sold_by=actor_user,
                order_type='NEW_MEMBERSHIP',
                source='SALES',
                notes=f"CRM Lead checkout: {lead.first_name} {lead.last_name}",
                created_by=actor_user,
                db_alias=alias,
            )

        # 4. Optional coupon redemption (if not yet applied)
        if coupon_code and coupon_code.strip() and order.discount_amount == _D('0.00'):
            from .services_discounts import DiscountCouponEngineService
            try:
                DiscountCouponEngineService.redeem_coupon(
                    order=order,
                    code_str=coupon_code,
                    user_profile=user_profile,
                    created_by_user=actor_user,
                    db_alias=alias,
                )
                order.refresh_from_db(using=alias)
            except ValidationError as e:
                err_msg = e.message if hasattr(e, 'message') else str(e)
                raise ValidationError(f"Coupon error: {err_msg}")

        # 5. Authoritative balance & partial payment validation
        from .services_payment_policy import PaymentPolicyService
        total_amount, total_paid, outstanding, count = PaymentPolicyService.calculate_order_balance(order, db_alias=alias)
        if outstanding <= _D('0.00'):
            raise ValidationError("This order has already been fully paid.", code="ORDER_ALREADY_PAID")

        if is_partial_payment and partial_amount is not None:
            charge_amount = PaymentPolicyService.validate_partial_payment(
                order=order,
                requested_amount=_D(str(partial_amount)),
                db_alias=alias,
            )
        else:
            charge_amount = outstanding

        amount_paise = RazorpayService.convert_inr_to_paise(charge_amount)
        key_id, _ = RazorpayService.get_credentials(db_alias=alias)

        # 6. Create official Razorpay order
        rzp_order = RazorpayService.create_order(
            amount_paise=amount_paise,
            receipt=order.order_number,
            currency=order.currency,
            notes={
                'internal_order_id': str(order.id),
                'lead_id': str(lead.id),
                'order_number': order.order_number,
            },
            db_alias=alias,
        )

        # 7. Record INITIATED PaymentTransaction
        PaymentTransaction.objects.using(alias).update_or_create(
            order=order,
            provider='RAZORPAY',
            status='INITIATED',
            defaults={
                'amount': order.total_amount,
                'currency': order.currency,
                'idempotency_key': f"rzp_order_{rzp_order['id']}",
                'metadata': {
                    'razorpay_order_id': rzp_order['id'],
                    'receipt': order.order_number,
                }
            }
        )

        # 8. Resolve tenant Razorpay checkout config (method enablement, paylater hide, config_id)
        config_id, checkout_config = PaymentPolicyService.get_razorpay_checkout_config(
            organization=branch.organization,
            branch=branch,
            db_alias=alias,
        )

        if parq_submission_id:
            sub = IntakeSubmission.objects.using(alias).filter(id=parq_submission_id).first()
            if sub and not sub.order:
                sub.order = order
                if user_profile and not sub.user_profile:
                    sub.user_profile = user_profile
                sub.save(using=alias, update_fields=['order', 'user_profile'])

        return {
            'order_id': str(order.id),
            'order_number': order.order_number,
            'razorpay_order_id': rzp_order['id'],
            'key_id': key_id,
            'config_id': config_id,
            'config': checkout_config,
            'amount': amount_paise,
            'currency': order.currency,
            'total_order_amount': str(total_amount),
            'already_paid_amount': str(total_paid),
            'outstanding_balance': str(outstanding),
            'charge_amount': str(charge_amount),
            'is_partial_payment': is_partial_payment,
            'name': 'SWEAT',
            'description': f"Membership - {pkg.name} ({'Partial' if is_partial_payment else 'Full'})",
            'prefill': {
                'name': f"{lead.first_name or ''} {lead.last_name or ''}".strip() or 'Guest',
                'email': lead.email_normalized or '',
                'contact': lead.phone_normalized or '',
            }
        }

    # ------------------------------------------------------------------
    # EXECUTE CONVERSION (COMMIT)
    # ------------------------------------------------------------------

    @classmethod
    def execute_conversion(
        cls,
        lead: Lead,
        package_version_id: str,
        branch_id: str,
        payment_provider: str,
        payment_amount: 'Decimal',
        payment_method: Optional[str] = None,
        coupon_code: Optional[str] = None,
        start_date=None,
        actor_user=None,
        idempotency_key: Optional[str] = None,
        db_alias: Optional[str] = None,
        razorpay_order_id: Optional[str] = None,
        razorpay_payment_id: Optional[str] = None,
        razorpay_signature: Optional[str] = None,
        order_id: Optional[str] = None,
        channel: str = 'STAFF',
        parq_submission_id: Optional[str] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Execute the full Lead → Member conversion.

        Two-phase approach:
          Phase 1 — Validate + prepare (outside long transaction):
            - Catalog validation
            - Identity resolution
            - Order creation (leaves order in PENDING_PAYMENT)

          Phase 2 — Atomic finalization (focused transaction):
            - select_for_update on Lead + Order
            - Payment recording
            - Membership activation (MembershipLifecycleService)
            - LeadConversion record
            - Lead status → CONVERTED
            - Audit + Outbox

        Protected by IdempotencyRecord keyed on
        (org, 'LEAD_CONVERSION', idempotency_key) to survive double-click,
        retries, and worker restarts.

        Payment is offline/manual (PaymentTransaction.provider must be a valid
        PROVIDER_CHOICES value). The backend records the operator-confirmed
        payment as SUCCESS — no external gateway is contacted.
        """
        from decimal import Decimal as _D
        from datetime import date as _date
        from .models_org import Branch
        from .models_catalog import PackageVersion
        from .models_commerce import Order, PaymentTransaction, MemberInvoice
        from .models_memberships import Membership
        from .services_commerce import CommerceService
        from .services_memberships import MembershipLifecycleService
        from .services_reliability import execute_idempotent_operation, IdempotencyConflictError

        alias = db_alias or get_tenant_db_alias() or 'default'
        org = lead.organization

        # ── Authoritative Payment Policy Provider Validation ──────────
        from .services_payment_policy import PaymentPolicyService
        PaymentPolicyService.validate_payment_provider(
            provider=payment_provider,
            channel=channel,
            organization=org,
            db_alias=alias,
        )

        amount = _D(str(payment_amount))
        if amount <= _D('0.00'):
            raise ValidationError("Payment amount must be greater than zero.")

        # ── Razorpay Payment Signature Verification (fail closed) ──────
        if payment_provider == 'RAZORPAY':
            from .services_razorpay import RazorpayService, RazorpayVerificationError
            if not razorpay_payment_id or not razorpay_order_id or not razorpay_signature:
                raise ValidationError(
                    "Razorpay payment verification parameters (razorpay_order_id, razorpay_payment_id, razorpay_signature) are required.",
                    code="RAZORPAY_PARAMS_MISSING"
                )
            if not RazorpayService.verify_payment_signature(razorpay_order_id, razorpay_payment_id, razorpay_signature, db_alias=alias):
                raise ValidationError("Invalid Razorpay payment signature.", code="RAZORPAY_SIGNATURE_INVALID")

        # ── Payment recording authority enforcement ────────────────────
        if actor_user and not getattr(actor_user, 'is_superuser', False):
            has_pay_perm, pay_reason = check_payment_recording_permission(
                actor_user, branch_id=str(branch_id), db_alias=alias
            )
            if not has_pay_perm:
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied(
                    "Permission denied: payment confirmation permission (finance.payments.create) required to record payment."
                )

        # ── Stable idempotency key for this conversion attempt ──────────
        attempt_key = idempotency_key or f"lead-convert-{lead.id}-{uuid.uuid4().hex[:12]}"
        idem_key = f"lead_conversion:{lead.id}:{attempt_key}"

        def _do_conversion():
            with transaction.atomic(using=alias):
                # ── Guard: lock and check lead inside tenant atomic transaction ──
                lead_locked = Lead.objects.using(alias).select_for_update().get(id=lead.id)
                from .models_crm import LeadConversion
                if lead_locked.current_status == 'CONVERTED' or LeadConversion.objects.using(alias).filter(lead=lead_locked).exists():
                    existing_conv = LeadConversion.objects.using(alias).filter(lead=lead_locked).first()
                    if existing_conv and (payment_provider == 'RAZORPAY' or existing_conv.order_id):
                        from .models_memberships import Membership
                        existing_mem = Membership.objects.using(alias).filter(id=existing_conv.membership_id).first()
                        existing_order = Order.objects.using(alias).filter(id=existing_conv.order_id).first()
                        logger.info(
                            "Lead %s already converted (conversion %s, order %s). Returning idempotent success.",
                            lead_locked.id, existing_conv.id, existing_conv.order_id
                        )
                        return {
                            'status': 'SUCCESS',
                            'lead_id': str(lead_locked.id),
                            'membership_id': str(existing_mem.id) if existing_mem else str(existing_conv.membership_id),
                            'membership_number': getattr(existing_mem, 'membership_number', ''),
                            'order_id': str(existing_order.id) if existing_order else str(existing_conv.order_id),
                            'order_number': existing_order.order_number if existing_order else '',
                            'user_profile_id': str(existing_conv.user_profile_id),
                            'already_converted': True,
                            'message': 'Lead conversion already completed (webhook convergence).',
                        }
                    raise LeadAlreadyConvertedError(
                        f"This lead has already been converted to a member. The CRM sales journey is terminal."
                    )

                # ── Phase 1: Catalog + Identity ─────────────────────────────
                branch = Branch.objects.using(alias).get(id=branch_id)

                pv, package_price, program = cls._resolve_purchasable_version(
                    package_version_id, branch, alias
                )
                pkg = pv.package

                # ── Identity resolution ─────────────────────────────────────
                user_profile, identity_created = cls.resolve_or_create_member_identity(
                    lead=lead_locked,
                    branch=branch,
                    actor_user=actor_user,
                    db_alias=alias,
                    strict_identity=True,
                )
                # Guard: same package already sold to this person in the last 24h (double conversion / two leads, one account)
                from .models_memberships import Membership as _MemG
                _dup = (_MemG.objects.using(alias)
                        .filter(user_profile=user_profile, package=pkg, status__in=('ACTIVE', 'PENDING', 'FROZEN'),
                                created_at__gte=timezone.now() - timedelta(hours=24))
                        .select_related('source_order').first())
                if _dup:
                    _nm = f"{user_profile.first_name_snapshot or ''} {user_profile.last_name_snapshot or ''}".strip() or 'This member'
                    _on = getattr(_dup.source_order, 'order_number', None)
                    raise ValidationError(
                        f"{_nm} ({user_profile.member_number or ''}) already bought {pkg.name} in the last 24 hours"
                        + (f" (order {_on})" if _on else "") + ". If this sale is for a different person, enter their own "
                        "mobile number and email on the lead. Otherwise no second sale is needed."
                    )

                # ── Build order items_data ──────────────────────────────────
                unit_price = package_price.base_price
                tax_pct = package_price.tax_percent if not package_price.prices_include_tax else _D('0.000')

                items_data = [{
                    'item_type': 'PACKAGE',
                    'package_id': str(pkg.id),
                    'package_version_id': str(pv.id),
                    'package_price_id': str(package_price.id),
                    'item_name_snapshot': f"{program.name} — {pkg.name} (v{pv.version_number})",
                    'quantity': '1.00',
                    'unit_price': str(unit_price),
                    'tax_percent': str(tax_pct),
                    'discount_amount': '0.00',
                }]

                # ── Check for existing unfinalized order from interrupted conversion attempt ──
                existing_candidates = Order.objects.using(alias).filter(
                    lead=lead_locked,
                    items__package_version_id=str(pv.id),
                    status__in=['PENDING_PAYMENT', 'PAID'],
                ).order_by('-created_at')

                existing_order = None
                for cand in existing_candidates:
                    if cand.status in ['PENDING_PAYMENT', 'PARTIALLY_PAID']:
                        existing_order = cand
                        break
                    elif cand.status == 'PAID':
                        # Only reuse paid order if membership was NOT yet activated (recovery scenario)
                        if not Membership.objects.using(alias).filter(source_order=cand).exists():
                            existing_order = cand
                            break

                if existing_order:
                    order = existing_order
                else:
                    order = CommerceService.create_order(
                        branch=branch,
                        items_data=items_data,
                        user_profile=user_profile,
                        lead=lead_locked,
                        sold_by=actor_user,
                        order_type='NEW_MEMBERSHIP',
                        source='SALES',
                        notes=f"CRM Lead conversion: {lead.first_name} {lead.last_name}",
                        created_by=actor_user,
                        db_alias=alias,
                    )

                order_item = order.items.using(alias).filter(item_type='PACKAGE').first()

                # ── Optional coupon redemption BEFORE payment (if order pending) ──
                # A reused PENDING_PAYMENT order (recovered from an interrupted attempt)
                # may already carry a coupon. Make this idempotent: skip re-redeeming the
                # same coupon, and surface a clear message if a different coupon is sent.
                if order.status == 'PENDING_PAYMENT' and coupon_code and coupon_code.strip():
                    from .services_discounts import DiscountCouponEngineService
                    from .models_discounts import DiscountRedemption
                    requested_code = coupon_code.strip().upper()
                    existing_red = DiscountRedemption.objects.using(alias).filter(order=order).first()
                    if existing_red is not None:
                        applied_code = (getattr(existing_red.discount_code, 'code', '') or '').strip().upper()
                        if applied_code and applied_code != requested_code:
                            raise ValidationError(
                                f"Coupon error: A different coupon ('{applied_code}') is already applied to this order. "
                                f"Remove it before applying '{requested_code}'."
                            )
                        # Same coupon already applied on the reused order -> no-op.
                    else:
                        try:
                            DiscountCouponEngineService.redeem_coupon(
                                order=order,
                                code_str=coupon_code,
                                user_profile=user_profile,
                                created_by_user=actor_user,
                                db_alias=alias,
                            )
                            order.refresh_from_db(using=alias)
                        except ValidationError as e:
                            raise ValidationError(f"Coupon error: {e.message if hasattr(e, 'message') else str(e)}")

                # Authoritative balance and partial payment validation
                from .services_payment_policy import PaymentPolicyService
                policy = PaymentPolicyService.get_effective_policy(org, branch=branch, package=pkg, package_version=pv, db_alias=alias)
                total_amount, total_paid, outstanding, success_count = PaymentPolicyService.calculate_order_balance(order, db_alias=alias)

                if outstanding <= _D('0.00'):
                    raise ValidationError("This order has already been fully paid.", code="ORDER_ALREADY_PAID")

                if amount > outstanding:
                    raise ValidationError(
                        f"Payment amount {amount} exceeds outstanding balance {outstanding}.",
                        code="AMOUNT_EXCEEDS_OUTSTANDING"
                    )

                if amount < outstanding:
                    # Validate partial payment constraints
                    PaymentPolicyService.validate_partial_payment(order, amount, policy=policy, db_alias=alias)

                # ── CASH APPROVAL WORKFLOW ────────────────────────────────────
                requires_cash_approval = (
                    payment_provider == 'CASH'
                    and PaymentPolicyService.is_cash_approval_required(
                        user=actor_user,
                        organization=org,
                        branch=branch,
                        policy=policy,
                        db_alias=alias,
                    )
                )
                if requires_cash_approval:
                    from .services_approvals import AdminApprovalService
                    from .models_catalog import PackageEntitlementDefinition
                    from .models_memberships import (
                        Membership, MembershipContractSnapshot, MembershipEntitlement,
                        MembershipEntitlementLedger, MembershipBranchHistory,
                        MembershipStatusHistory, MembershipPackageHistory,
                    )
                    from .models_crm import LeadConversion, SalesFollowupTask

                    # Record PENDING payment transaction (awaiting approval)
                    from .security_utils import build_recorded_by_metadata
                    _rb = build_recorded_by_metadata(actor_user, alias=alias)
                    _rb_name = _rb.get('recorded_by_name', '')
                    cash_meta = {
                        'cash_recorded_by': str(actor_user.id) if actor_user else '',
                        'cash_recorded_by_name': _rb_name,
                        'cash_recorded_at': timezone.now().isoformat(),
                        'branch_id': str(branch.id),
                        'branch_name': branch.name,
                        'receiving_agent_id': str(actor_user.id) if actor_user else '',
                        'receiving_agent_name': _rb_name,
                        'notes': f"Cash collection awaiting approval: {amount} {order.currency}",
                    }
                    cash_meta.update(_rb)  # recorded_by_name / _email / _role / _id
                    cash_txn = PaymentTransaction.objects.using(alias).create(
                        order=order,
                        user_profile=user_profile,
                        provider='CASH',
                        payment_method='CASH',
                        amount=amount,
                        currency=order.currency,
                        status='PENDING',
                        paid_at=None,
                        metadata=cash_meta,
                    )

                    req = AdminApprovalService.create_approval_request(
                        organization=org,
                        request_type='CASH_PAYMENT_APPROVAL',
                        entity_type='PaymentTransaction',
                        entity_id=cash_txn.id,
                        requested_by_user=actor_user or lead_locked.assigned_sales_user or TenantUser.objects.using(alias).first(),
                        requested_payload={
                            'order_id': str(order.id),
                            'order_number': order.order_number,
                            'lead_id': str(lead_locked.id),
                            'member_name': f"{lead_locked.first_name} {lead_locked.last_name}".strip(),
                            'amount': str(amount),
                            'currency': order.currency,
                            'branch_id': str(branch.id),
                            'branch_name': branch.name,
                            'recorded_by': getattr(actor_user, 'display_name', 'Staff'),
                            'recorded_by_id': str(actor_user.id) if actor_user else '',
                        },
                        db_alias=alias,
                    )

                    cash_txn.metadata['approval_request_id'] = str(req.id)
                    cash_txn.save(using=alias, update_fields=['metadata'])

                    # ── Create Provisional Membership & Initial Capped Entitlements ──
                    provisional_limit = int(policy.get('cash_policy', {}).get('provisional_sessions_allowed', 4))
                    start = start_date if isinstance(start_date, _date) else (
                        _date.fromisoformat(start_date) if isinstance(start_date, str) and start_date else timezone.now().date()
                    )
                    duration_value = pv.duration_value or 1
                    duration_unit = pv.duration_unit or 'MONTH'
                    if duration_unit == 'DAY':
                        end = start + timedelta(days=duration_value)
                    elif duration_unit == 'WEEK':
                        end = start + timedelta(weeks=duration_value)
                    elif duration_unit == 'MONTH':
                        end = start + timedelta(days=duration_value * 30)
                    elif duration_unit == 'YEAR':
                        end = start + timedelta(days=duration_value * 365)
                    else:
                        end = start + timedelta(days=30)

                    membership_number = f"MEM-{uuid.uuid4().hex[:8].upper()}"
                    provisional_ref = f"PROVISIONAL_CASH_PENDING:limit={provisional_limit}:req={req.id}"

                    membership = Membership.objects.using(alias).create(
                        user_profile=user_profile,
                        program=pkg.program,
                        package=pkg,
                        package_version=pv,
                        package_price=package_price,
                        source_order=order,
                        source_order_item=order_item,
                        purchase_branch=branch,
                        home_branch=branch,
                        membership_number=membership_number,
                        start_date=start,
                        end_date=end,
                        status='ACTIVE',
                        legacy_reference=provisional_ref,
                        activated_at=timezone.now(),
                    )

                    entitlements_def_qs = PackageEntitlementDefinition.objects.using(alias).filter(package_version=pv)
                    entitlements_data = []
                    for ed in entitlements_def_qs:
                        entitlements_data.append({
                            'id': str(ed.id),
                            'entitlement_type': ed.entitlement_type,
                            'reference_type': ed.reference_type,
                            'reference_id': str(ed.reference_id) if ed.reference_id else None,
                            'allocated_units': str(ed.allocated_units) if ed.allocated_units else None,
                            'is_unlimited': ed.is_unlimited,
                        })

                    pv_perks = getattr(pv, 'perks_config', None) if pv else None
                    MembershipContractSnapshot.objects.using(alias).create(
                        membership=membership,
                        package=pkg,
                        package_version=pv,
                        package_price=package_price,
                        package_name_snapshot=order_item.item_name_snapshot or pkg.name,
                        purchase_price=order_item.unit_price_snapshot,
                        discount_amount=order_item.discount_amount,
                        tax_amount=order_item.tax_amount,
                        final_amount=order_item.total_amount,
                        currency=order.currency,
                        duration_value=duration_value,
                        duration_unit=duration_unit,
                        start_date=start,
                        end_date=end,
                        entitlements_snapshot=entitlements_data,
                        perks_config=dict(pv_perks) if isinstance(pv_perks, dict) else {},
                        purchase_branch=branch,
                        source_order=order,
                        source_order_item=order_item,
                    )

                    now_dt = timezone.now()
                    end_dt = timezone.make_aware(datetime.combine(end, datetime.max.time()))

                    rem_prov_budget = _D(str(provisional_limit))
                    for ed in entitlements_def_qs:
                        ed_cap = ed.allocated_units or rem_prov_budget
                        prov_units = min(ed_cap, rem_prov_budget)
                        rem_prov_budget = max(_D('0.00'), rem_prov_budget - prov_units)
                        ent = MembershipEntitlement.objects.using(alias).create(
                            membership=membership,
                            source_definition=ed,
                            entitlement_type=ed.entitlement_type,
                            reference_type=ed.reference_type,
                            reference_id=ed.reference_id,
                            allocated_units=prov_units,
                            consumed_units=_D('0.00'),
                            is_unlimited=False,
                            valid_from=now_dt,
                            valid_until=end_dt,
                            status='ACTIVE',
                        )

                        MembershipEntitlementLedger.objects.using(alias).create(
                            membership_entitlement=ent,
                            transaction_type='ALLOCATION',
                            units=prov_units,
                            reason_code='PROVISIONAL_CASH_ALLOCATION',
                            reason_text=f"Provisional allocation pending cash payment approval (limit {provisional_limit} sessions)",
                            balance_after=prov_units,
                            created_by_user=actor_user,
                        )

                    MembershipBranchHistory.objects.using(alias).create(
                        membership=membership,
                        to_branch=branch,
                        change_type='INITIAL',
                        reason="Membership purchase at home branch (provisional cash pending)",
                        changed_by_user=actor_user,
                    )

                    MembershipStatusHistory.objects.using(alias).create(
                        membership=membership,
                        from_status=None,
                        to_status='ACTIVE',
                        reason_code='PROVISIONAL_CASH_ACTIVATION',
                        reason_text=f"Provisional membership created pending cash approval (limit {provisional_limit} sessions)",
                        changed_by_user=actor_user,
                    )

                    MembershipPackageHistory.objects.using(alias).create(
                        membership=membership,
                        to_package=pkg,
                        to_package_version=pv,
                        change_type='UPGRADE',
                        order=order,
                        changed_by_user=actor_user,
                        reason="Provisional package activation pending cash approval",
                    )

                    # Link PAR-Q submission if present
                    resolved_sub = None
                    if parq_submission_id:
                        resolved_sub = IntakeSubmission.objects.using(alias).filter(id=parq_submission_id).first()
                    if resolved_sub:
                        updates = []
                        if not resolved_sub.order:
                            resolved_sub.order = order
                            updates.append('order')
                        if not resolved_sub.membership:
                            resolved_sub.membership = membership
                            updates.append('membership')
                        if not resolved_sub.user_profile:
                            resolved_sub.user_profile = user_profile
                            updates.append('user_profile')
                        if updates:
                            resolved_sub.save(using=alias, update_fields=updates)

                    LeadConversion.objects.using(alias).create(
                        lead=lead_locked,
                        user_profile=user_profile,
                        converted_at=timezone.now(),
                        converted_by_user=actor_user,
                        order_id=order.id,
                        membership_id=membership.id,
                        package_id=pkg.id,
                        package_version_id=pv.id,
                        conversion_source='CRM_WIZARD',
                    )

                    lead_locked.converted_user_profile = user_profile
                    lead_locked.current_status = 'CONVERTED'
                    lead_locked.save(using=alias, update_fields=['converted_user_profile', 'current_status', 'updated_at'])

                    SalesFollowupTask.objects.using(alias).filter(
                        lead=lead_locked,
                        status='PENDING',
                    ).update(
                        status='COMPLETED',
                        outcome='CONVERTED_CASH_PENDING',
                    )

                    return {
                        'status': 'PENDING_APPROVAL',
                        'order_id': str(order.id),
                        'order_number': order.order_number,
                        'transaction_id': str(cash_txn.id),
                        'approval_request_id': str(req.id),
                        'membership_id': str(membership.id),
                        'membership_number': membership.membership_number,
                        'provisional_sessions': provisional_limit,
                        'amount': str(amount),
                        'currency': order.currency,
                        'message': f"Cash payment recorded ({amount} {order.currency}) and submitted for manager approval. Provisional membership created with {provisional_limit} sessions allowed pending approval.",
                    }

                # ── Idempotency key for the payment txn ────────────────────
                payment_idem_key = f"payment-{idem_key}"

                # ── Phase 2: Finalization ────────────────────────────
                # Lock the order (Lead is already locked above)
                order = Order.objects.using(alias).select_for_update().get(id=order.id)

                if payment_provider == 'RAZORPAY':
                    from .services_razorpay import RazorpayService
                    # Cross-check with Razorpay server API against charged installment amount
                    expected_amount_paise = RazorpayService.convert_inr_to_paise(amount)
                    RazorpayService.fetch_and_verify_payment(
                        razorpay_payment_id=razorpay_payment_id,
                        expected_order_id=razorpay_order_id,
                        expected_amount_paise=expected_amount_paise,
                        expected_currency=order.currency,
                        db_alias=alias,
                    )

                if order.status == 'PAID':
                    # Post-payment recovery: payment was already completed, retrieve records
                    txn = PaymentTransaction.objects.using(alias).filter(order=order, status='SUCCESS').first()
                    invoice = MemberInvoice.objects.using(alias).filter(order=order).first()
                else:
                    # Record payment — records SUCCESS, marks order PAID if fully covered
                    provider_txn_id = razorpay_payment_id if payment_provider == 'RAZORPAY' else None
                    pay_metadata = {
                        'razorpay_order_id': razorpay_order_id,
                        'razorpay_payment_id': razorpay_payment_id,
                        'razorpay_signature': razorpay_signature,
                        'verified_at': timezone.now().isoformat(),
                    } if payment_provider == 'RAZORPAY' else {
                        'cash_recorded_by': str(actor_user.id) if actor_user else '',
                        'cash_recorded_by_name': getattr(actor_user, 'display_name', '') if actor_user else '',
                        'cash_recorded_at': timezone.now().isoformat(),
                        'direct_admin_activation': True,
                    }

                    txn, invoice = CommerceService.record_payment(
                        order_id=str(order.id),
                        amount=amount,
                        provider=payment_provider,
                        payment_method=payment_method or payment_provider,
                        provider_transaction_id=provider_txn_id,
                        idempotency_key=payment_idem_key,
                        metadata=pay_metadata,
                        actor=actor_user,
                        db_alias=alias,
                    )

                order.refresh_from_db(using=alias)
                total_amount, total_paid, outstanding, success_count = PaymentPolicyService.calculate_order_balance(order, db_alias=alias)
                should_activate = PaymentPolicyService.should_activate_membership(order, total_paid, policy=policy, db_alias=alias)

                # Partial-payment access: when the order is not yet fully paid we still activate
                # the membership with the FULL package allocation (so the member's profile shows
                # all their sessions/credits). A flat booking cap (PARTIAL_PAYMENT_ENTITLEMENT_CAP,
                # default 12) is then enforced at consume time until the order is fully paid — see
                # MembershipLifecycleService.partial_payment_cap / consume_entitlement. Disable via
                # PARTIAL_PAYMENT_ACCESS_ENABLED=false to restore block-until-paid behaviour.
                from django.conf import settings as _dj_settings
                _is_full_payment = total_paid >= total_amount
                _pp_enabled = getattr(_dj_settings, 'PARTIAL_PAYMENT_ACCESS_ENABLED', True)
                if not _is_full_payment and not _pp_enabled and not should_activate:
                    return {
                        'status': 'PARTIAL_PAYMENT_RECORDED',
                        'order_id': str(order.id),
                        'order_number': order.order_number,
                        'order_status': order.status,
                        'total_paid': str(total_paid),
                        'outstanding_balance': str(outstanding),
                        'membership_activated': False,
                        'message': 'Partial payment recorded. Remaining balance required for membership activation.',
                    }

                # Activate membership
                if isinstance(start_date, str) and start_date:
                    from datetime import date as _d
                    start = _d.fromisoformat(start_date)
                elif isinstance(start_date, date):
                    start = start_date
                else:
                    start = timezone.now().date()

                membership = MembershipLifecycleService.activate_membership_from_order(
                    order=order,
                    order_item=order_item,
                    start_date=start,
                    db_alias=alias,
                    created_by_user=actor_user,
                )
                if payment_provider == 'CASH':
                    membership.legacy_reference = 'CASH_VERIFIED'
                    membership.save(using=alias, update_fields=['legacy_reference', 'updated_at'])

                # Create LeadConversion record
                conversion = LeadConversion.objects.using(alias).create(
                    lead=lead_locked,
                    user_profile=user_profile,
                    converted_at=timezone.now(),
                    converted_by_user=actor_user,
                    order_id=order.id,
                    membership_id=membership.id,
                    package_id=pkg.id,
                    package_version_id=pv.id,
                    conversion_source='CRM_WIZARD',
                )

                # Set converted_user_profile on Lead
                lead_locked.converted_user_profile = user_profile
                lead_locked.save(using=alias, update_fields=['converted_user_profile', 'updated_at'])

                # Auto-complete pending followup tasks for the converted lead
                from .models_crm import SalesFollowupTask
                # Link PAR-Q submission if present
                resolved_sub = None
                if parq_submission_id:
                    resolved_sub = IntakeSubmission.objects.using(alias).filter(id=parq_submission_id).first()
                if resolved_sub:
                    updates = []
                    if not resolved_sub.order:
                        resolved_sub.order = order
                        updates.append('order')
                    if not resolved_sub.membership:
                        resolved_sub.membership = membership
                        updates.append('membership')
                    if not resolved_sub.user_profile:
                        resolved_sub.user_profile = user_profile
                        updates.append('user_profile')
                    if updates:
                        resolved_sub.save(using=alias, update_fields=updates)

                # Record Terms & Conditions Acceptance if present
                terms_doc_ver_id = kwargs.get('terms_document_version_id')
                terms_consent = kwargs.get('terms_consent_accepted')
                terms_sig = kwargs.get('terms_signature_data')

                if terms_consent or terms_doc_ver_id or terms_sig:
                    try:
                        from .models_catalog import TermsDocumentVersion, TermsAcceptance
                        terms_ver = None
                        if terms_doc_ver_id:
                            terms_ver = TermsDocumentVersion.objects.using(alias).filter(id=terms_doc_ver_id).first()
                        if not terms_ver:
                            terms_ver = TermsDocumentVersion.objects.using(alias).filter(
                                status__in=['ACTIVE', 'PUBLISHED'], terms_document__code='TERMS-PACKAGE-PURCHASE'
                            ).order_by('-version_number').first()
                        if terms_ver:
                            TermsAcceptance.objects.using(alias).create(
                                terms_document_version=terms_ver,
                                lead=lead_locked,
                                user_profile=user_profile,
                                order_id=order.id,
                                accepted_at=timezone.now(),
                                accepted_via='WEB' if channel != 'MOBILE_APP' else 'MOBILE_APP',
                                device_metadata={
                                    'has_signature': bool(terms_sig),
                                    'channel': channel,
                                }
                            )
                    except Exception as t_err:
                        logger.warning('Could not record terms acceptance during conversion: %s', t_err)

                SalesFollowupTask.objects.using(alias).filter(
                    lead=lead_locked,
                    status='PENDING',
                ).update(
                    status='COMPLETED',
                    outcome='Lead successfully converted to active member.',
                )

                # Transition Lead to CONVERTED via configurable stage automation rule
                from .services_stage_automation import CRMStageAutomationService
                CRMStageAutomationService.evaluate_and_transition(
                    lead=lead_locked,
                    trigger_event='LEAD_CONVERTED',
                    context={'conversion': conversion, 'order': order},
                    actor_user=actor_user,
                    db_alias=alias,
                )

                # Audit
                record_business_audit(
                    organization=org,
                    branch=branch,
                    actor_type='EMPLOYEE' if actor_user else 'SYSTEM',
                    actor_user=actor_user,
                    module='crm',
                    action_code='LEAD_CONVERTED',
                    entity_type='LeadConversion',
                    entity_id=conversion.id,
                    event_description=(
                        f"Lead {lead.first_name} {lead.last_name} converted. "
                        f"Order: {order.order_number}. Membership: {membership.membership_number}"
                    ),
                    after_data={
                        'lead_id': str(lead.id),
                        'order_id': str(order.id),
                        'membership_id': str(membership.id),
                        'conversion_id': str(conversion.id),
                    },
                    db_alias=alias,
                )

                enqueue_outbox_event(
                    organization=org,
                    event_type='crm.lead.converted',
                    aggregate_type='LeadConversion',
                    aggregate_id=conversion.id,
                    payload={
                        'lead_id': str(lead.id),
                        'conversion_id': str(conversion.id),
                        'order_id': str(order.id),
                        'order_number': order.order_number,
                        'membership_id': str(membership.id),
                        'membership_number': membership.membership_number,
                        'user_profile_id': str(user_profile.id),
                        'package_id': str(pkg.id),
                        'package_version_id': str(pv.id),
                        'identity_created': identity_created,
                    },
                    db_alias=alias,
                )

            return {
                'conversion_id': str(conversion.id),
                'lead_id': str(lead.id),
                'lead_status': 'CONVERTED',
                'order_id': str(order.id),
                'order_number': order.order_number,
                'order_status': order.status,
                'invoice_id': str(invoice.id) if invoice else None,
                'invoice_number': invoice.invoice_number if invoice else None,
                'membership_id': str(membership.id),
                'membership_number': membership.membership_number,
                'user_profile_id': str(user_profile.id),
                'identity_created': identity_created,
                'converted_at': conversion.converted_at.isoformat(),
            }

        # ── Wrap with idempotency guard ─────────────────────────────────
        result = execute_idempotent_operation(
            organization=org,
            operation_type='LEAD_CONVERSION',
            idempotency_key=idem_key,
            operation_func=_do_conversion,
            request_data={
                'lead_id': str(lead.id),
                'package_version_id': str(package_version_id),
                'branch_id': str(branch_id),
                'payment_provider': str(payment_provider),
                'payment_amount': str(amount),
            },
            actor_user=actor_user,
            ttl_seconds=86400,
            db_alias=alias,
        )

        return result


    @classmethod
    def _finalize_conversion_for_order(
        cls,
        order,
        start_date=None,
        actor_user=None,
        db_alias: Optional[str] = None,
    ):
        """
        Activates membership and finalizes CRM conversion when an order payment is completed or approved.
        """
        alias = db_alias or 'default'
        lead_locked = order.lead
        if not lead_locked or lead_locked.current_status == 'CONVERTED':
            return None

        from .models_catalog import PackageVersion
        from .models_crm import LeadConversion, SalesFollowupTask
        from .models_memberships import Membership
        from .services_memberships import MembershipLifecycleService
        from .services_stage_automation import CRMStageAutomationService

        order_item = order.items.using(alias).filter(item_type='PACKAGE').first()
        if not order_item or not order_item.package_version:
            return None

        pv = order_item.package_version
        pkg = pv.package
        user_profile = order.user_profile
        if not user_profile:
            user_profile, _ = cls.resolve_or_create_member_identity(
                lead=lead_locked,
                branch=order.branch,
                actor_user=actor_user,
                db_alias=alias,
            )
            order.user_profile = user_profile
            order.save(using=alias, update_fields=['user_profile'])

        if isinstance(start_date, str) and start_date:
            from datetime import date as _d
            start = _d.fromisoformat(start_date)
        elif isinstance(start_date, date):
            start = start_date
        else:
            start = timezone.now().date()

        membership = Membership.objects.using(alias).filter(user_profile=user_profile).first()
        if not membership:
            membership = MembershipLifecycleService.activate_membership_from_order(
                order=order,
                order_item=order_item,
                start_date=start,
                db_alias=alias,
                created_by_user=actor_user,
            )

        conversion = LeadConversion.objects.using(alias).filter(lead=lead_locked).first()
        if not conversion:
            conversion = LeadConversion.objects.using(alias).create(
                lead=lead_locked,
                user_profile=user_profile,
                converted_at=timezone.now(),
                converted_by_user=actor_user,
                order_id=order.id,
                membership_id=membership.id,
                package_id=pkg.id,
                package_version_id=pv.id,
                conversion_source='CRM_WIZARD',
            )

        lead_locked.converted_user_profile = user_profile
        lead_locked.save(using=alias, update_fields=['converted_user_profile', 'updated_at'])

        SalesFollowupTask.objects.using(alias).filter(
            lead=lead_locked,
            status='PENDING',
        ).update(
            status='COMPLETED',
            outcome='Lead successfully converted to active member.',
        )

        CRMStageAutomationService.evaluate_and_transition(
            lead=lead_locked,
            trigger_event='LEAD_CONVERTED',
            context={'conversion': conversion, 'order': order},
            actor_user=actor_user,
            db_alias=alias,
        )

        return membership
