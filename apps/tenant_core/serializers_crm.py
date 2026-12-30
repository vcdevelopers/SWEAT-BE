from .security_utils import mask_phone_if_restricted, mask_email_if_restricted
"""
apps/tenant_core/serializers_crm.py — DRF Serializers for Layer 2 Module B: CRM, Leads, Trials & Sales
"""

from rest_framework import serializers
from .models_crm import (
    LeadSource,
    Lead,
    LeadStatusHistory,
    LeadAssignment,
    LeadNote,
    LeadActivity,
    IntakeForm,
    IntakeQuestion,
    IntakeQuestionOption,
    IntakeSubmission,
    IntakeAnswer,
    TrialBooking,
    TrialStatusHistory,
    LeadConversion,
    SalesFollowupTask,
    LeadCommercialProfile,
    CRMStageSlaPolicy,
    CRMTrialReminderPolicy,
    CRMAgentAssignmentConfig,
    LeadAttribution,
    CRMStageAutomationRule,
)
from .models_attention import CRMAttentionPolicy
import re
import uuid
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.core.validators import validate_email, URLValidator
from django.core.exceptions import ValidationError as DjangoValidationError
from typing import Optional
from .models_users import TenantUser
from .models_org import Branch, Organization


def format_tenant_user_display(user: Optional[TenantUser], fallback: Optional[str] = None) -> Optional[str]:
    """Return a TenantUser's full name, falling back to email or the provided fallback."""
    if not user:
        return fallback
    full_name = f"{user.first_name} {user.last_name}".strip()
    return full_name or user.email or fallback


class LeadSourceSerializer(serializers.ModelSerializer):
    code = serializers.CharField(required=False, allow_blank=True)
    source_type = serializers.CharField(required=False, default='OTHER')
    status = serializers.CharField(required=False, default='ACTIVE')

    class Meta:
        model = LeadSource
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at', 'organization']


class LeadCommercialProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeadCommercialProfile
        fields = ['id', 'billing_name', 'gst_number', 'pan_number', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']


class LeadAttributionSerializer(serializers.ModelSerializer):
    lead_source_name = serializers.CharField(source='lead_source.name', read_only=True)

    class Meta:
        model = LeadAttribution
        fields = [
            'id', 'organization', 'lead', 'lead_source', 'lead_source_name',
            'touch_type', 'platform',
            'campaign_name', 'campaign_external_id',
            'ad_set_name', 'ad_set_external_id',
            'ad_name', 'ad_external_id',
            'form_name', 'form_external_id',
            'external_lead_id',
            'utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content',
            'landing_page_url', 'referrer_url',
            'capture_method', 'captured_at', 'raw_metadata', 'created_at',
        ]
        read_only_fields = ['id', 'organization', 'created_at']


class LeadSerializer(serializers.ModelSerializer):
    full_name = serializers.SerializerMethodField()
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    source_name = serializers.CharField(source='lead_source.name', read_only=True)
    interested_program_name = serializers.CharField(source='interested_program.name', read_only=True)
    assigned_sales_name = serializers.SerializerMethodField()
    referred_by_user_name = serializers.SerializerMethodField()

    # Commercial profile fields (accept directly or inside commercial_profile)
    commercial_profile = LeadCommercialProfileSerializer(read_only=True)
    billing_name = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    gst_number = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    pan_number = serializers.CharField(required=False, allow_null=True, allow_blank=True)

    # Attribution & SLA calculated representations
    attributions = LeadAttributionSerializer(many=True, read_only=True)
    latest_attribution = serializers.SerializerMethodField()
    sla = serializers.SerializerMethodField()
    last_activity = serializers.SerializerMethodField()
    attention = serializers.SerializerMethodField()

    # Most recent call outcome (disposition) for the leads list "Last Call" column
    last_call_disposition = serializers.SerializerMethodField()
    last_call_disposition_display = serializers.SerializerMethodField()
    last_call_at = serializers.SerializerMethodField()
    call_count = serializers.SerializerMethodField()
    next_followup_at = serializers.SerializerMethodField()
    next_followup_task_id = serializers.SerializerMethodField()

    # Optional attribution input payload on lead intake
    attribution = serializers.DictField(required=False, write_only=True)

    # Aliases to make intake seamless
    email = serializers.CharField(required=False, allow_null=True, allow_blank=True, write_only=True)
    phone = serializers.CharField(required=False, allow_null=True, allow_blank=True, write_only=True)
    location = serializers.CharField(required=False, allow_null=True, allow_blank=True, write_only=True)
    goal = serializers.CharField(required=False, allow_null=True, allow_blank=True, write_only=True)
    status = serializers.CharField(required=False, allow_null=True, allow_blank=True, write_only=True)
    is_converted = serializers.BooleanField(required=False, write_only=True)

    class Meta:
        model = Lead
        fields = '__all__'
        # SEC-05 FIX: Expanded read_only_fields to protect all staff-managed and
        # system-managed fields. Previously only audit fields were protected, leaving
        # pipeline fields writable by LEAD/MEMBER users via partial_update.
        # These fields MUST only be set by staff actions or internal service calls.
        read_only_fields = [
            'id',
            'organization',
            'created_at',
            'updated_at',
            # Pipeline / CRM state — staff-only
            'crm_stage',
            'current_status',
            'assigned_sales_user',
            'assigned_branch',
            # Conversion & member linkage — system-managed
            'converted_user_profile',
            'existing_member_profile',
            'converted_at',
            'conversion_locked',
            # Suppression flags — staff/compliance-only
            'do_not_call',
            'do_not_contact',
            'is_opted_out',
            # Computed / provenance fields
            'email_normalized',
            'phone_normalized',
            'lead_score',
            'priority_score',
            'last_contacted_at',
            'last_activity_at',
            'last_inquiry_at',
            'inquiry_count',
            'response_sla_breached_at',
            'stage_sla_breached_at',
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Flatten commercial details
        cp = getattr(instance, 'commercial_profile', None)
        if cp:
            data['billing_name'] = cp.billing_name
            data['gst_number'] = cp.gst_number
            data['pan_number'] = cp.pan_number
        else:
            data['billing_name'] = None
            data['gst_number'] = None
            data['pan_number'] = None
        # Provide convenient frontend aliases
        req = self.context.get('request')
        data['email'] = mask_email_if_restricted(req, instance.email_normalized)
        if 'email_normalized' in data:
            data['email_normalized'] = mask_email_if_restricted(req, data['email_normalized'])
        raw_p = instance.phone_normalized
        data['phone'] = mask_phone_if_restricted(req, raw_p)
        if 'phone_normalized' in data:
            data['phone_normalized'] = mask_phone_if_restricted(req, data['phone_normalized'])
        data['location'] = instance.area
        data['goal'] = instance.fitness_goal

        # Attach real-time computed SLA breakdown (Response SLA + Stage SLA)
        try:
            from .services_crm import CRMLeadService
            data['sla_details'] = CRMLeadService.calculate_lead_sla(instance)
        except Exception:
            data['sla_details'] = None

        # Converted member linking and canonical action eligibility
        alias = getattr(getattr(instance, '_state', None), 'db', None) or 'default'
        # FIX [LEAD-IS-CONVERTED]: Determine conversion state only from authoritative signals.
        # Previously, `converted_user_profile_id is not None` was included here, which caused
        # any lead matched to a pre-existing UserProfile (via phone/email at intake) to be
        # treated as a fully Converted Member — blocking the Call button, hiding "Convert to
        # Member", and showing a member badge in the UI. The correct signals are:
        #   1. current_status is an explicitly terminal conversion state, OR
        #   2. A LeadConversion record exists (created only by LeadConversionService after payment).
        is_converted = instance.current_status in ('CONVERTED', 'DEAL_DONE', 'SUBSCRIBED')
        if not is_converted and instance.current_status not in ('LOST', 'NOT_INTERESTED'):
            from .models_crm import LeadConversion
            is_converted = LeadConversion.objects.using(alias).filter(lead=instance).exists()

        if is_converted:
            try:
                from .models_crm import LeadConversion
                conv = LeadConversion.objects.using(alias).filter(lead=instance).select_related('user_profile', 'user_profile__user').first()
                if conv and conv.user_profile:
                    p = conv.user_profile
                    u = getattr(p, 'user', None)
                    fname = p.first_name_snapshot or getattr(u, 'first_name', '') or instance.first_name or ''
                    lname = p.last_name_snapshot or getattr(u, 'last_name', '') or instance.last_name or ''
                    data['converted_member'] = {
                        'member_id': str(p.id),
                        'member_number': p.member_number,
                        'full_name': f"{fname} {lname}".strip() or p.member_number or 'Member',
                        'conversion_id': str(conv.id),
                        'membership_id': str(conv.membership_id) if conv.membership_id else None,
                    }
                elif getattr(instance, 'converted_user_profile', None):
                    p = instance.converted_user_profile
                    u = getattr(p, 'user', None)
                    fname = getattr(p, 'first_name_snapshot', '') or getattr(u, 'first_name', '') or instance.first_name or ''
                    lname = getattr(p, 'last_name_snapshot', '') or getattr(u, 'last_name', '') or instance.last_name or ''
                    data['converted_member'] = {
                        'member_id': str(p.id),
                        'member_number': getattr(p, 'member_number', None),
                        'full_name': f"{fname} {lname}".strip() or getattr(p, 'member_number', 'Member'),
                        'conversion_id': None,
                        'membership_id': None,
                    }
                elif instance.current_status == 'SUBSCRIBED':
                    sub_num = instance.last_name.replace('#', '').strip() if instance.last_name else ''
                    data['converted_member'] = {
                        'member_id': None,
                        'member_number': f"SUB-{sub_num}" if sub_num else None,
                        'full_name': f"Subscriber {instance.last_name}".strip(),
                        'conversion_id': None,
                        'membership_id': None,
                        'is_subscriber': True,
                    }
                else:
                    data['converted_member'] = None
            except Exception:
                data['converted_member'] = None

            # Free trial is per program: a member can still trial programs they don't hold
            member_can_trial, member_trial_reason = False, 'Already a member of every program that offers a trial.'
            try:
                from .services_bookings import member_profile_for_lead, member_program_ids, trialed_program_ids, trial_enabled_program_ids
                _mp = member_profile_for_lead(alias, instance)
                _open = (
                    (trial_enabled_program_ids(alias, instance.organization_id) if instance.organization_id else set())
                    - trialed_program_ids(alias, lead=instance, user_profile=_mp)
                    - member_program_ids(alias, _mp)
                )
                if _open:
                    member_can_trial, member_trial_reason = True, None
            except Exception:
                pass

            data['action_eligibility'] = {
                'can_move_stage': False,
                'can_book_trial': member_can_trial,
                'can_book_trial_reason': member_trial_reason,
                'can_convert': False,
                'can_takeover': False,
                'can_view_lead': True,
                'can_view_member_360': True,
                'is_terminal': True,
                'terminal_reason': 'CONVERTED',
            }
        else:
            data['converted_member'] = None
            is_lost = instance.current_status in ('LOST', 'NOT_INTERESTED')

            alias = instance._state.db or 'default'
            from .services_crm import CRMLeadService
            # Trials are per-program: a lead can still book if at least one trial-enabled
            # program hasn't been tried yet (one Pilates + one Bootcamp, etc.). Per-program
            # enforcement happens when booking a specific class (resolve_trial_booking_policy).
            from .services_bookings import trialed_program_ids, trial_enabled_program_ids
            _trialed_pids = trialed_program_ids(alias, lead=instance)
            _trial_programs = trial_enabled_program_ids(alias, instance.organization_id) if instance.organization_id else set()
            has_untried_program = bool(_trial_programs - _trialed_pids)

            branch_for_policy = instance.branch or getattr(instance, 'preferred_branch', None)
            if not branch_for_policy and instance.organization_id:
                branch_for_policy = Branch.objects.using(alias).filter(organization_id=instance.organization_id).first()

            if is_lost:
                can_book_trial = False
                can_book_trial_reason = f"Lead is in '{instance.current_status}' status."
            elif not has_untried_program:
                can_book_trial = False
                can_book_trial_reason = "Lead has already redeemed a free trial for every program."
            elif branch_for_policy:
                can_book_trial, can_book_trial_reason = CRMLeadService.resolve_trial_booking_policy(
                    lead=instance,
                    branch=branch_for_policy,
                    db_alias=alias,
                )
            else:
                can_book_trial = True
                can_book_trial_reason = None

            # Already a current member (extra-pack enquiry): sell to the existing member, never convert
            data['existing_member'] = None
            _emp_id = getattr(instance, 'existing_member_profile_id', None)
            if _emp_id:
                try:
                    from .models_workforce import UserProfile as _UP
                    from .models_memberships import Membership as _Mem
                    _emp = _UP.objects.using(alias).select_related('user').filter(id=_emp_id).first()
                    if _emp:
                        _pk = list(_Mem.objects.using(alias)
                                   .filter(user_profile=_emp, status__in=('ACTIVE', 'FROZEN', 'PENDING'))
                                   .values_list('package__name', flat=True)[:5])
                        _u = getattr(_emp, 'user', None)
                        data['existing_member'] = {
                            'member_id': str(_emp.id),
                            'member_number': _emp.member_number,
                            'full_name': f"{_emp.first_name_snapshot or getattr(_u, 'first_name', '') or ''} {_emp.last_name_snapshot or getattr(_u, 'last_name', '') or ''}".strip() or 'Member',
                            'active_packages': [x for x in _pk if x],
                        }
                except Exception:
                    data['existing_member'] = None

            data['action_eligibility'] = {
                # Lost / Not-interested leads are closed but can be REOPENED (the CRM offers
                # "Reopen Lead" / "click any stage to reactivate"). Returning False here made the
                # UI refuse the reopen with a misleading "already converted" message.
                'can_move_stage': True,
                'can_book_trial': can_book_trial,
                'can_book_trial_reason': can_book_trial_reason,
                'can_convert': (not is_lost) and not data.get('existing_member'),
                'can_takeover': not is_lost,
                'can_view_lead': True,
                'can_view_member_360': bool(data.get('existing_member')),
                'is_terminal': is_lost,
                'terminal_reason': instance.current_status if is_lost else None,
            }

        # Authoritative Voice Calling Consent & Pre-flight Action Eligibility
        try:
            from .services_voice_calling import VoiceCallingService
            voice_status_info = VoiceCallingService.get_lead_voice_consent_status(instance, db_alias=alias)
            data['voice_consent'] = voice_status_info
        except Exception:
            data['voice_consent'] = {
                'status': 'UNKNOWN',
                'is_eligible': False,
                'reason': 'Consent status could not be verified.',
                'source': None,
                'recorded_at': None,
                'method': None,
            }

        is_terminal = data.get('action_eligibility', {}).get('is_terminal', False)
        can_call_with_ai = (
            data.get('voice_consent', {}).get('is_eligible', False)
            and not is_terminal
            and not getattr(instance, 'do_not_contact', False)
            and not getattr(instance, 'is_opted_out', False)
        )
        if 'action_eligibility' in data and isinstance(data['action_eligibility'], dict):
            data['action_eligibility']['can_call_with_ai'] = can_call_with_ai
            data['action_eligibility']['can_call_with_ai_reason'] = data.get('voice_consent', {}).get('reason')

        return data

    def get_full_name(self, obj):
        return f"{obj.first_name} {obj.last_name}".strip()

    def _latest_call(self, obj):
        # Reuse the Subquery annotations set in LeadViewSet.get_queryset (no N+1);
        # fall back to a direct lookup when the serializer is used off the list queryset.
        if hasattr(obj, '_cached_latest_call'):
            return obj._cached_latest_call
        disp = getattr(obj, '_last_call_disposition', '__MISSING__')
        if disp != '__MISSING__':
            result = (disp or None, getattr(obj, '_last_call_at', None))
        else:
            alias = obj._state.db or 'default'
            from .models_crm import CallSession
            row = (CallSession.objects.using(alias)
                   .filter(lead=obj).exclude(disposition='').exclude(disposition__isnull=True)
                   .order_by('-disposition_submitted_at', '-started_at', '-id')
                   .values_list('disposition', 'disposition_submitted_at').first())
            result = (row[0], row[1]) if row else (None, None)
        obj._cached_latest_call = result
        return result

    def get_last_call_disposition(self, obj):
        return self._latest_call(obj)[0]

    def get_last_call_disposition_display(self, obj):
        code = self._latest_call(obj)[0]
        if not code:
            return None
        from .models_crm import CallSession
        label = dict(CallSession.DISPOSITION_CHOICES).get(code)
        if label:
            return label
        # Humanize codes not in the model's choice map (e.g. CALLBACK_REQUESTED -> Callback Requested)
        return str(code).replace('_', ' ').title()

    def get_last_call_at(self, obj):
        val = self._latest_call(obj)[1]
        return val.isoformat() if val else None

    def get_call_count(self, obj):
        val = getattr(obj, '_call_count', None)
        if val is None:
            return obj.call_sessions.count()
        return int(val)

    def get_next_followup_at(self, obj):
        val = getattr(obj, '_next_followup_at', None)
        if val is None and not hasattr(obj, '_next_followup_at'):
            t = obj.followup_tasks.filter(status='PENDING').order_by('due_at', 'id').first()
            val = t.due_at if t else None
        return val.isoformat() if val else None

    def get_next_followup_task_id(self, obj):
        val = getattr(obj, '_next_followup_task_id', None)
        if val is None and not hasattr(obj, '_next_followup_task_id'):
            t = obj.followup_tasks.filter(status='PENDING').order_by('due_at', 'id').first()
            val = t.id if t else None
        return str(val) if val else None

    def get_assigned_sales_name(self, obj):
        u = obj.assigned_sales_user
        if not u:
            return None
        return f"{u.first_name} {u.last_name}".strip() or u.email

    def get_referred_by_user_name(self, obj):
        u = obj.referred_by_user
        if not u:
            return None
        return f"{u.first_name} {u.last_name}".strip() or u.email

    def get_latest_attribution(self, obj):
        attributions = getattr(obj, '_prefetched_objects_cache', {}).get('attributions')
        if attributions is not None:
            sorted_attrs = sorted(attributions, key=lambda a: (a.captured_at, a.created_at), reverse=True)
            return LeadAttributionSerializer(sorted_attrs[0]).data if sorted_attrs else None
        latest = obj.attributions.all().order_by('-captured_at', '-created_at').first()
        if latest:
            return LeadAttributionSerializer(latest).data
        return None

    def get_sla(self, obj):
        from .services_crm import CRMLeadService
        db_alias = getattr(getattr(obj, '_state', None), 'db', None)
        return CRMLeadService.calculate_lead_sla(obj, db_alias=db_alias)

    def get_last_activity(self, obj):
        alias = getattr(getattr(obj, '_state', None), 'db', None) or 'default'
        latest = LeadActivity.objects.using(alias).filter(lead=obj).order_by('-activity_at').first()
        if not latest:
            return None
        return {
            'activity_type': latest.activity_type,
            'outcome': latest.outcome,
            'activity_at': latest.activity_at.isoformat() if latest.activity_at else None,
        }

    def get_attention(self, obj):
        # If pre-computed on obj (e.g. bulk evaluation in viewset), reuse it directly
        cached = getattr(obj, '_attention_summary', None)
        if cached is not None:
            return cached
        from .services_attention import LeadAttentionService
        db_alias = getattr(getattr(obj, '_state', None), 'db', None)
        full = LeadAttentionService.evaluate_lead(obj, db_alias=db_alias)
        return {
            'is_stuck': full['is_stuck'],
            'primary_reason': full['primary_reason'],
            'primary_reason_display': full['primary_reason_display'],
            'severity': full['severity'],
            'overdue_by_seconds': full['overdue_by_seconds'],
            'stage_age_seconds': full['stage_age_seconds'],
            'recommended_action': full['recommended_action'],
        }

    def to_internal_value(self, data):
        # Allow phone_normalized and email_normalized to be accepted as aliases for phone and email
        mutable_data = data.copy() if hasattr(data, 'copy') else dict(data)
        from .security_utils import is_masked_phone, is_masked_email
        if 'phone_normalized' in mutable_data and not mutable_data.get('phone') and not is_masked_phone(mutable_data.get('phone_normalized')):
            mutable_data['phone'] = mutable_data['phone_normalized']
        if 'email_normalized' in mutable_data and not mutable_data.get('email') and not is_masked_email(mutable_data.get('email_normalized')):
            mutable_data['email'] = mutable_data['email_normalized']
        # Allow branch_id as an alias for branch (front-desk / quick-intake payloads)
        if 'branch_id' in mutable_data and not mutable_data.get('branch'):
            mutable_data['branch'] = mutable_data['branch_id']
        # Allow lead_source to be given as a source code / source_type string
        # (e.g. 'WALK_IN') instead of a LeadSource UUID; resolve it within the org.
        raw_source = mutable_data.get('lead_source')
        if raw_source and isinstance(raw_source, str):
            try:
                uuid.UUID(raw_source)
            except (ValueError, AttributeError, TypeError):
                code = raw_source.strip().upper()
                request = self.context.get('request')
                org = getattr(request, 'organization', None) if request else None
                if not org:
                    user = getattr(request, 'user', None) if request else None
                    org = getattr(user, 'organization', None)
                if not org:
                    raise serializers.ValidationError({'lead_source': 'Unable to resolve lead source for this organization.'})
                from config.routers import get_tenant_db_alias
                alias = (
                    get_tenant_db_alias()
                    or getattr(getattr(org, '_state', None), 'db', None)
                    or 'default'
                )
                matches = LeadSource.objects.using(alias).filter(organization=org).filter(
                    models.Q(code__iexact=code) | models.Q(source_type__iexact=code)
                )
                source = matches.filter(status='ACTIVE').first() or matches.first()
                if not source:
                    valid_types = {c[0] for c in LeadSource.SOURCE_TYPES}
                    if code not in valid_types:
                        raise serializers.ValidationError({'lead_source': f"Unknown lead source '{raw_source}'."})
                    source = LeadSource.objects.using(alias).create(
                        organization=org,
                        code=code,
                        name=code.replace('_', ' ').title(),
                        source_type=code,
                        status='ACTIVE',
                    )
                mutable_data['lead_source'] = str(source.id)
        return super().to_internal_value(mutable_data)

    def validate_first_name(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("First name is required.")
        return value.strip()

    def validate_date_of_birth(self, value):
        if value and value > timezone.localdate():
            raise serializers.ValidationError("Birthday cannot be a future date.")
        return value

    def validate_gst_number(self, value):
        if not value:
            return value
        cleaned = value.strip().upper()
        # If 13 characters matching PAN + 1Z5 (missing 2-digit state code), auto-prefix state code '27'
        if re.match(r'^[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$', cleaned):
            cleaned = f"27{cleaned}"
        # Validate that it matches standard 15-char Indian GST or valid alphanumeric business tax ID
        gst_regex = r'^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$'
        if not re.match(gst_regex, cleaned) and not re.match(r'^[A-Z0-9]{5,20}$', cleaned):
            raise serializers.ValidationError("Invalid GST format (must be 15 alphanumeric characters, e.g. 27AAAAA0000A1Z5, or valid tax identifier).")
        return cleaned

    def validate_pan_number(self, value):
        if not value:
            return value
        cleaned = value.strip().upper()
        # Standard Indian PAN pattern: 5 letters, 4 digits, 1 letter, or general alphanumeric tax ID
        pan_regex = r'^[A-Z]{5}[0-9]{4}[A-Z]{1}$'
        if not re.match(pan_regex, cleaned) and not re.match(r'^[A-Z0-9]{5,15}$', cleaned):
            raise serializers.ValidationError("Invalid PAN format (e.g. ABCDE1234F).")
        return cleaned

    def validate(self, attrs):
        # Converted lead terminal state validation
        alias = getattr(getattr(self.instance, '_state', None), 'db', None) or 'default'
        from .models_crm import LeadConversion
        if self.instance and (self.instance.current_status in ('CONVERTED', 'DEAL_DONE', 'SUBSCRIBED') or getattr(self.instance, 'converted_user_profile_id', None) or LeadConversion.objects.using(alias).filter(lead=self.instance).exists()):
            new_status = attrs.get('current_status')
            if new_status and new_status not in ('CONVERTED', 'DEAL_DONE', 'SUBSCRIBED'):
                raise serializers.ValidationError({
                    "current_status": "This lead has already been converted to a member. The CRM sales journey is terminal."
                })

        # Resolve aliases
        if 'email' in attrs and not attrs.get('email_normalized'):
            attrs['email_normalized'] = attrs.pop('email')
        if 'phone' in attrs and not attrs.get('phone_normalized'):
            attrs['phone_normalized'] = attrs.pop('phone')
        if 'location' in attrs and not attrs.get('area'):
            attrs['area'] = attrs.pop('location')
        if 'goal' in attrs and not attrs.get('fitness_goal'):
            attrs['fitness_goal'] = attrs.pop('goal')
        if 'status' in attrs:
            val = attrs.pop('status')
            if val and not attrs.get('current_status'):
                attrs['current_status'] = val
        if 'is_converted' in attrs:
            if attrs.pop('is_converted') and not attrs.get('current_status'):
                attrs['current_status'] = 'CONVERTED' 

        from .services_crm import validate_lead_email, validate_lead_phone
        from .security_utils import is_masked_phone

        email = attrs.get('email_normalized')
        if email:
            try:
                attrs['email_normalized'] = validate_lead_email(email)
            except DjangoValidationError as err:
                raise serializers.ValidationError({'email': 'Please enter a valid Gmail address.'})

        phone = attrs.get('phone_normalized')
        if phone:
            if self.instance and is_masked_phone(phone):
                # Never overwrite an existing lead's real phone number with a masked placeholder
                attrs.pop('phone_normalized', None)
            else:
                try:
                    attrs['phone_normalized'] = validate_lead_phone(phone, required=True)
                except DjangoValidationError as err:
                    raise serializers.ValidationError({'phone': 'Please enter a valid 10-digit mobile number.'})

        # Validate lead source is active if provided
        lead_source = attrs.get('lead_source')
        if lead_source and hasattr(lead_source, 'status') and lead_source.status != 'ACTIVE':
            raise serializers.ValidationError({'lead_source': 'Selected lead source is not active.'})

        # Validate branch is active if provided
        branch = attrs.get('branch')
        if branch and hasattr(branch, 'status') and branch.status != 'ACTIVE':
            raise serializers.ValidationError({'branch': 'Selected branch is not active.'})

        # Validate interested program is active if provided
        program = attrs.get('interested_program')
        if program and hasattr(program, 'status') and program.status != 'ACTIVE':
            raise serializers.ValidationError({'interested_program': 'Selected program is not active.'})

        # Validate assigned agent is active if provided
        assigned_agent = attrs.get('assigned_sales_user')
        if assigned_agent and hasattr(assigned_agent, 'status') and assigned_agent.status != 'ACTIVE':
            raise serializers.ValidationError({'assigned_sales_user': 'Selected agent is not active.'})

        # Validate attribution payload if supplied
        attr_data = attrs.get('attribution')
        if attr_data and isinstance(attr_data, dict):
            has_meaningful_data = any(
                bool(str(v).strip()) for k, v in attr_data.items()
                if k not in ('touch_type', 'raw_metadata') and v is not None
            )
            if not has_meaningful_data:
                attrs.pop('attribution', None)
            else:
                url_validator = URLValidator()
                for url_field in ('landing_page_url', 'referrer_url'):
                    val = attr_data.get(url_field)
                    if val:
                        try:
                            url_validator(val)
                        except DjangoValidationError:
                            raise serializers.ValidationError({f'attribution.{url_field}': f'Invalid URL format for {url_field}.'})
            # Ensure reasonable string length bounds
            for str_field in ('campaign_name', 'ad_set_name', 'ad_name', 'form_name', 'external_lead_id', 'utm_source', 'utm_medium', 'utm_campaign'):
                val = attr_data.get(str_field)
                if val and len(str(val)) > 255:
                    raise serializers.ValidationError({f'attribution.{str_field}': f'{str_field} cannot exceed 255 characters.'})

        return attrs


class LeadStatusHistorySerializer(serializers.ModelSerializer):
    changed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = LeadStatusHistory
        fields = '__all__'
        read_only_fields = ['id', 'created_at']

    def get_changed_by_name(self, obj):
        u = obj.changed_by_user
        if not u:
            return 'System'
        return f"{u.first_name} {u.last_name}".strip() or u.email


class LeadAssignmentSerializer(serializers.ModelSerializer):
    assigned_to_name = serializers.SerializerMethodField()
    assigned_by_name = serializers.SerializerMethodField()

    class Meta:
        model = LeadAssignment
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_assigned_to_name(self, obj):
        u = obj.assigned_to_user
        return f"{u.first_name} {u.last_name}".strip() or u.email

    def get_assigned_by_name(self, obj):
        u = obj.assigned_by_user
        if not u:
            return 'System'
        return f"{u.first_name} {u.last_name}".strip() or u.email


class LeadNoteSerializer(serializers.ModelSerializer):
    created_by_name = serializers.SerializerMethodField()
    content = serializers.CharField(write_only=True, required=False)
    note_text = serializers.CharField(required=False)

    class Meta:
        model = LeadNote
        fields = '__all__'
        read_only_fields = ['id', 'created_by_user', 'created_at', 'updated_at']

    def validate(self, attrs):
        if 'content' in attrs and not attrs.get('note_text'):
            attrs['note_text'] = attrs.pop('content')
        elif 'content' in attrs:
            attrs.pop('content')
        if not attrs.get('note_text'):
            raise serializers.ValidationError({'note_text': 'This field is required.'})
        return attrs

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['content'] = instance.note_text
        return ret

    def get_created_by_name(self, obj):
        u = obj.created_by_user
        if not u:
            return 'Staff'
        return f"{u.first_name} {u.last_name}".strip() or u.email


class LeadActivitySerializer(serializers.ModelSerializer):
    performed_by_name = serializers.SerializerMethodField()
    lead_name = serializers.SerializerMethodField()
    lead_phone = serializers.SerializerMethodField()
    lead_status = serializers.SerializerMethodField()
    branch_name = serializers.SerializerMethodField()

    class Meta:
        model = LeadActivity
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_performed_by_name(self, obj):
        u = obj.performed_by_user
        if not u:
            return 'System'
        return f"{u.first_name} {u.last_name}".strip() or u.email

    def get_lead_name(self, obj):
        if not obj.lead:
            return ''
        return f"{obj.lead.first_name} {obj.lead.last_name}".strip()

    def get_lead_phone(self, obj):
        return mask_phone_if_restricted(self.context.get('request'), obj.lead.phone_normalized) if (obj.lead and obj.lead.phone_normalized) else ''

    def get_lead_status(self, obj):
        return obj.lead.current_status if obj.lead else ''

    def get_branch_name(self, obj):
        if obj.lead and obj.lead.branch:
            return obj.lead.branch.name
        return ''


class IntakeQuestionOptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = IntakeQuestionOption
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']


class IntakeQuestionSerializer(serializers.ModelSerializer):
    options = IntakeQuestionOptionSerializer(many=True, read_only=True)

    class Meta:
        model = IntakeQuestion
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']


class IntakeFormSerializer(serializers.ModelSerializer):
    questions = IntakeQuestionSerializer(many=True, read_only=True)

    class Meta:
        model = IntakeForm
        fields = '__all__'
        read_only_fields = ['id', 'organization', 'created_at', 'updated_at']


class IntakeAnswerSerializer(serializers.ModelSerializer):
    question_text = serializers.CharField(source='question.question_text', read_only=True)
    is_sensitive = serializers.BooleanField(source='question.is_sensitive', read_only=True)

    class Meta:
        model = IntakeAnswer
        fields = '__all__'
        read_only_fields = ['id', 'created_at']


class IntakeSubmissionSerializer(serializers.ModelSerializer):
    form_name = serializers.CharField(source='intake_form.name', read_only=True)
    form_version = serializers.IntegerField(source='intake_form.version_number', read_only=True)
    order_number = serializers.CharField(source='order.order_number', read_only=True, allow_null=True)
    membership_number = serializers.CharField(source='membership.membership_number', read_only=True, allow_null=True)
    program_name = serializers.CharField(source='program.name', read_only=True, allow_null=True)
    submitted_by_name = serializers.CharField(source='submitted_by_user.display_name', read_only=True, allow_null=True)
    member_name = serializers.SerializerMethodField()
    branch = serializers.SerializerMethodField()
    branch_name = serializers.SerializerMethodField()
    answers = IntakeAnswerSerializer(many=True, read_only=True)

    class Meta:
        model = IntakeSubmission
        fields = '__all__'
        read_only_fields = ['id', 'created_at']

    def get_member_name(self, obj):
        if obj.user_profile:
            name = f"{obj.user_profile.first_name_snapshot or ''} {obj.user_profile.last_name_snapshot or ''}".strip()
            return name or obj.user_profile.member_number or "Member"
        if obj.lead:
            return f"{obj.lead.first_name or ''} {obj.lead.last_name or ''}".strip() or "Lead"
        return "Member"

    def get_branch(self, obj):
        if obj.user_profile and obj.user_profile.preferred_branch_id:
            return str(obj.user_profile.preferred_branch_id)
        if obj.lead and obj.lead.branch_id:
            return str(obj.lead.branch_id)
        return None

    def get_branch_name(self, obj):
        if obj.user_profile and obj.user_profile.preferred_branch:
            return obj.user_profile.preferred_branch.name
        if obj.lead and obj.lead.branch:
            return obj.lead.branch.name
        return None


class TrialBookingSerializer(serializers.ModelSerializer):
    lead_name = serializers.SerializerMethodField()
    lead_phone = serializers.SerializerMethodField()
    lead_email = serializers.SerializerMethodField()
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    trainer_name = serializers.SerializerMethodField()
    class_name = serializers.SerializerMethodField()
    program_name = serializers.SerializerMethodField()
    is_rescheduled = serializers.SerializerMethodField()
    occurrence_id = serializers.CharField(source='class_occurrence_id', read_only=True, allow_null=True)
    start_at = serializers.DateTimeField(source='scheduled_start', read_only=True)
    end_at = serializers.DateTimeField(source='scheduled_end', read_only=True)
    booking_date = serializers.SerializerMethodField()
    start_time = serializers.SerializerMethodField()
    end_time = serializers.SerializerMethodField()
    timezone = serializers.SerializerMethodField()
    trainer = serializers.SerializerMethodField()
    class_template_id = serializers.SerializerMethodField()
    logical_journey_id = serializers.SerializerMethodField()
    reschedules_used = serializers.SerializerMethodField()
    reschedules_remaining = serializers.SerializerMethodField()
    max_reschedules = serializers.SerializerMethodField()
    is_active_trial = serializers.SerializerMethodField()
    available_actions = serializers.SerializerMethodField()
    has_followup = serializers.SerializerMethodField()
    followup_id = serializers.SerializerMethodField()
    booked_by_name = serializers.SerializerMethodField()
    booking_through = serializers.SerializerMethodField()
    attendance_status = serializers.SerializerMethodField()
    conversion_status = serializers.SerializerMethodField()
    converted_package_name = serializers.SerializerMethodField()
    converted_sessions = serializers.SerializerMethodField()
    converted_amount_paid = serializers.SerializerMethodField()
    converted_package_display = serializers.SerializerMethodField()
    payment_mode = serializers.SerializerMethodField()
    payment_date = serializers.SerializerMethodField()

    class Meta:
        model = TrialBooking
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at', 'created_by_user']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from config.routers import get_tenant_db_alias
        request = self.context.get('request')
        alias = None
        if request:
            user = getattr(request, 'user', None)
            if user and hasattr(user, '_state'):
                alias = getattr(user._state, 'db', None)
        if not alias:
            alias = get_tenant_db_alias() or 'default'

        if alias and alias != 'default':
            from .models_org import Branch
            from .models_crm import Lead
            from .models_workforce import TrainerProfile
            if 'branch' in self.fields:
                self.fields['branch'].queryset = Branch.objects.using(alias).all()
            if 'lead' in self.fields:
                self.fields['lead'].queryset = Lead.objects.using(alias).all()
            if 'assigned_trainer_profile' in self.fields:
                self.fields['assigned_trainer_profile'].queryset = TrainerProfile.objects.using(alias).all()

    def create(self, validated_data):
        from config.routers import get_tenant_db_alias
        request = self.context.get('request')
        alias = None
        if request:
            user = getattr(request, 'user', None)
            if user and hasattr(user, '_state'):
                alias = getattr(user._state, 'db', None)
        if not alias:
            alias = get_tenant_db_alias() or 'default'

        instance = TrialBooking(**validated_data)
        instance.save(using=alias)
        return instance

    def _get_occurrence(self, obj):
        if not obj.class_occurrence_id:
            return None
        if hasattr(obj, '_cached_occ'):
            return obj._cached_occ
        alias = obj._state.db or 'default'
        from .models_classes import ClassOccurrence
        obj._cached_occ = ClassOccurrence.objects.using(alias).filter(
            id=obj.class_occurrence_id
        ).select_related('class_template__program').first()
        return obj._cached_occ

    def _get_branch_tz(self, obj):
        tz_name = getattr(obj.branch, 'timezone', None) or 'Asia/Kolkata'
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(tz_name)
        except Exception:
            return None

    def get_timezone(self, obj):
        return getattr(obj.branch, 'timezone', None) or 'Asia/Kolkata'

    def get_booking_date(self, obj):
        if not obj.scheduled_start:
            return None
        branch_tz = self._get_branch_tz(obj)
        dt = obj.scheduled_start.astimezone(branch_tz) if branch_tz else obj.scheduled_start
        return dt.strftime('%Y-%m-%d')

    def get_start_time(self, obj):
        if not obj.scheduled_start:
            return None
        branch_tz = self._get_branch_tz(obj)
        dt = obj.scheduled_start.astimezone(branch_tz) if branch_tz else obj.scheduled_start
        return dt.strftime('%H:%M')

    def get_end_time(self, obj):
        if not obj.scheduled_end:
            return None
        branch_tz = self._get_branch_tz(obj)
        dt = obj.scheduled_end.astimezone(branch_tz) if branch_tz else obj.scheduled_end
        return dt.strftime('%H:%M')

    def get_trainer(self, obj):
        return self.get_trainer_name(obj)

    def get_class_template_id(self, obj):
        occ = self._get_occurrence(obj)
        if occ and occ.class_template_id:
            return str(occ.class_template_id)
        return None

    def get_lead_name(self, obj):
        if not obj.lead:
            return ''
        return f"{obj.lead.first_name} {obj.lead.last_name}".strip()

    def get_lead_phone(self, obj):
        return mask_phone_if_restricted(self.context.get('request'), obj.lead.phone_normalized) if (obj.lead and obj.lead.phone_normalized) else ''

    def get_lead_email(self, obj):
        return obj.lead.email_normalized if obj.lead else ''

    def get_booked_by_name(self, obj: TrialBooking) -> Optional[str]:
        """Return the display name of the executive who booked this trial, if any."""
        return format_tenant_user_display(obj.created_by_user)

    def _get_enrichment(self, obj: TrialBooking) -> dict:
        enrichment_map = self.context.get('trial_enrichment_map')
        if enrichment_map is not None and str(obj.id) in enrichment_map:
            return enrichment_map[str(obj.id)]
        if hasattr(obj, '_cached_enrichment'):
            return obj._cached_enrichment
        alias = getattr(getattr(obj, '_state', None), 'db', None) or 'default'
        from .services_crm_trials_enrichment import build_trial_enrichment_map
        obj._cached_enrichment = build_trial_enrichment_map([obj], alias).get(str(obj.id), {})
        return obj._cached_enrichment

    def get_booking_through(self, obj: TrialBooking) -> str:
        return self._get_enrichment(obj).get('booking_through', 'System')

    def get_attendance_status(self, obj: TrialBooking) -> Optional[str]:
        return self._get_enrichment(obj).get('attendance_status')

    def get_conversion_status(self, obj: TrialBooking) -> Optional[str]:
        return self._get_enrichment(obj).get('conversion_status')

    def get_converted_package_name(self, obj: TrialBooking) -> Optional[str]:
        return self._get_enrichment(obj).get('converted_package_name')

    def get_converted_sessions(self, obj: TrialBooking) -> Optional[str]:
        return self._get_enrichment(obj).get('converted_sessions')

    def get_converted_amount_paid(self, obj: TrialBooking) -> Optional[str]:
        return self._get_enrichment(obj).get('converted_amount_paid')

    def get_converted_package_display(self, obj: TrialBooking) -> Optional[str]:
        return self._get_enrichment(obj).get('converted_package_display')

    def get_payment_mode(self, obj: TrialBooking) -> Optional[str]:
        return self._get_enrichment(obj).get('payment_mode')

    def get_payment_date(self, obj: TrialBooking) -> Optional[str]:
        return self._get_enrichment(obj).get('payment_date')

    def get_trainer_name(self, obj):
        tp = obj.assigned_trainer_profile
        if not tp:
            occ = self._get_occurrence(obj)
            if occ:
                ta = occ.trainer_assignments.filter(status='ASSIGNED', trainer_role='LEAD').first() or occ.trainer_assignments.filter(status='ASSIGNED').first()
                if ta and ta.trainer_profile:
                    tp = ta.trainer_profile
        if not tp:
            return 'Unassigned'
        ep = getattr(tp, 'employee_profile', None)
        if ep:
            up = getattr(ep, 'user_profile', None)
            if up:
                fn = up.first_name_snapshot or (up.user.first_name if getattr(up, 'user', None) else '')
                ln = up.last_name_snapshot or (up.user.last_name if getattr(up, 'user', None) else '')
                full = f"{fn} {ln}".strip()
                if full:
                    return full
        return getattr(tp, 'trainer_code', 'Trainer')

    def get_class_name(self, obj):
        occ = self._get_occurrence(obj)
        if occ and occ.class_template:
            return occ.class_template.name
        return obj.trial_type or 'General Trial'

    def get_program_name(self, obj):
        occ = self._get_occurrence(obj)
        if occ and occ.class_template and occ.class_template.program:
            return occ.class_template.program.name
        return obj.lead.interested_program.name if (obj.lead and obj.lead.interested_program) else None

    def get_is_rescheduled(self, obj):
        alias = obj._state.db or 'default'
        return TrialBooking.objects.using(alias).filter(rescheduled_from=obj).exists()

    def _get_stats(self, obj):
        if hasattr(obj, '_cached_journey_stats'):
            return obj._cached_journey_stats
        alias = obj._state.db or 'default'
        from .services_crm import CRMLeadService
        obj._cached_journey_stats = CRMLeadService.get_journey_stats(obj, db_alias=alias)
        return obj._cached_journey_stats

    def get_logical_journey_id(self, obj):
        return self._get_stats(obj).get('root_id', str(obj.id))

    def get_reschedules_used(self, obj):
        return self._get_stats(obj).get('reschedules_used', 0)

    def get_reschedules_remaining(self, obj):
        return self._get_stats(obj).get('reschedules_remaining', 0)

    def get_max_reschedules(self, obj):
        return self._get_stats(obj).get('max_reschedules', 1)

    def get_is_active_trial(self, obj):
        alias = obj._state.db or 'default'
        if obj.status in ['CANCELLED', 'DECLINED', 'RESCHEDULED']:
            return False
        if obj.confirmation_status in ['CANCELLED', 'DECLINED']:
            return False
        has_active_child = TrialBooking.objects.using(alias).filter(
            rescheduled_from=obj,
            status__in=['BOOKED', 'CONFIRMED', 'SCHEDULED']
        ).exclude(confirmation_status__in=['CANCELLED', 'DECLINED']).exists()
        return not has_active_child

    def get_available_actions(self, obj):
        alias = obj._state.db or 'default'
        status = obj.status
        conf_status = obj.confirmation_status
        is_active = self.get_is_active_trial(obj)

        if status in ['CANCELLED', 'RESCHEDULED'] or conf_status in ['CANCELLED', 'DECLINED'] or not is_active:
            can_reschedule = False
            can_cancel = False
            can_confirm = False
            can_request_reschedule = False
            can_mark_attended = False
            can_mark_no_show = False
        else:
            can_confirm = (status == 'BOOKED' and conf_status != 'CONFIRMED')
            can_request_reschedule = (status == 'BOOKED' and conf_status != 'RESCHEDULE_REQUESTED')
            stats = self._get_stats(obj)
            can_reschedule = (status not in ['ATTENDED', 'NO_SHOW']) and (stats.get('reschedules_remaining', 0) > 0)
            can_cancel = (status not in ['ATTENDED'])

            # Attendance actions: available once the scheduled session window opens or class has occurred
            now = timezone.now()
            from datetime import timedelta
            has_started = bool(obj.scheduled_start and now >= (obj.scheduled_start - timedelta(minutes=30)))
            can_mark_attended = has_started and (status != 'ATTENDED')
            can_mark_no_show = has_started and (status != 'NO_SHOW')

        from .services_crm import CRMLeadService
        can_book_new_trial, _ = CRMLeadService.resolve_trial_booking_policy(
            lead=obj.lead,
            branch=obj.branch,
            db_alias=alias,
        )
        from .models_crm import LeadConversion
        lead_is_converted = bool(
            obj.lead and (
                obj.lead.current_status in ('CONVERTED', 'DEAL_DONE', 'SUBSCRIBED') or
                getattr(obj.lead, 'converted_user_profile', None) or
                LeadConversion.objects.using(alias).filter(lead=obj.lead).exists()
            )
        )
        if lead_is_converted:
            can_book_new_trial = False

        can_convert_member = bool(
            obj.lead and
            obj.lead.current_status not in ['LOST', 'NOT_INTERESTED', 'CONVERTED', 'DEAL_DONE', 'SUBSCRIBED'] and
            not lead_is_converted
        )

        return {
            'can_mark_attended': can_mark_attended,
            'can_mark_no_show': can_mark_no_show,
            'can_reschedule': can_reschedule,
            'can_cancel': can_cancel,
            'can_confirm': can_confirm,
            'can_request_reschedule': can_request_reschedule,
            'can_book_new_trial': can_book_new_trial,
            'can_convert_member': can_convert_member,
        }

    def get_has_followup(self, obj):
        alias = obj._state.db or 'default'
        from .models_crm import SalesFollowupTask
        return SalesFollowupTask.objects.using(alias).filter(
            Q(external_reference__in=[f"TRIAL_ATTENDED_{obj.id}", f"TRIAL_NOSHOW_{obj.id}"]) |
            Q(lead_id=obj.lead_id)
        ).exists()

    def get_followup_id(self, obj):
        alias = obj._state.db or 'default'
        from .models_crm import SalesFollowupTask
        task = SalesFollowupTask.objects.using(alias).filter(
            Q(external_reference__in=[f"TRIAL_ATTENDED_{obj.id}", f"TRIAL_NOSHOW_{obj.id}"]) |
            Q(lead_id=obj.lead_id, task_type='TRIAL_FOLLOWUP')
        ).order_by('-created_at').first()
        if not task:
            task = SalesFollowupTask.objects.using(alias).filter(
                lead_id=obj.lead_id
            ).order_by('-created_at').first()
        return str(task.id) if task else None


class TrialStatusHistorySerializer(serializers.ModelSerializer):
    class Meta:
        model = TrialStatusHistory
        fields = '__all__'
        read_only_fields = ['id', 'created_at']


class LeadConversionSerializer(serializers.ModelSerializer):
    lead_name = serializers.SerializerMethodField()

    class Meta:
        model = LeadConversion
        fields = '__all__'
        read_only_fields = ['id', 'created_at']

    def get_lead_name(self, obj):
        return f"{obj.lead.first_name} {obj.lead.last_name}".strip()


class SalesFollowupTaskSerializer(serializers.ModelSerializer):
    assigned_to_name = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()
    lead_name = serializers.SerializerMethodField()
    lead_phone = serializers.SerializerMethodField()
    lead_email = serializers.SerializerMethodField()
    lead_status = serializers.SerializerMethodField()
    branch_id = serializers.SerializerMethodField()
    branch_name = serializers.SerializerMethodField()
    is_overdue = serializers.SerializerMethodField()
    last_activity = serializers.SerializerMethodField()
    assigned_to_user = serializers.PrimaryKeyRelatedField(
        queryset=TenantUser.objects.all(), required=False, allow_null=True
    )

    class Meta:
        model = SalesFollowupTask
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at', 'created_by_user']

    def validate_priority(self, value):
        if value == 'MEDIUM':
            return 'NORMAL'
        return value

    def validate_assigned_to_user(self, value):
        if value:
            if getattr(value, 'status', None) == 'INACTIVE' or not getattr(value, 'is_active', True):
                raise serializers.ValidationError("Cannot assign tasks to an inactive agent.")
        return value

    def get_assigned_to_name(self, obj):
        u = obj.assigned_to_user
        if not u:
            return 'Unassigned'
        return f"{u.first_name} {u.last_name}".strip() or u.email

    def get_created_by_name(self, obj):
        u = obj.created_by_user
        if not u:
            return 'System'
        return f"{u.first_name} {u.last_name}".strip() or u.email

    def get_lead_name(self, obj):
        if not obj.lead:
            return ''
        return f"{obj.lead.first_name} {obj.lead.last_name}".strip()

    def get_lead_phone(self, obj):
        return mask_phone_if_restricted(self.context.get('request'), obj.lead.phone_normalized) if (obj.lead and obj.lead.phone_normalized) else ''

    def get_lead_email(self, obj):
        return obj.lead.email_normalized if obj.lead else ''

    def get_booked_by_name(self, obj: TrialBooking) -> Optional[str]:
        """Return the display name of the executive who booked this trial, if any."""
        return format_tenant_user_display(obj.created_by_user)

    def get_lead_status(self, obj):
        return obj.lead.current_status if obj.lead else ''

    def get_branch_id(self, obj):
        if obj.lead and obj.lead.branch_id:
            return str(obj.lead.branch_id)
        return None

    def get_branch_name(self, obj):
        if obj.lead and obj.lead.branch:
            return obj.lead.branch.name
        return ''

    def get_is_overdue(self, obj):
        if obj.status in ('PENDING', 'IN_PROGRESS') and obj.due_at:
            return obj.due_at < timezone.now()
        return False

    def get_last_activity(self, obj):
        if not obj.lead_id:
            return None
        alias = getattr(getattr(obj, '_state', None), 'db', None) or 'default'
        latest = LeadActivity.objects.using(alias).filter(lead=obj.lead).order_by('-activity_at').first()
        if not latest:
            return None
        return {
            'activity_type': latest.activity_type,
            'outcome': latest.outcome,
            'activity_at': latest.activity_at.isoformat() if latest.activity_at else None,
        }


class CRMStageSlaPolicySerializer(serializers.ModelSerializer):
    class Meta:
        model = CRMStageSlaPolicy
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at', 'organization']


class CRMTrialReminderPolicySerializer(serializers.ModelSerializer):
    class Meta:
        model = CRMTrialReminderPolicy
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at', 'organization']


class CRMAttentionPolicySerializer(serializers.ModelSerializer):
    class Meta:
        model = CRMAttentionPolicy
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at', 'organization']


class CRMAgentAssignmentConfigSerializer(serializers.ModelSerializer):
    class Meta:
        model = CRMAgentAssignmentConfig
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at', 'organization']


class InAppNotificationSerializer(serializers.ModelSerializer):
    class Meta:
        from .models_govern import InAppNotification
        model = InAppNotification
        fields = [
            'id',
            'organization',
            'user',
            'notification_type',
            'title',
            'message',
            'data',
            'deep_link',
            'is_read',
            'read_at',
            'idempotency_key',
            'created_at',
        ]
        read_only_fields = ['id', 'organization', 'user', 'created_at']


class CRMStageAutomationRuleSerializer(serializers.ModelSerializer):
    trigger_event_display = serializers.CharField(source='get_trigger_event_display', read_only=True)
    from_stage_display = serializers.CharField(source='get_from_stage_display', read_only=True)
    to_stage_display = serializers.CharField(source='get_to_stage_display', read_only=True)

    class Meta:
        model = CRMStageAutomationRule
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at', 'organization']

