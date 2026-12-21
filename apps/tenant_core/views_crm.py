"""
apps/tenant_core/views_crm.py — ViewSets for Layer 2 Module B: CRM, Leads, Trials & Sales

Endpoints:
- LeadSourceViewSet: /api/v1/tenant/lead-sources/
- LeadViewSet: /api/v1/tenant/leads/
  + transition-status (detail=True, POST)
  + assign (detail=True, POST)
  + book-trial (detail=True, POST)
- LeadStatusHistoryViewSet: /api/v1/tenant/lead-status-history/
- LeadAssignmentViewSet: /api/v1/tenant/lead-assignments/
- LeadNoteViewSet: /api/v1/tenant/lead-notes/
- LeadActivityViewSet: /api/v1/tenant/lead-activities/
- IntakeFormViewSet: /api/v1/tenant/intake-forms/
  + submit (detail=True, POST)
- IntakeQuestionViewSet: /api/v1/tenant/intake-questions/
- IntakeQuestionOptionViewSet: /api/v1/tenant/intake-question-options/
- IntakeSubmissionViewSet: /api/v1/tenant/intake-submissions/
- TrialBookingViewSet: /api/v1/tenant/trial-bookings/
  + transition-status (detail=True, POST)
- TrialStatusHistoryViewSet: /api/v1/tenant/trial-status-history/
- LeadConversionViewSet: /api/v1/tenant/lead-conversions/
- SalesFollowupTaskViewSet: /api/v1/tenant/sales-followup-tasks/
"""

import logging
from decimal import Decimal
from rest_framework import viewsets, filters, status, serializers
from rest_framework.decorators import action
from rest_framework.response import Response
import re
from typing import Optional, Set
from django.db.models import Q, Count
from django.utils import timezone
from django.utils.dateparse import parse_datetime, parse_date
from django.shortcuts import get_object_or_404
from django.core.exceptions import ValidationError
from rest_framework.exceptions import PermissionDenied
from config.routers import get_tenant_db_alias, set_tenant_db_alias

from .models_org import Organization, Branch
from .models_users import TenantUser
from .models_workforce import TrainerProfile
from .models_govern import InAppNotification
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
    CRMStageSlaPolicy,
    CRMTrialReminderPolicy,
    CRMAgentAssignmentConfig,
    LeadAttribution,
    CRMStageAutomationRule,
    CallSession,
)
from .serializers_crm import (
    LeadSourceSerializer,
    LeadSerializer,
    LeadAttributionSerializer,
    LeadStatusHistorySerializer,
    LeadAssignmentSerializer,
    LeadNoteSerializer,
    LeadActivitySerializer,
    IntakeFormSerializer,
    IntakeQuestionSerializer,
    IntakeQuestionOptionSerializer,
    IntakeSubmissionSerializer,
    IntakeAnswerSerializer,
    TrialBookingSerializer,
    TrialStatusHistorySerializer,
    LeadConversionSerializer,
    SalesFollowupTaskSerializer,
    CRMStageSlaPolicySerializer,
    CRMTrialReminderPolicySerializer,
    CRMAttentionPolicySerializer,
    CRMAgentAssignmentConfigSerializer,
    InAppNotificationSerializer,
    CRMStageAutomationRuleSerializer,
)
from .models_attention import CRMAttentionPolicy
from .models_communication import CommunicationMessage, CommunicationStatusEvent
from .serializers_communication import (
    CommunicationMessageSerializer,
    CommunicationSendInputSerializer,
    CommunicationChannelStatusSerializer,
)
from .communication.service import CommunicationService, ConsentViolationError
from .communication.registry import CommunicationProviderRegistry
from .services_crm import CRMLeadService
from .services_reliability import record_business_audit
from .permissions import RequireActiveTenantAndOrg, TenantRBACPermission

logger = logging.getLogger(__name__)


def _get_db(request):
    alias = (
        get_tenant_db_alias()
        or getattr(getattr(request, 'user', None), '_db_alias', None)
        or getattr(request, '_tenant_db_alias', None)
        or 'default'
    )
    if alias and alias != 'default':
        set_tenant_db_alias(alias)
    return alias


def _get_org(request):
    org = getattr(request, 'organization', None)
    if not org:
        user = getattr(request, 'user', None)
        if user and hasattr(user, 'organization') and user.organization:
            return user.organization
        alias = _get_db(request)
        if user and getattr(user, 'organization_id', None):
            return Organization.objects.using(alias).filter(id=user.organization_id).first()
        return Organization.objects.using(alias).filter(status='ACTIVE').order_by('created_at').first()
    return org


def get_user_effective_branch_ids(user, db_alias: str = 'default') -> Optional[Set[str]]:
    """
    Derives the effective permitted branch IDs for the user based on active RoleAssignments,
    role scopes, and UserBranch records.
    Returns:
        None: Organization-wide access (all branches permitted)
        Set[str]: Exact set of branch UUID strings the user is permitted to access
    """
    if not user or not getattr(user, 'is_authenticated', False) or getattr(user, 'is_superuser', False):
        return None

    from .models_rbac import RoleAssignment
    from .models_users import UserBranch

    assignments = list(
        RoleAssignment.objects.using(db_alias)
        .filter(user=user, is_active=True)
        .select_related('role', 'branch')
    )

    if not assignments:
        ub_ids = set(
            str(b) for b in UserBranch.objects.using(db_alias)
            .filter(user=user, is_active=True)
            .values_list('branch_id', flat=True)
            if b
        )
        if ub_ids:
            return ub_ids
        return None

    # If any active assignment has ORG scope, user has org-wide scope
    for ra in assignments:
        if ra.role and ra.role.is_active:
            if (
                getattr(ra, 'scope_type', '') in ('ORGANIZATION', 'ALL')
                or getattr(ra.role, 'scope', '') == 'ORG'
                or (ra.branch_id is None and getattr(ra, 'scope_type', 'ORGANIZATION') != 'BRANCH')
            ):
                return None

    permitted = set()
    for ra in assignments:
        if ra.role and ra.role.is_active:
            if ra.branch_id:
                permitted.add(str(ra.branch_id))

    # Also merge UserBranch records
    for bid in UserBranch.objects.using(db_alias).filter(user=user, is_active=True).values_list('branch_id', flat=True):
        if bid:
            permitted.add(str(bid))

    return permitted


class LeadSourceViewSet(viewsets.ModelViewSet):
    serializer_class = LeadSourceSerializer
    pagination_class = None
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    permission_action_map = {
        'create': 'crm.settings.edit',
        'update': 'crm.settings.edit',
        'partial_update': 'crm.settings.edit',
        'destroy': 'crm.settings.edit',
        'activate': 'crm.settings.edit',
        'deactivate': 'crm.settings.edit',
    }
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['code', 'name', 'source_type']
    ordering = ['name']

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        qs = LeadSource.objects.using(alias).all()
        if org:
            qs = qs.filter(organization=org)
            if not qs.exists():
                default_sources = [
                    ('WALK_IN', 'Walk In', 'WALK_IN'),
                    ('WEBSITE', 'Website', 'WEBSITE'),
                    ('META', 'Instagram / Meta', 'META'),
                    ('GOOGLE', 'Google Search', 'GOOGLE'),
                    ('WHATSAPP', 'WhatsApp Inquiry', 'WHATSAPP'),
                    ('PHONE', 'Phone Call', 'PHONE'),
                    ('REFERRAL', 'Member Referral', 'REFERRAL'),
                    ('CORPORATE', 'Corporate Tie-up', 'OTHER'),
                    ('CAMPAIGN', 'Marketing Campaign', 'CAMPAIGN'),
                    ('OTHER', 'Other / Unknown', 'OTHER'),
                ]
                for code, name, stype in default_sources:
                    LeadSource.objects.using(alias).get_or_create(
                        organization=org,
                        code=code,
                        defaults={'name': name, 'source_type': stype, 'status': 'ACTIVE'},
                    )
                qs = LeadSource.objects.using(alias).filter(organization=org)
        status_val = self.request.query_params.get('status')
        if status_val:
            qs = qs.filter(status=status_val)
        active_only = self.request.query_params.get('active_only')
        if active_only and str(active_only).lower() in ('true', '1'):
            qs = qs.filter(status='ACTIVE')
        return qs

    def perform_create(self, serializer):
        org = _get_org(self.request)
        alias = _get_db(self.request)
        if not serializer.validated_data.get('source_type'):
            serializer.validated_data['source_type'] = 'OTHER'
        code = serializer.validated_data.get('code')
        name = serializer.validated_data.get('name', '').strip()
        if not code:
            base_code = re.sub(r'[^A-Z0-9]+', '_', name.upper()).strip('_') or 'SOURCE'
            unique_code = base_code
            counter = 1
            while LeadSource.objects.using(alias).filter(organization=org, code=unique_code).exists():
                unique_code = f"{base_code}_{counter}"
                counter += 1
            serializer.validated_data['code'] = unique_code
        instance = serializer.save(organization=org)
        record_business_audit(
            organization=org,
            module='crm',
            action_code='CRM_LEAD_SOURCE_CREATED',
            entity_type='LeadSource',
            entity_id=instance.id,
            actor_user=self.request.user if (hasattr(self.request, 'user') and getattr(self.request.user, 'is_authenticated', False) and hasattr(self.request.user, 'organization_id')) else None,
            metadata={'code': instance.code, 'name': instance.name, 'source_type': instance.source_type},
            db_alias=alias,
        )

    def perform_update(self, serializer):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        old_status = serializer.instance.status
        instance = serializer.save()
        action_code = 'CRM_LEAD_SOURCE_UPDATED'
        if old_status != instance.status:
            action_code = 'CRM_LEAD_SOURCE_ACTIVATED' if instance.status == 'ACTIVE' else 'CRM_LEAD_SOURCE_DEACTIVATED'
        record_business_audit(
            organization=org,
            module='crm',
            action_code=action_code,
            entity_type='LeadSource',
            entity_id=instance.id,
            actor_user=self.request.user if (hasattr(self.request, 'user') and getattr(self.request.user, 'is_authenticated', False) and hasattr(self.request.user, 'organization_id')) else None,
            metadata={'code': instance.code, 'name': instance.name, 'status': instance.status},
            db_alias=alias,
        )

    def destroy(self, request, *args, **kwargs):
        alias = _get_db(request)
        instance = self.get_object()
        # Reject deletion with 400 if historical lead references exist
        if Lead.objects.using(alias).filter(lead_source=instance).exists():
            return Response(
                {'error': 'Permanent deletion of lead sources is not permitted as historical references exist. Please deactivate the lead source instead.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Soft-deactivate to preserve audit trail and references
        instance.status = 'INACTIVE'
        instance.save(using=alias, update_fields=['status', 'updated_at'])
        org = _get_org(request)
        record_business_audit(
            organization=org,
            module='crm',
            action_code='CRM_LEAD_SOURCE_DEACTIVATED',
            entity_type='LeadSource',
            entity_id=instance.id,
            actor_user=getattr(request, 'user', None),
            metadata={'code': instance.code, 'name': instance.name, 'status': 'INACTIVE'},
            db_alias=alias,
        )
        return Response({'status': 'INACTIVE', 'message': 'Lead source deactivated successfully.'}, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='activate')
    def activate(self, request, pk=None):
        instance = self.get_object()
        instance.status = 'ACTIVE'
        instance.save(using=_get_db(request), update_fields=['status', 'updated_at'])
        alias = _get_db(request)
        org = _get_org(request)
        record_business_audit(
            organization=org,
            module='crm',
            action_code='CRM_LEAD_SOURCE_ACTIVATED',
            entity_type='LeadSource',
            entity_id=instance.id,
            actor_user=getattr(request, 'user', None),
            metadata={'code': instance.code, 'name': instance.name, 'status': 'ACTIVE'},
            db_alias=alias,
        )
        return Response({'status': 'ACTIVE', 'message': 'Lead source activated successfully.'}, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='deactivate')
    def deactivate(self, request, pk=None):
        return self.destroy(request, pk=pk)


from rest_framework.pagination import PageNumberPagination


class ConfigurablePageNumberPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 1000



MY_DAY_CLOSED_STATUSES = ['CONVERTED', 'DEAL_DONE', 'SUBSCRIBED', 'LOST', 'NOT_INTERESTED']
MY_DAY_CONTACT_TYPES = ['CALL', 'WHATSAPP', 'EMAIL', 'VISIT', 'MEETING', 'FOLLOW_UP', 'PAYMENT_LINK']


def my_day_bucket_q(bucket, now=None):
    """Q for a rep's My Day list (applied to their own open leads):
    NOT_CONTACTED: enquired in the last 30 days and nobody has called/messaged them since that enquiry
    DUE_TODAY:     a follow-up due today
    OVERDUE:       a follow-up due before today, or a first-response deadline missed in the last 7 days
    TRIALS:        a trial today, or a past trial still not marked attended / no-show
    ALL:           any of the above"""
    from datetime import datetime, timedelta
    from django.db.models import Exists, OuterRef
    from django.db.models.functions import Coalesce
    from .models_crm import LeadActivity, CallSession, TrialBooking
    now = now or timezone.now()
    today = timezone.localdate()
    day_start = timezone.make_aware(datetime.combine(today, datetime.min.time()))
    day_end = day_start + timedelta(days=1)
    last_enq = Coalesce(OuterRef('last_inquiry_at'), OuterRef('created_at'))
    contacted = (Exists(LeadActivity.objects.filter(lead=OuterRef('pk'), activity_type__in=MY_DAY_CONTACT_TYPES,
                                                    activity_at__gte=last_enq))
                 | Exists(CallSession.objects.filter(lead=OuterRef('pk'), started_at__gte=last_enq)))
    q_new = Q(_my_enquiry_at__gte=now - timedelta(days=30)) & ~Q(_my_contacted=True)
    q_due = Q(followup_tasks__status='PENDING', followup_tasks__due_at__gte=day_start, followup_tasks__due_at__lt=day_end)
    q_over = (Q(followup_tasks__status='PENDING', followup_tasks__due_at__lt=day_start)
              | Q(response_sla_status='BREACHED', _my_enquiry_at__gte=now - timedelta(days=7)))
    q_trial = Q(_my_trial=True)
    trial_open = TrialBooking.objects.filter(lead=OuterRef('pk'), status__in=['BOOKED', 'CONFIRMED', 'SCHEDULED']).exclude(
        confirmation_status__in=['CANCELLED', 'DECLINED'])
    annotations = {
        '_my_enquiry_at': Coalesce('last_inquiry_at', 'created_at'),
        '_my_contacted': contacted,
        '_my_trial': Exists(trial_open.filter(scheduled_start__lt=day_end, scheduled_start__gte=now - timedelta(days=30))),
    }
    bucket = (bucket or 'ALL').upper()
    q = {'NEW': q_new, 'NOT_CONTACTED': q_new, 'DUE_TODAY': q_due, 'OVERDUE': q_over, 'TRIALS': q_trial}.get(
        bucket, q_new | q_due | q_over | q_trial)
    return annotations, q


def my_day_queryset(qs, user, bucket):
    annotations, q = my_day_bucket_q(bucket)
    qs = qs.filter(assigned_sales_user=user).exclude(current_status__in=MY_DAY_CLOSED_STATUSES)
    return qs.annotate(**annotations).filter(q).distinct()


LEAD_CLOSED_STATUSES = ['CONVERTED', 'DEAL_DONE', 'SUBSCRIBED', 'LOST', 'NOT_INTERESTED', 'DEAL_FAILED', 'ARCHIVED']


def superseded_member_lead_ids(alias):
    """Converted leads whose person has an open lead (linked as existing member, or same phone and
    first name). Small set; worked out in one query and cached for 5 minutes."""
    from django.core.cache import cache
    from django.db import connections
    key = f'crm:superseded_member_leads:{alias}'
    ids = cache.get(key)
    if ids is not None:
        return ids
    closed = tuple(LEAD_CLOSED_STATUSES)
    conv = "(c.current_status in ('CONVERTED','DEAL_DONE','SUBSCRIBED') or c.converted_user_profile_id is not null)"
    opn = "o.converted_user_profile_id is null and o.current_status not in %s and o.id <> c.id and o.organization_id = c.organization_id"
    sql = f"""
        select c.id from {Lead._meta.db_table} c join {Lead._meta.db_table} o
          on o.existing_member_profile_id = c.converted_user_profile_id
         where {conv} and {opn}
        union
        select c.id from {Lead._meta.db_table} c join {Lead._meta.db_table} o
          on o.phone_normalized = c.phone_normalized
         and lower(split_part(o.first_name, ' ', 1)) = lower(split_part(c.first_name, ' ', 1))
         where {conv} and {opn} and coalesce(c.phone_normalized, '') <> ''
    """
    try:
        with connections[alias].cursor() as cur:
            cur.execute(sql, [closed, closed])
            ids = [r[0] for r in cur.fetchall()]
    except Exception:
        logger.exception('superseded member leads lookup failed')
        return []
    cache.set(key, ids, 300)
    return ids


def hide_superseded_member_leads(qs, alias):
    """One row per person in the leads list: when a member (converted lead) enquires again, the open
    enquiry lead is the one staff work, so the old converted lead is left out of the list while that
    enquiry is open. It still opens directly and still shows under the Converted filter."""
    ids = superseded_member_lead_ids(alias)
    return qs.exclude(id__in=ids) if ids else qs


class LeadViewSet(viewsets.ModelViewSet):
    serializer_class = LeadSerializer
    pagination_class = ConfigurablePageNumberPagination
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        lead = serializer.instance
        alias = _get_db(request)

        response_data = dict(LeadSerializer(lead).data)
        is_duplicate = getattr(lead, 'is_duplicate_intake', False)
        if is_duplicate:
            response_data['is_duplicate'] = True
            response_data['deduplicated'] = True

        # Auto-provision TenantUser & UserProfile for this lead and return JWT tokens for seamless checkout
        try:
            from django.db import models
            from apps.tenant_core.models_users import TenantUser
            from apps.tenant_core.models_workforce import UserProfile
            from apps.tenant_core.models_rbac import Role, RoleAssignment
            from apps.master.models_tenant import Tenant
            from apps.authentication.views import _build_tenant_token
            import uuid

            email = lead.email_normalized
            phone = lead.phone_normalized
            user = None
            user_created = False
            if email or phone:
                user = TenantUser.objects.using(alias).filter(
                    (models.Q(email__iexact=email) if email else models.Q(pk=None)) |
                    (models.Q(phone=phone) if phone else models.Q(pk=None))
                ).first()

            if not user and (email or phone):
                base_username = email.split('@')[0] if email else f"lead_{uuid.uuid4().hex[:6]}"
                username = base_username
                idx = 1
                while TenantUser.objects.using(alias).filter(username__iexact=username).exists():
                    username = f"{base_username}_{idx}"
                    idx += 1

                user = TenantUser(
                    organization=lead.organization,
                    username=username,
                    email=email or f"lead_{phone}@sweat.internal",
                    phone=phone or '',
                    first_name=lead.first_name,
                    last_name=lead.last_name or '',
                    display_name=f"{lead.first_name} {lead.last_name}".strip(),
                    home_branch=lead.branch,
                    user_type='LEAD',
                    status='ACTIVE',
                    is_login_allowed=True,
                )
                user.set_password(f"Sweat@{uuid.uuid4().hex[:8]}")
                user.save(using=alias)
                user_created = True

                # FIX [LEAD-ROLE]: Assign LEAD role, not MEMBER, on lead intake.
                # A person becomes a MEMBER only after a confirmed program purchase
                # via LeadConversionService.execute_conversion(). Assigning MEMBER
                # here granted premature member-level RBAC to every new enquiry.
                lead_role = Role.objects.using(alias).filter(code='LEAD').first()
                if lead_role:
                    RoleAssignment.objects.using(alias).get_or_create(
                        user=user,
                        role=lead_role,
                        defaults={'branch': lead.branch, 'is_active': True}
                    )

            # FIX [LEAD-CONV-PROFILE]: Do NOT link converted_user_profile on lead intake.
            # converted_user_profile is the definitive marker of a completed commercial
            # conversion. Setting it here — just because an existing TenantUser/UserProfile
            # was matched by phone or email — caused every returning enquiry to appear as a
            # fully Converted Member in the UI (member badge, disabled Call button, hidden
            # "Convert to Member" action). The correct place to set this FK is exclusively
            # inside LeadConversionService.execute_conversion() after payment is confirmed.

            # START [SEC-LEAD-TOKEN]
            # WHY: LeadViewSet.create() is AllowAny; returning tokens for pre-existing TenantUsers allows unauthenticated token harvesting for staff/member accounts.
            # FIXES: Restricts token issuance strictly to newly created TenantUsers provisioned in this request.
            # IMPACT: Pre-existing users matched during intake do not receive auth tokens in the 201 response.
            if user and user_created:
                req_slug = getattr(request, 'tenant_slug', None) or 'sweat'
                tenant = getattr(request, 'tenant', None) or Tenant.objects.using('default').filter(slug=req_slug, status='ACTIVE').first()
                if not tenant and 'test' in sys.argv:
                    tenant = Tenant.objects.using('default').filter(status='ACTIVE').first()

                if tenant:
                    tokens = _build_tenant_token(user, tenant, alias)
                    auth_dict = {
                        'access': str(tokens.access_token),
                        'refresh': str(tokens),
                    }
                    response_data['auth'] = auth_dict
                    response_data['tokens'] = auth_dict
                    response_data['user'] = {
                        'id': str(user.id),
                        'email': user.email,
                        'user_type': user.user_type,
                        'role_code': user.user_type,
                    }
            elif user:
                logger.info("Matched existing TenantUser for lead %s; withholding tokens on intake.", getattr(lead, 'id', None))
            # END [SEC-LEAD-TOKEN]
        except Exception as e:
            logger.warning("Could not auto-provision JWT for lead %s: %s", getattr(lead, 'id', None), e)

        status_code = status.HTTP_200_OK if is_duplicate else status.HTTP_201_CREATED
        return Response(response_data, status=status_code, headers=headers)

    def get_permissions(self):
        if self.action == 'create':
            # Keep lead creation open so normal users who sign up / submit forms from the app or website can register as leads
            from rest_framework.permissions import AllowAny
            return [AllowAny()]
        return [permission() for permission in self.permission_classes]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    permission_action_map = {
        'create': 'crm.leads.create',
        'update': 'crm.leads.edit',
        'partial_update': 'crm.leads.edit',
        'destroy': 'crm.leads.delete',
        'transition_status': 'crm.leads.edit',
        'assign': 'crm.leads.edit',
        'book_trial': 'crm.leads.edit',
        'call': 'crm.leads.edit',
        'voice_consent': 'crm.leads.edit',
        'metadata': 'crm.leads.view',
        'summary_metrics': 'crm.leads.view',
        'summary_metrics_underscore': 'crm.leads.view',
        'offers': 'crm.leads.view',
        'eligible_agents': 'crm.leads.view',
        'eligible_assignees': 'crm.leads.view',
        'search_referrers': 'crm.leads.view',
        'check_duplicates': 'crm.leads.view',
        'timeline': 'crm.leads.view',
        'attributions': 'crm.leads.view',
        'activities': 'crm.leads.view',
        'followups': 'crm.leads.view',
        'attention': 'crm.leads.view',
        'attention_metrics': 'crm.leads.view',
        'next_action': 'crm.leads.view',
        'scan_sla_breaches': 'crm.leads.edit',
        'conversion_eligibility': 'crm.leads.convert',
        'conversion_quote': 'crm.leads.convert',
        'convert': 'crm.leads.convert',
        'export_excel': 'crm.leads.view',
    }
    action_alternative_permissions = {
        'conversion_eligibility': ['crm.leads.edit'],
        'conversion_quote': ['crm.leads.edit'],
        'convert': ['crm.leads.edit'],
    }
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['first_name', 'last_name', 'phone_normalized', 'email_normalized', 'company_name']
    ordering_fields = ['created_at', 'last_inquiry_at', '_effective_inquiry_at', 'first_name', 'current_status']
    ordering = ['-_effective_inquiry_at', '-created_at']

    def filter_queryset(self, queryset):
        qs = super().filter_queryset(queryset)
        ordering_param = self.request.query_params.get('ordering', '')
        if ordering_param in ('-created_at', ''):
            qs = qs.order_by('-_effective_inquiry_at', '-created_at')
        elif ordering_param == 'created_at':
            qs = qs.order_by('_effective_inquiry_at', 'created_at')
        return qs

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        qs = Lead.objects.using(alias).select_related(
            'organization', 'branch', 'lead_source', 'assigned_sales_user', 'assigned_trainer_user',
            'interested_program', 'referred_by_user', 'commercial_profile', 'converted_user_profile'
        ).prefetch_related('attributions')
        # Surface each lead's most recent call outcome (disposition) in the list without N+1.
        from django.db.models import Count, OuterRef, Subquery, IntegerField, Value
        from django.db.models.functions import Coalesce
        from .models_crm import CallSession
        _latest_call = CallSession.objects.filter(lead=OuterRef('pk')).exclude(
            disposition=''
        ).exclude(disposition__isnull=True).order_by('-disposition_submitted_at', '-started_at', '-id')
        _call_count_sq = (
            CallSession.objects.filter(lead=OuterRef('pk'))
            .values('lead')
            .annotate(cnt=Count('id'))
            .values('cnt')[:1]
        )
        _next_followup = SalesFollowupTask.objects.filter(
            lead=OuterRef('pk'), status='PENDING'
        ).order_by('due_at', 'id')
        qs = qs.annotate(
            _last_call_disposition=Subquery(_latest_call.values('disposition')[:1]),
            _last_call_at=Subquery(_latest_call.values('disposition_submitted_at')[:1]),
            _call_count=Coalesce(Subquery(_call_count_sq, output_field=IntegerField()), Value(0)),
            _next_followup_at=Subquery(_next_followup.values('due_at')[:1]),
            _next_followup_task_id=Subquery(_next_followup.values('id')[:1]),
            _effective_inquiry_at=Coalesce('last_inquiry_at', 'created_at'),
        )
        if org:
            qs = qs.filter(organization=org)

        # Role + shared-pool computation (used by both branch scope and visibility below).
        from apps.tenant_core.security_utils import get_user_role_codes
        user_roles = get_user_role_codes(self.request)
        FULL_LEAD_VISIBILITY_ROLES = (
            'ORG_ADMIN', 'SUPER_ADMIN', 'TENANT_ADMIN', 'BRANCH_MANAGER', 'SALES_MANAGER',
        )
        is_lead_supervisor = (
            getattr(self.request.user, 'is_superuser', False)
            or any(r in FULL_LEAD_VISIBILITY_ROLES for r in user_roles)
        )
        if not is_lead_supervisor:
            try:
                emp_prof = getattr(getattr(self.request.user, 'profile', None), 'employee_profile', None)
                if emp_prof and TenantUser.objects.using(alias).filter(profile__employee_profile__reporting_manager=emp_prof).exists():
                    is_lead_supervisor = True
            except Exception:
                pass

        # Shared lead pool (user directive): every ACTIVE rep sees ALL org leads, so a lead is never
        # left unseen when its assigned rep is slow. Ownership still governs who ACTS on it — a
        # non-owner calling is prompted to transfer or call on the owner's behalf (handled at call
        # time). Toggle with settings.CRM_SHARED_LEAD_POOL (default on). Supervisors unchanged.
        from django.conf import settings as _dj_settings
        shared_lead_pool = getattr(_dj_settings, 'CRM_SHARED_LEAD_POOL', True)
        shared_pool_viewer = bool(shared_lead_pool) and not is_lead_supervisor

        # Server-side branch scope (org-wide leads with branch=None always included). Shared-pool reps
        # are NOT branch-narrowed here so they see every org lead; an explicit branch_id filter (below)
        # still works for everyone.
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None and not shared_pool_viewer:
            qs = qs.filter(Q(branch_id__in=permitted_branches) | Q(assigned_sales_user=self.request.user) | Q(branch_id__isnull=True))

        # Role-based lead visibility: supervisors (always) and active reps (when the shared pool is on)
        # see all org leads; otherwise a rep sees only their own assigned/trainer leads.
        if not is_lead_supervisor and not shared_pool_viewer:
            unassigned_filter = self.request.query_params.get('unassigned')
            is_unassigned_query = unassigned_filter and str(unassigned_filter).lower() in ('true', '1')
            if is_unassigned_query:
                qs = qs.filter(assigned_sales_user__isnull=True)
            else:
                qs = qs.filter(Q(assigned_sales_user=self.request.user) | Q(assigned_trainer_user=self.request.user))
        elif shared_pool_viewer:
            # Shared-pool reps still get the optional "unassigned only" filter when they ask for it.
            unassigned_filter = self.request.query_params.get('unassigned')
            if unassigned_filter and str(unassigned_filter).lower() in ('true', '1'):
                qs = qs.filter(assigned_sales_user__isnull=True)

        status_val = self.request.query_params.get('current_status')
        if status_val and status_val not in ('all', 'ALL'):
            if status_val == 'TRIAL_BOOKED':
                qs = qs.filter(Q(current_status__in=['TRIAL_BOOKED', 'TRIAL_CONFIRMED', 'TRIAL_ATTENDED']) | Q(trial_bookings__isnull=False)).distinct()
            elif status_val == 'CONVERTED':
                qs = qs.filter(current_status__in=['CONVERTED', 'DEAL_DONE', 'SUBSCRIBED'])
            elif status_val == 'INTERESTED':
                qs = qs.filter(current_status__in=['INTERESTED', 'NEW_DEAL', 'CONVERSATION'])
            elif status_val in ('LOST', 'NOT_INTERESTED'):
                qs = qs.filter(current_status__in=['LOST', 'NOT_INTERESTED', 'DEAL_FAILED', 'ARCHIVED'])
            else:
                qs = qs.filter(current_status=status_val)
        if getattr(self, 'action', None) == 'list' and status_val not in ('CONVERTED', 'DEAL_DONE', 'SUBSCRIBED'):
            qs = hide_superseded_member_leads(qs, alias)

        branch_ids_param = self.request.query_params.get('branch_ids')
        branch_id = self.request.query_params.get('branch_id') or self.request.query_params.get('branch')
        if branch_ids_param:
            b_ids = [b.strip() for b in branch_ids_param.split(',') if b.strip()]
            if permitted_branches is not None:
                b_ids = [b for b in b_ids if b in permitted_branches]
            if b_ids:
                qs = qs.filter(branch_id__in=b_ids)
            else:
                return qs.none()
        # --- FIX: INCLUDE ORGANIZATION-WIDE LEADS IN SINGLE BRANCH FILTER START ---
        # WHY: When a user filters by a single studio branch, organization-wide leads should also reflect.
        # FIXES: Organization-wide leads remain visible when switching between studio branches.
        # IMPACT: Central Meta leads reflect to all branches.
        # OLD:
        # elif branch_id and branch_id not in ('all', 'ALL'):
        #     if permitted_branches is not None and str(branch_id) not in permitted_branches:
        #         return qs.none()
        #     qs = qs.filter(branch_id=branch_id)
        elif branch_id and branch_id not in ('all', 'ALL'):
            if permitted_branches is not None and str(branch_id) not in permitted_branches:
                return qs.none()
            qs = qs.filter(Q(branch_id=branch_id) | Q(branch_id__isnull=True))
        # --- FIX: INCLUDE ORGANIZATION-WIDE LEADS IN SINGLE BRANCH FILTER END ---

        my_day = self.request.query_params.get('my_day')
        if my_day and str(my_day).lower() in ('true', '1'):
            qs = my_day_queryset(qs, self.request.user, self.request.query_params.get('my_day_bucket') or 'ALL')
        else:
            assigned_to_me = self.request.query_params.get('assigned_to_me')
            if assigned_to_me and str(assigned_to_me).lower() in ('true', '1'):
                qs = qs.filter(assigned_sales_user=self.request.user)

            my_team = self.request.query_params.get('my_team')
            if my_team and str(my_team).lower() in ('true', '1'):
                from apps.tenant_core.models_users import TenantUser
                if is_lead_supervisor:
                    # Manager/admin: self + direct reports (reporting tree).
                    team_ids = [self.request.user.id]
                    try:
                        emp_prof = getattr(getattr(self.request.user, 'profile', None), 'employee_profile', None)
                        if emp_prof:
                            direct_reports = list(TenantUser.objects.using(_get_db(self.request)).filter(
                                profile__employee_profile__reporting_manager=emp_prof
                            ).values_list('id', flat=True))
                            team_ids.extend(direct_reports)
                    except Exception:
                        pass
                    qs = qs.filter(assigned_sales_user_id__in=team_ids)
                else:
                    # Rep: shared team pool = leads assigned to any ACTIVE sales rep, within the rep's
                    # own branch(es). Calling a colleague's lead still prompts transfer / on-behalf.
                    qs = qs.filter(
                        assigned_sales_user__status='ACTIVE',
                        assigned_sales_user__is_login_allowed=True,
                    ).exclude(assigned_sales_user__email__icontains='.deact')
                    if permitted_branches is not None:
                        qs = qs.filter(Q(branch_id__in=permitted_branches) | Q(branch_id__isnull=True))

        unassigned = self.request.query_params.get('unassigned')
        if unassigned and str(unassigned).lower() in ('true', '1'):
            qs = qs.filter(assigned_sales_user__isnull=True)

        sales_user_ids_param = self.request.query_params.get('sales_user_ids')
        assigned_user = self.request.query_params.get('assigned_sales_user_id') or self.request.query_params.get('sales_user_id')
        if sales_user_ids_param:
            s_ids = [s.strip() for s in sales_user_ids_param.split(',') if s.strip()]
            if s_ids:
                qs = qs.filter(assigned_sales_user_id__in=s_ids)
        elif assigned_user and assigned_user not in ('all', 'ALL'):
            qs = qs.filter(assigned_sales_user_id=assigned_user)

        trainer_ids_param = self.request.query_params.get('trainer_ids')
        trainer_user = self.request.query_params.get('trainer_id')
        if trainer_ids_param:
            t_ids = [t.strip() for t in trainer_ids_param.split(',') if t.strip()]
            if t_ids:
                qs = qs.filter(assigned_trainer_user_id__in=t_ids)
        elif trainer_user and trainer_user not in ('all', 'ALL'):
            qs = qs.filter(assigned_trainer_user_id=trainer_user)

        lead_source_id = self.request.query_params.get('lead_source_id') or self.request.query_params.get('lead_source')
        if lead_source_id:
            qs = qs.filter(lead_source_id=lead_source_id)

        campaign = self.request.query_params.get('campaign')
        if campaign:
            qs = qs.filter(Q(campaign_reference__icontains=campaign) | Q(attributions__campaign_name__icontains=campaign)).distinct()

        platform = self.request.query_params.get('platform')
        if platform:
            qs = qs.filter(Q(first_touch_source__icontains=platform) | Q(latest_touch_source__icontains=platform) | Q(attributions__platform__iexact=platform)).distinct()

        program_ids_param = self.request.query_params.get('program_ids')
        program_id = self.request.query_params.get('program_id') or self.request.query_params.get('interested_program_id')
        if program_ids_param:
            p_ids = [p.strip() for p in program_ids_param.split(',') if p.strip()]
            if p_ids:
                qs = qs.filter(interested_program_id__in=p_ids)
        elif program_id and program_id not in ('all', 'ALL'):
            qs = qs.filter(interested_program_id=program_id)

        date_from = self.request.query_params.get('date_from') or self.request.query_params.get('start_date')
        date_to = self.request.query_params.get('date_to') or self.request.query_params.get('end_date')
        if date_from:
            qs = qs.filter(_effective_inquiry_at__date__gte=date_from)
        if date_to:
            qs = qs.filter(_effective_inquiry_at__date__lte=date_to)

        sla_param = self.request.query_params.get('sla_status')
        if sla_param:
            sla_upper = sla_param.upper()
            matching_ids = []
            for item in qs:
                sla_data = CRMLeadService.calculate_lead_sla(item, db_alias=alias)
                if sla_data.get('sla_status') == sla_upper:
                    matching_ids.append(item.id)
            qs = qs.filter(id__in=matching_ids)

        return qs

    def perform_create(self, serializer):
        org = _get_org(self.request)
        alias = _get_db(self.request)
        user = self.request.user
        permitted_branches = get_user_effective_branch_ids(user, alias)

        branch = serializer.validated_data.get('branch')
        if branch and permitted_branches is not None and str(branch.id) not in permitted_branches:
            raise PermissionDenied("You do not have permission to create leads for this branch.")

        if not branch:
            if permitted_branches is not None and len(permitted_branches) == 1:
                branch = Branch.objects.using(alias).filter(id=list(permitted_branches)[0], organization=org).first()
            if not branch:
                branch = Branch.objects.using(alias).filter(organization=org, status='ACTIVE').first()

        lead_source = serializer.validated_data.get('lead_source')
        if not lead_source:
            lead_source, _ = LeadSource.objects.using(alias).get_or_create(
                organization=org,
                code='MOBILE_APP',
                defaults={'name': 'Mobile App', 'source_type': 'MOBILE_APP', 'status': 'ACTIVE'}
            )

        req_mode = self.request.data.get('assignment_mode')
        assignment_mode = str(req_mode).upper() if req_mode else None
        if assignment_mode not in ('MANUAL', 'AUTO'):
            assignment_mode = None

        is_staff_manual = hasattr(self.request, 'user') and getattr(self.request.user, 'is_authenticated', False) and hasattr(self.request.user, 'organization_id')

        assigned_sales_user = serializer.validated_data.get('assigned_sales_user')
        assign_to_creator = False
        if assigned_sales_user:
            # A manual staff selection always wins over auto / round-robin assignment.
            assignment_mode = 'MANUAL'
        elif is_staff_manual:
            # First-contact ownership: a lead a staff member creates (e.g. from the
            # after-call modal) always belongs to that staff member — never round-robin,
            # even if 'Auto Assign' was chosen. Meta / webhook / self-signup leads don't
            # reach perform_create, so they keep their round-robin behaviour.
            assigned_sales_user = self.request.user
            assignment_mode = 'MANUAL'
            assign_to_creator = True
        if assigned_sales_user and assignment_mode != 'AUTO' and not assign_to_creator:
            from .services_lead_assignment import LeadAssignmentEligibilityService
            is_valid, validation_err = LeadAssignmentEligibilityService.validate_assignee_eligibility(
                organization=org,
                user=assigned_sales_user,
                branch=branch,
                db_alias=alias,
            )
            if not is_valid:
                from rest_framework.exceptions import ValidationError as DRFValidationError
                raise DRFValidationError({"assigned_sales_user": f"Selected representative is not eligible: {validation_err}"})

        extra_fields = {
            k: v for k, v in serializer.validated_data.items()
            if k not in ('first_name', 'last_name', 'phone_normalized', 'email_normalized', 'branch', 'lead_source', 'assigned_sales_user', 'attribution')
        }
        if assignment_mode:
            extra_fields['assignment_mode'] = assignment_mode

        update_if_duplicate = str(self.request.data.get('update_if_duplicate', '')).lower() in ('true', '1', 'yes')
        try:
            lead = CRMLeadService.create_lead(
                organization=org,
                first_name=serializer.validated_data.get('first_name'),
                last_name=serializer.validated_data.get('last_name'),
                phone=serializer.validated_data.get('phone_normalized'),
                email=serializer.validated_data.get('email_normalized'),
                branch=branch,
                lead_source=lead_source or serializer.validated_data.get('lead_source'),
                assigned_sales_user=assigned_sales_user if assignment_mode != 'AUTO' else None,
                actor_user=self.request.user if is_staff_manual else None,
                extra_fields=extra_fields,
                attribution_data=serializer.validated_data.get('attribution'),
                block_if_duplicate=(is_staff_manual and not update_if_duplicate),
                enforce_assignee_eligibility=not assign_to_creator,
                db_alias=alias,
            )
        except ValidationError as ve:
            msg = ve.message if hasattr(ve, 'message') else str(ve.messages[0] if hasattr(ve, 'messages') else ve)
            raise serializers.ValidationError({'detail': msg})
        serializer.instance = lead

        # Check if caller requested automated AI call trigger, provided voice consent,
        # or if lead registered via self-service mobile app / portal signup
        is_self_signup = not (hasattr(self.request, 'user') and getattr(self.request.user, 'is_authenticated', False))
        is_app_source = (
            getattr(lead_source, 'source_type', None) == 'MOBILE_APP'
            or getattr(lead_source, 'code', None) in ('MOBILE_APP', 'APP_SIGNUP')
        )
        src_name = getattr(lead_source, 'name', '') or ''
        src_type = getattr(lead_source, 'source_type', '') or ''
        is_walk_in = any(k in f"{src_type} {src_name}".lower() for k in ('walk', 'direct', 'reception', 'in-person', 'in person'))

        raw_trigger_ai = self.request.data.get('trigger_ai_call')
        if raw_trigger_ai is not None:
            if isinstance(raw_trigger_ai, str):
                trigger_call = raw_trigger_ai.lower() in ('true', '1', 'yes')
            else:
                trigger_call = bool(raw_trigger_ai)
        else:
            trigger_call = not is_walk_in and (is_self_signup and is_app_source)

        raw_consent_voice = self.request.data.get('consent_voice')
        if raw_consent_voice is not None:
            if isinstance(raw_consent_voice, str):
                consent_voice = raw_consent_voice.lower() in ('true', '1', 'yes')
            else:
                consent_voice = bool(raw_consent_voice)
        else:
            consent_voice = trigger_call

        should_record_consent = bool(trigger_call or consent_voice or (is_self_signup and is_app_source))
        should_trigger_call = bool(trigger_call and not is_walk_in)

        if should_record_consent:
            consent_src = 'APP_SIGNUP' if is_self_signup else 'STAFF_VERIFIED'
            try:
                from .models_privacy import ProcessingPurpose, ConsentRecord
                from .models_users import TenantUser
                purpose = ProcessingPurpose.objects.using(alias).filter(code='VOICE_CALL').first()
                if not purpose:
                    purpose = ProcessingPurpose.objects.using(alias).create(
                        code='VOICE_CALL',
                        name='AI Voice Calling',
                        description='Consent to receive automated AI voice calls regarding trial bookings and schedule inquiries.',
                        status='ACTIVE',
                    )
                actor = self.request.user if (hasattr(self.request, 'user') and getattr(self.request.user, 'is_authenticated', False)) else None
                consent_user = actor if isinstance(actor, TenantUser) else (lead.assigned_sales_user or TenantUser.objects.using(alias).first())
                if consent_user:
                    ConsentRecord.objects.using(alias).create(
                        user=consent_user,
                        purpose=purpose,
                        subject_type='lead',
                        subject_id=lead.id,
                        status='GRANTED',
                        capture_source=consent_src,
                        consent_method=consent_src,
                        notes=f"Voice calling consent granted during lead creation ({consent_src})",
                        recorded_at=timezone.now(),
                    )
            except Exception as e:
                logger.warning("Could not persist ConsentRecord on lead creation: %s", e)

            lead.consent_voice = True
            lead.consent_voice_source = consent_src
            lead.consent_voice_recorded_at = timezone.now()
        else:
            lead.consent_voice = False
            lead.consent_voice_source = 'STAFF_INTAKE_DISABLED'
            lead.consent_voice_recorded_at = timezone.now()

        if hasattr(lead, '_cached_voice_consent'):
            delattr(lead, '_cached_voice_consent')

        if should_trigger_call:
            try:
                from apps.tenant_core.tasks_voice_calling import trigger_automated_sarvam_call_task
                from apps.master.models_tenant import Tenant
                tenant = getattr(self.request, 'tenant', None)
                tenant_id = str(tenant.id) if tenant else (getattr(self.request.user, '_tenant_id', None) or None)
                if not tenant_id:
                    t = Tenant.objects.filter(slug='sweat', status='ACTIVE').first() or Tenant.objects.filter(status='ACTIVE').first()
                    tenant_id = str(t.id) if t else None
                if tenant_id:
                    trigger_automated_sarvam_call_task.delay(tenant_id=tenant_id, lead_id=str(lead.id))
                    logger.info("Dispatched automated Sarvam call task on lead creation for lead %s", lead.id)
            except Exception as call_err:
                logger.warning("Could not queue automated Sarvam call on lead creation: %s", call_err)

    def perform_update(self, serializer):
        lead = self.get_object()
        alias = _get_db(self.request)
        actor = getattr(self.request, 'user', None)
        permitted_branches = get_user_effective_branch_ids(actor, alias)

        new_branch = serializer.validated_data.get('branch')
        if new_branch and permitted_branches is not None and str(new_branch.id) not in permitted_branches:
            raise PermissionDenied("You do not have permission to move leads to this branch.")

        updated_lead = CRMLeadService.update_lead(
            lead=lead,
            data=serializer.validated_data,
            actor_user=actor,
            db_alias=alias,
        )
        serializer.instance = updated_lead

    def destroy(self, request, *args, **kwargs):
        # Soft-lifecycle preservation: hard deletion forbidden in tenant CRM
        return Response(
            {'error': 'Permanent deletion of leads is not permitted. Transition status to LOST or NOT_INTERESTED instead.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    @action(detail=False, methods=['get'], url_path='summary-metrics')
    def summary_metrics(self, request):
        """
        Lightweight aggregate SQL counts for CRM summary tiles (Total Leads, Active Inquiries, Trial, Converted).
        Executes dynamically based on active filters (branch, date range, search, sales user, source, etc.).
        """
        from django.db.models import Count, Q
        alias = _get_db(request)
        base_qs = self.filter_queryset(self.get_queryset())

        inquiries_q = Q(current_status__in=['NEW_LEAD', 'INTERESTED', 'HOT_LEAD', 'FOLLOW_UP_PENDING', 'NEW_DEAL', 'CONVERSATION'])
        trials_q = Q(current_status__in=['TRIAL_BOOKED', 'TRIAL_CONFIRMED', 'TRIAL_ATTENDED'])
        converted_q = Q(current_status__in=['CONVERTED', 'DEAL_DONE', 'SUBSCRIBED'])

        status_val = request.query_params.get('current_status')
        if status_val and status_val not in ('all', 'ALL'):
            total_count = base_qs.count()
            if status_val == 'CONVERTED':
                converted_count = total_count
                inquiries_count = 0
                trials_count = 0
            elif status_val in ('TRIAL_BOOKED', 'TRIAL_CONFIRMED', 'TRIAL_ATTENDED'):
                trials_count = total_count
                inquiries_count = 0
                converted_count = 0
            elif status_val in ('NEW_LEAD', 'INTERESTED', 'HOT_LEAD', 'FOLLOW_UP_PENDING', 'NEW_DEAL', 'CONVERSATION'):
                inquiries_count = total_count
                trials_count = 0
                converted_count = 0
            else:
                inquiries_count = base_qs.filter(inquiries_q).count()
                trials_count = base_qs.filter(trials_q).count()
                converted_count = base_qs.filter(converted_q).count()
        else:
            agg = base_qs.aggregate(
                total=Count('id'),
                inquiries=Count('id', filter=inquiries_q),
                trials_status=Count('id', filter=trials_q),
                converted=Count('id', filter=converted_q),
            )
            total_count = agg['total'] or 0
            inquiries_count = agg['inquiries'] or 0
            converted_count = agg['converted'] or 0

            org = _get_org(request)
            branch_id = request.query_params.get('branch_id') or request.query_params.get('branch')
            date_from = request.query_params.get('date_from') or request.query_params.get('start_date')
            date_to = request.query_params.get('date_to') or request.query_params.get('end_date')
            tb_qs = TrialBooking.objects.using(alias)
            if org:
                tb_qs = tb_qs.filter(Q(lead__organization=org) | Q(branch__organization=org))
            permitted_branches = get_user_effective_branch_ids(request.user, alias)
            if permitted_branches is not None:
                tb_qs = tb_qs.filter(branch_id__in=permitted_branches)
            if branch_id and branch_id not in ('all', 'ALL'):
                tb_qs = tb_qs.filter(branch_id=branch_id)
            if date_from:
                tb_qs = tb_qs.filter(created_at__date__gte=date_from)
            if date_to:
                tb_qs = tb_qs.filter(created_at__date__lte=date_to)

            trials_count = max(agg['trials_status'] or 0, tb_qs.count())

        # Calculate My Day Focus metrics for the requesting user
        my_day_metrics = {'total': 0, 'new_leads': 0, 'due_today': 0, 'overdue': 0}
        if request.user and getattr(request.user, 'is_authenticated', False):
            try:
                today = timezone.localdate()
                my_day_base = Lead.objects.using(alias).filter(organization=org)
                def _cnt(b):
                    return my_day_queryset(my_day_base, request.user, b).count()
                my_day_metrics = {
                    'total': _cnt('ALL'),
                    'new_leads': _cnt('NOT_CONTACTED'),
                    'not_contacted': _cnt('NOT_CONTACTED'),
                    'due_today': _cnt('DUE_TODAY'),
                    'overdue': _cnt('OVERDUE'),
                    'trials': _cnt('TRIALS'),
                }
            except Exception as e:
                pass

        # Calculate Daily Quota progress for requesting user
        daily_quota = {
            'dials_target': 40,
            'dials_completed': 0,
            'talk_time_target_minutes': 30,
            'talk_time_completed_minutes': 0,
            'trials_target': 2,
            'trials_completed': 0,
            'completion_pct': 0,
        }
        team_summary = {
            'has_team': False,
            'team_members_count': 1,
        }

        if request.user and getattr(request.user, 'is_authenticated', False):
            try:
                from apps.tenant_core.models_crm import CallSession
                from apps.tenant_core.models_users import TenantUser

                today = timezone.localdate()
                today_calls = CallSession.objects.using(alias).filter(
                    organization=org,
                    sales_rep=request.user,
                    started_at__date=today,
                )
                today_dials = today_calls.count()
                today_talk_secs = sum(int(c.duration_seconds or 0) for c in today_calls)
                today_trials = today_calls.filter(disposition='TRIAL_BOOKED').count()

                dials_target = 40
                daily_quota = {
                    'dials_target': dials_target,
                    'dials_completed': today_dials,
                    'talk_time_target_minutes': 30,
                    'talk_time_completed_minutes': round(today_talk_secs / 60, 1),
                    'trials_target': 2,
                    'trials_completed': today_trials,
                    'completion_pct': min(100, round((today_dials / dials_target) * 100)) if dials_target else 0,
                }

                emp_prof = getattr(getattr(request.user, 'profile', None), 'employee_profile', None)
                if emp_prof:
                    reports_cnt = TenantUser.objects.using(alias).filter(
                        profile__employee_profile__reporting_manager=emp_prof
                    ).count()
                    if reports_cnt > 0:
                        team_summary = {
                            'has_team': True,
                            'team_members_count': reports_cnt + 1,
                        }
            except Exception:
                pass

        return Response({
            'total': total_count,
            'inquiries': inquiries_count,
            'trials': trials_count,
            'converted': converted_count,
            'sla_breaches': 0,
            'my_day': my_day_metrics,
            'daily_quota': daily_quota,
            'team': team_summary,
        })

    @action(detail=False, methods=['get'], url_path='summary_metrics')
    def summary_metrics_underscore(self, request):
        return self.summary_metrics(request)

    @action(detail=False, methods=['get'], url_path='metadata')
    def metadata(self, request):
        return Response({
            'statuses': [{'value': code, 'label': label} for code, label in Lead.STATUSES],
            'initial_status': 'NEW_LEAD',
            'genders': ['Male', 'Female', 'Other', 'Prefer not to say'],
            'countries': ['India', 'United States', 'United Kingdom', 'United Arab Emirates', 'Singapore', 'Australia', 'Canada'],
            'goal_suggestions': [
                'Weight loss',
                'Build muscle',
                'Improve mobility',
                'General fitness',
                'Athletic conditioning',
                'Post-rehab / Recovery',
            ],
        })

    @action(detail=False, methods=['get'], url_path='export-excel')
    def export_excel(self, request):
        """
        Exports leads to a multi-tab formatted Excel (.xlsx) file.
        Includes full CRM lead profile, Meta Lead Form question answers,
        and Sarvam AI Voice Calling audio links and transcripts.
        Respects active filters (branch, date range, search, etc.).
        """
        from apps.tenant_core.services_crm_export import export_leads_to_excel_buffer
        from django.http import HttpResponse
        from django.utils import timezone

        alias = _get_db(request)
        qs = self.filter_queryset(self.get_queryset())

        # If no explicit date parameter is passed, default to leads from 26th October onwards
        date_from = request.query_params.get('date_from') or request.query_params.get('start_date')
        if not date_from:
            from datetime import datetime, timezone as py_timezone
            start_default = datetime(2026, 10, 26, 0, 0, 0, tzinfo=py_timezone.utc)
            qs = qs.filter(created_at__gte=start_default)

        excel_bytes = export_leads_to_excel_buffer(qs, db_alias=alias, request=request)

        filename = f"sweat_leads_{timezone.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        response = HttpResponse(
            excel_bytes,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['Access-Control-Expose-Headers'] = 'Content-Disposition'
        return response

    @action(detail=False, methods=['get'], url_path='eligible-agents')
    def eligible_agents(self, request):
        return self._get_eligible_assignees_response(request, default_include_unavailable=False)

    @action(detail=False, methods=['get'], url_path='eligible-assignees')
    def eligible_assignees(self, request):
        return self._get_eligible_assignees_response(request, default_include_unavailable=True)

    def _get_eligible_assignees_response(self, request, default_include_unavailable=False):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response([])

        query_params = getattr(request, 'query_params', getattr(request, 'GET', {}))
        branch_id = query_params.get('branch_id')
        inc_param = query_params.get('include_unavailable')
        if inc_param is not None:
            include_unavailable = str(inc_param).lower() in ('true', '1', 'yes')
        else:
            include_unavailable = default_include_unavailable

        branch_obj = None
        if branch_id:
            branch_obj = Branch.objects.using(alias).filter(id=branch_id, organization=org).first()

        from .services_lead_assignment import LeadAssignmentEligibilityService
        reps = LeadAssignmentEligibilityService.get_eligible_representatives(
            organization=org,
            branch=branch_obj,
            db_alias=alias,
            include_unavailable=include_unavailable,
        )
        return Response(reps)

    @action(detail=False, methods=['get'], url_path='search-referrers')
    def search_referrers(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        q = (request.query_params.get('query') or '').strip()
        if not q or len(q) < 2:
            return Response([])

        qs = TenantUser.objects.using(alias).filter(organization=org).select_related('profile')
        filter_q = (
            Q(first_name__icontains=q) |
            Q(last_name__icontains=q) |
            Q(email__icontains=q) |
            Q(phone__icontains=q) |
            Q(profile__member_number__icontains=q)
        )
        from .security_utils import mask_phone_if_restricted
        results = [
            {
                'id': str(u.id),
                'name': f"{u.first_name} {u.last_name}".strip() or u.email,
                'email': u.email,
                'phone': mask_phone_if_restricted(request, u.phone, target_user_id=u.id),
                'member_number': getattr(getattr(u, 'profile', None), 'member_number', None),
            }
            for u in qs.filter(filter_q)[:20]
        ]
        return Response(results)

    @action(detail=False, methods=['post'], url_path='check-duplicates')
    def check_duplicates(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        phone = (request.data.get('phone') or request.data.get('phone_normalized') or '').strip()
        email = (request.data.get('email') or request.data.get('email_normalized') or '').strip().lower()
        exclude_id = request.data.get('exclude_id')

        if not phone and not email:
            return Response({'has_duplicate': False, 'matches': []})

        from .services_crm import leads_matching_contact
        qs = leads_matching_contact(Lead.objects.using(alias).filter(organization=org), phone, email).select_related('branch', 'assigned_sales_user')
        if exclude_id:
            qs = qs.exclude(id=exclude_id)

        from .security_utils import mask_phone_if_restricted
        matches = [
            {
                'id': str(lead.id),
                'full_name': f"{lead.first_name} {lead.last_name}".strip() or "Unnamed Lead",
                'phone': mask_phone_if_restricted(request, lead.phone_normalized),
                'email': lead.email_normalized,
                'current_status': lead.current_status,
                'branch_name': lead.branch.name if lead.branch else None,
                'assigned_sales_name': (f"{lead.assigned_sales_user.first_name} {lead.assigned_sales_user.last_name}".strip() or lead.assigned_sales_user.email) if lead.assigned_sales_user else None,
                'created_at': lead.created_at.isoformat() if lead.created_at else None,
            }
            for lead in qs[:5]
        ]
        # Current member (active/frozen package)? The form shows one "Already a member" row
        # instead of every old lead record for the person.
        member = None
        try:
            from .services_crm import current_member_profile_for_contact
            mp = current_member_profile_for_contact(alias, org, phone, email)
            if mp:
                member = {
                    'profile_id': str(mp.id),
                    'user_id': str(mp.user_id),
                    'full_name': f"{mp.first_name_snapshot or ''} {mp.last_name_snapshot or ''}".strip() or 'Member',
                    'member_number': mp.member_number,
                    'branch_name': mp.preferred_branch.name if mp.preferred_branch_id and mp.preferred_branch else None,
                }
        except Exception:
            logger.exception('check_duplicates: member lookup failed')
        return Response({
            'has_duplicate': len(matches) > 0 or member is not None,
            'matches': matches,
            'member': member,
        })

    @action(detail=True, methods=['post'], url_path='claim')
    def claim(self, request, pk=None):
        """'Take this lead': a rep opening a lead that isn't theirs (e.g. from the duplicate check).
        Unassigned, or the owner has left -> it becomes the rep's. Owned by an active colleague ->
        409 with the owner's name (a manager transfers it). Converted -> points to the member.
        Looks the lead up directly (not via get_queryset), since reps can't see others' leads."""
        alias = _get_db(request)
        org = _get_org(request)
        lead = Lead.objects.using(alias).filter(organization=org, id=pk).select_related(
            'assigned_sales_user', 'branch', 'converted_user_profile').first()
        if not lead:
            return Response({'error': 'Lead not found.'}, status=status.HTTP_404_NOT_FOUND)
        permitted = get_user_effective_branch_ids(request.user, alias)
        if permitted is not None and lead.branch_id and str(lead.branch_id) not in permitted:
            return Response({'error': f"This lead belongs to {lead.branch.name if lead.branch else 'another branch'}, which you don't have access to."},
                            status=status.HTTP_403_FORBIDDEN)
        name = f"{lead.first_name or ''} {lead.last_name or ''}".strip() or 'This lead'
        if lead.current_status in ('CONVERTED', 'DEAL_DONE', 'SUBSCRIBED') or lead.converted_user_profile_id:
            return Response({'error': f"{name} is already a member. Open their member profile.",
                             'code': 'ALREADY_MEMBER', 'member_id': str(lead.converted_user_profile_id) if lead.converted_user_profile_id else None},
                            status=status.HTTP_409_CONFLICT)
        owner = lead.assigned_sales_user
        if owner and owner.id == request.user.id:
            return Response(LeadSerializer(lead, context={'request': request}).data)
        owner_gone = owner is None or owner.status != 'ACTIVE' or not owner.is_login_allowed or '.deact' in (owner.email or '')
        if not owner_gone:
            owner_name = f"{owner.first_name or ''} {owner.last_name or ''}".strip() or owner.email
            return Response({'error': f"{name} is {owner_name}'s lead. Ask your manager to transfer it if you should take it.",
                             'code': 'OWNED_BY_COLLEAGUE', 'owner_name': owner_name, 'status': lead.current_status},
                            status=status.HTTP_409_CONFLICT)
        from .services_lead_assignment import LeadAssignmentEligibilityService, LeadAssignmentExecutionService
        ok, why = LeadAssignmentEligibilityService.validate_assignee_eligibility(
            organization=org, user=request.user, branch=lead.branch, db_alias=alias)
        if not ok:
            return Response({'error': f"You can't take leads: {why}"}, status=status.HTTP_403_FORBIDDEN)
        prev = f"{owner.first_name or ''} {owner.last_name or ''}".strip() if owner else None
        LeadAssignmentExecutionService.execute_assignment(
            lead=lead, assigned_to_user=request.user, assignment_source='MANUAL', assignment_strategy='CLAIM',
            reason=(f"Taken by rep (previous owner {prev} has left)" if prev else "Taken by rep (was unassigned)"),
            actor_user=request.user, db_alias=alias)
        lead.refresh_from_db(using=alias)
        return Response(LeadSerializer(lead, context={'request': request}).data)

    @action(detail=True, methods=['post'], url_path='transition-status')
    def transition_status(self, request, pk=None):
        lead = self.get_object()
        alias = _get_db(request)
        if lead.current_status == 'CONVERTED' or getattr(lead, 'converted_user_profile_id', None) or LeadConversion.objects.using(alias).filter(lead=lead).exists():
            return Response(
                {'error': 'This lead has already been converted to a member. The CRM sales journey is terminal.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        new_status = request.data.get('new_status')
        reason_code = request.data.get('reason_code')
        reason_text = request.data.get('reason_text')

        if not new_status:
            return Response({'error': 'new_status is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            updated_lead = CRMLeadService.transition_lead_status(
                lead=lead,
                new_status=new_status,
                reason_code=reason_code,
                reason_text=reason_text,
                actor_user=request.user,
                db_alias=_get_db(request),
            )
            return Response(LeadSerializer(updated_lead).data)
        except (ValueError, ValidationError) as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='assign')
    def assign(self, request, pk=None):
        alias = _get_db(request)
        org = _get_org(request)
        lead = self.get_object()

        if lead.current_status == 'CONVERTED' or getattr(lead, 'converted_user_profile_id', None) or LeadConversion.objects.using(alias).filter(lead=lead).exists():
            return Response(
                {'error': 'This lead has already been converted to a member. Lead ownership reassignment is no longer operationally relevant.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user_id = request.data.get('assigned_to_user_id')
        assignment_type = request.data.get('assignment_type', 'SALES')
        notes = request.data.get('notes', '')
        is_claim = bool(
            request.data.get('claim')
            or request.data.get('takeover')
            or str(user_id or '').lower() in ('me', 'self', str(request.user.id).lower())
        )

        # Explicit unassign
        if not is_claim and (not user_id or str(user_id).lower() in ('unassign', 'none', 'null', '')):
            updated_lead = CRMLeadService.unassign_lead(
                lead=lead,
                assignment_type=assignment_type,
                actor_user=request.user,
                reason=notes or 'Unassigned via CRM',
                db_alias=alias,
            )
            return Response(LeadSerializer(updated_lead).data)

        if is_claim:
            target_user = request.user
        else:
            try:
                target_user = TenantUser.objects.using(alias).get(id=user_id, organization=org)
            except TenantUser.DoesNotExist:
                return Response({'error': 'Target user not found or not in organization'}, status=status.HTTP_404_NOT_FOUND)

        if target_user.status != 'ACTIVE' or not target_user.is_login_allowed:
            return Response({'error': 'Assigned agent is inactive or not allowed to log in'}, status=status.HTTP_400_BAD_REQUEST)

        # Authoritative eligibility check
        from .services_lead_assignment import LeadAssignmentEligibilityService
        is_valid, validation_err = LeadAssignmentEligibilityService.validate_assignee_eligibility(
            organization=org,
            user=target_user,
            branch=lead.branch,
            db_alias=alias,
        )
        if not is_valid:
            return Response({'error': f"Target user is not eligible: {validation_err}"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            assignment = CRMLeadService.assign_lead(
                lead=lead,
                assigned_to_user=target_user,
                assignment_type=assignment_type,
                notes=notes,
                actor_user=request.user,
                assignment_source='MANUAL',
                assignment_strategy='TAKEOVER' if is_claim else '',
                reason=notes or ('Lead claimed/taken over by representative' if is_claim else 'Reassigned via CRM'),
                db_alias=alias,
            )
            return Response(LeadAssignmentSerializer(assignment).data)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='book-trial')
    def book_trial(self, request, pk=None):
        alias = _get_db(request)
        lead = self.get_object()

        if lead.current_status == 'CONVERTED' or getattr(lead, 'converted_user_profile_id', None) or LeadConversion.objects.using(alias).filter(lead=lead).exists():
            return Response(
                {'error': 'This lead has already been converted to a member. The CRM sales journey is terminal. Bookings must be made via the Member schedule.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        branch_id = request.data.get('branch_id') or getattr(lead, 'branch_id', None)
        if not branch_id:
            return Response({'error': 'branch_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        # Policy 2026-12-03: trial booking allowed for any permitted staff at ANY branch
        # (branch scoping no longer blocks booking a trial for a lead).
        get_user_effective_branch_ids(request.user, alias)

        try:
            branch = Branch.objects.using(alias).get(id=branch_id)
        except Branch.DoesNotExist:
            return Response({'error': 'Branch not found'}, status=status.HTTP_404_NOT_FOUND)

        start_str = request.data.get('scheduled_start')
        end_str = request.data.get('scheduled_end')
        if not start_str or not end_str:
            return Response({'error': 'scheduled_start and scheduled_end are required'}, status=status.HTTP_400_BAD_REQUEST)

        start_dt = parse_datetime(start_str)
        end_dt = parse_datetime(end_str)

        trainer_id = request.data.get('assigned_trainer_profile_id')
        trainer = None
        if trainer_id:
            try:
                trainer = TrainerProfile.objects.using(alias).get(id=trainer_id)
            except TrainerProfile.DoesNotExist:
                return Response({'error': 'Trainer profile not found'}, status=status.HTTP_404_NOT_FOUND)

        try:
            trial = CRMLeadService.book_trial(
                lead=lead,
                branch=branch,
                scheduled_start=start_dt,
                scheduled_end=end_dt,
                class_occurrence_id=request.data.get('class_occurrence_id'),
                assigned_trainer=trainer,
                trial_type=request.data.get('trial_type', 'GROUP_CLASS'),
                booking_source=request.data.get('booking_source', 'WEB'),
                notes=request.data.get('notes'),
                actor_user=request.user,
                confirm_upfront=True,
                db_alias=alias,
            )
            resp_data = TrialBookingSerializer(trial).data
            resp_data['whatsapp_sent'] = getattr(trial, '_whatsapp_sent', False)
            resp_data['whatsapp_error'] = getattr(trial, '_whatsapp_error', None)
            resp_data['whatsapp_message_id'] = getattr(trial, '_whatsapp_message_id', None)
            return Response(resp_data, status=status.HTTP_201_CREATED)
        except (ValueError, ValidationError) as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['get'], url_path='timeline')
    def timeline(self, request, pk=None):
        lead = self.get_object()
        alias = _get_db(request)
        limit = int(request.query_params.get('limit', 50))
        events = CRMLeadService.get_lead_timeline(lead, limit=limit, db_alias=alias, request=request)
        return Response(events)

    @action(detail=True, methods=['get', 'post'], url_path='attributions')
    def attributions(self, request, pk=None):
        lead = self.get_object()
        alias = _get_db(request)
        if request.method == 'POST':
            from .rbac_engine import RBACAuthorizationEngine
            allowed, reason, check_code = RBACAuthorizationEngine.evaluate(
                user=request.user,
                required_module='crm',
                required_submodule='leads',
                required_permission='crm.leads.edit',
                branch_id=str(lead.branch_id) if lead.branch_id else None,
                request=request,
            )
            if not allowed:
                raise PermissionDenied(f"Permission denied: crm.leads.edit required ({reason})")
            data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
            if 'lead' not in data:
                data['lead'] = str(lead.id)
            serializer = LeadAttributionSerializer(data=data)
            serializer.is_valid(raise_exception=True)
            attr = CRMLeadService.record_lead_attribution(
                lead=lead,
                attribution_data=serializer.validated_data,
                actor_user=request.user,
                db_alias=alias,
            )
            return Response(LeadAttributionSerializer(attr).data, status=status.HTTP_201_CREATED)
        qs = LeadAttribution.objects.using(alias).filter(lead=lead).select_related('lead_source').order_by('captured_at', 'created_at')
        return Response(LeadAttributionSerializer(qs, many=True).data)

    @action(detail=True, methods=['get', 'post'], url_path='activities')
    def activities(self, request, pk=None):
        lead = self.get_object()
        alias = _get_db(request)
        if request.method == 'POST':
            from .rbac_engine import RBACAuthorizationEngine
            allowed, reason, check_code = RBACAuthorizationEngine.evaluate(
                user=request.user,
                required_module='crm',
                required_submodule='leads',
                required_permission='crm.leads.edit',
                branch_id=str(lead.branch_id) if lead.branch_id else None,
                request=request,
            )
            if not allowed:
                raise PermissionDenied(f"Permission denied: crm.leads.edit required ({reason})")
            data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
            if 'lead' not in data:
                data['lead'] = str(lead.id)
            serializer = LeadActivitySerializer(data=data)
            serializer.is_valid(raise_exception=True)
            act = CRMLeadService.record_lead_activity(
                lead=lead,
                activity_type=serializer.validated_data.get('activity_type'),
                outcome=serializer.validated_data.get('outcome'),
                notes=serializer.validated_data.get('notes'),
                performed_by_user=serializer.validated_data.get('performed_by_user') or request.user,
                activity_at=serializer.validated_data.get('activity_at') or timezone.now(),
                external_reference=serializer.validated_data.get('external_reference'),
                actor_user=request.user,
                db_alias=alias,
            )
            return Response(LeadActivitySerializer(act).data, status=status.HTTP_201_CREATED)
        qs = LeadActivity.objects.using(alias).filter(lead=lead).select_related('performed_by_user').order_by('-activity_at')
        return Response(LeadActivitySerializer(qs, many=True).data)

    @action(detail=True, methods=['get', 'post'], url_path='followups')
    def followups(self, request, pk=None):
        lead = self.get_object()
        alias = _get_db(request)
        if request.method == 'POST':
            from .rbac_engine import RBACAuthorizationEngine
            allowed, reason, check_code = RBACAuthorizationEngine.evaluate(
                user=request.user,
                required_module='crm',
                required_submodule='leads',
                required_permission='crm.leads.edit',
                branch_id=str(lead.branch_id) if lead.branch_id else None,
                request=request,
            )
            if not allowed:
                raise PermissionDenied(f"Permission denied: crm.leads.edit required ({reason})")
            assigned_user_id = request.data.get('assigned_to_user') or request.data.get('assigned_to_user_id')
            assigned_to = None
            if assigned_user_id:
                try:
                    assigned_to = TenantUser.objects.using(alias).get(id=assigned_user_id)
                except TenantUser.DoesNotExist:
                    return Response({'error': 'Assigned user not found'}, status=status.HTTP_404_NOT_FOUND)
            else:
                assigned_to = request.user

            due_at_str = request.data.get('due_at')
            if not due_at_str:
                return Response({'error': 'due_at is required'}, status=status.HTTP_400_BAD_REQUEST)
            due_at = parse_datetime(due_at_str)
            if not due_at:
                return Response({'error': 'Invalid datetime format for due_at'}, status=status.HTTP_400_BAD_REQUEST)

            task = CRMLeadService.create_followup_task(
                lead=lead,
                assigned_to_user=assigned_to,
                task_type=request.data.get('task_type', 'CALL'),
                due_at=due_at,
                priority=request.data.get('priority', 'NORMAL'),
                outcome=request.data.get('outcome'),
                created_by_user=request.user,
                db_alias=alias,
            )
            return Response(SalesFollowupTaskSerializer(task).data, status=status.HTTP_201_CREATED)
        qs = SalesFollowupTask.objects.using(alias).filter(lead=lead).select_related('assigned_to_user', 'created_by_user').order_by('due_at')
        return Response(SalesFollowupTaskSerializer(qs, many=True).data)

    @action(detail=True, methods=['get'], url_path='trials')
    def trials(self, request, pk=None):
        lead = self.get_object()
        alias = _get_db(request)
        # Exclude 'Experience the Studio' visit intents -- those have their own section/endpoint.
        all_trials = list(TrialBooking.objects.using(alias).filter(lead=lead).exclude(
            trial_type='STUDIO_EXPERIENCE'
        ).select_related(
            'branch', 'assigned_trainer_profile'
        ).order_by('-created_at'))

        active_trial = CRMLeadService.get_canonical_active_trial(lead, db_alias=alias)
        if active_trial:
            trials_sorted = [active_trial] + [t for t in all_trials if t.id != active_trial.id]
        else:
            trials_sorted = all_trials
        return Response(TrialBookingSerializer(trials_sorted, many=True).data)

    @action(detail=True, methods=['get'], url_path='experience-studio')
    def experience_studio(self, request, pk=None):
        """
        GET /api/v1/tenant/leads/{id}/experience-studio/
        The lead's 'Experience the Studio' visit intents (branch + preferred date/time + class).
        Dedicated section in the lead profile, separate from Trials.
        """
        lead = self.get_object()
        alias = _get_db(request)
        exps = TrialBooking.objects.using(alias).filter(
            lead=lead, trial_type='STUDIO_EXPERIENCE'
        ).select_related('branch').order_by('-created_at')
        return Response(TrialBookingSerializer(exps, many=True).data)

    @action(detail=True, methods=['post'], url_path='call')
    def call(self, request, pk=None):
        """
        SWEAT x Sarvam AI Phase 3B: Authenticated Outbound Call API.
        POST /api/v1/tenant/leads/{id}/call/
        Initiates a single, manually authorized outbound call to a lead via Sarvam AI Voice.
        """
        lead = self.get_object()
        alias = _get_db(request)

        # 1. Strict RBAC branch & permission verification
        from .rbac_engine import RBACAuthorizationEngine
        allowed, reason, check_code = RBACAuthorizationEngine.evaluate(
            user=request.user,
            required_module='crm',
            required_submodule='leads',
            required_permission='crm.leads.edit',
            branch_id=str(lead.branch_id) if lead.branch_id else None,
            request=request,
        )
        if not allowed:
            raise PermissionDenied(f"Permission denied: crm.leads.edit required ({reason})")

        # 2. Global outbound safety gates (Fail-closed)
        from django.conf import settings
        outbound_enabled = getattr(settings, 'COMMUNICATIONS_OUTBOUND_ENABLED', False)
        voice_enabled = getattr(settings, 'VOICE_CALLING_ENABLED', False)
        if not outbound_enabled or not voice_enabled:
            return Response(
                {
                    'error': 'Outbound voice calling is disabled in this deployment.',
                    'code': 'VOICE_CALLING_DISABLED',
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        # 3. Database prerequisite check: migration 0055 (crm_call_sessions table)
        from django.db import connections
        from django.db.utils import ProgrammingError, OperationalError
        try:
            with connections[alias].cursor() as cursor:
                table_names = connections[alias].introspection.table_names(cursor)
            if 'crm_call_sessions' not in table_names:
                return Response(
                    {
                        'error': 'Voice calling service is unavailable: database migration is pending.',
                        'code': 'MIGRATION_PENDING',
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
        except Exception as db_check_err:
            logger.error("Error verifying call session table in db %s: %s", alias, db_check_err)
            return Response(
                {
                    'error': 'Voice calling database service is temporarily unavailable.',
                    'code': 'DATABASE_UNAVAILABLE',
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        # 3. Idempotency Key validation
        idempotency_key = (
            request.headers.get('X-Idempotency-Key')
            or request.META.get('HTTP_X_IDEMPOTENCY_KEY')
            or (request.data.get('idempotency_key') if isinstance(request.data, dict) else None)
        )
        if not idempotency_key or not str(idempotency_key).strip():
            return Response(
                {
                    'error': 'Idempotency key is required. Provide X-Idempotency-Key header or idempotency_key in request body.',
                    'code': 'MISSING_IDEMPOTENCY_KEY',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        idempotency_key = str(idempotency_key).strip()
        if len(idempotency_key) > 128:
            return Response(
                {
                    'error': 'Idempotency key must not exceed 128 characters.',
                    'code': 'INVALID_IDEMPOTENCY_KEY',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 4. Check for existing session with this idempotency key prior to dispatch
        try:
            existing_session = CallSession.objects.using(alias).filter(
                organization=lead.organization,
                idempotency_key=idempotency_key,
            ).first()
        except (ProgrammingError, OperationalError) as db_err:
            logger.error("CallSession database error in db %s: %s", alias, db_err)
            return Response(
                {
                    'error': 'Voice calling service is unavailable: database migration is pending.',
                    'code': 'MIGRATION_PENDING',
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if existing_session:
            if existing_session.error_code == 'TIMEOUT_UNCONFIRMED':
                return Response(
                    {
                        'error': 'Call attempt timed out and is awaiting provider reconciliation. Re-dispatch is blocked.',
                        'code': 'TIMEOUT_PENDING_RECONCILIATION',
                        'call_session_id': str(existing_session.id),
                        'status': existing_session.status,
                        'is_duplicate': True,
                    },
                    status=status.HTTP_504_GATEWAY_TIMEOUT,
                )
            safe_existing_data = {
                'call_session_id': str(existing_session.id),
                'status': existing_session.status,
                'provider': existing_session.provider,
                'direction': existing_session.direction,
                'recipient_phone': existing_session.user_phone_number,
                'provider_attempt_id': existing_session.provider_attempt_id,
                'started_at': existing_session.started_at.isoformat() if existing_session.started_at else None,
                'is_duplicate': True,
            }
            return Response(safe_existing_data, status=status.HTTP_200_OK)

        # 5. Initiate Call via VoiceCallingService
        from .services_voice_calling import VoiceCallingService
        custom_metadata = {
            'initiated_by_user_id': str(request.user.id) if hasattr(request.user, 'id') else None,
            'source': 'CRM_MANUAL_API',
        }
        if isinstance(request.data, dict) and isinstance(request.data.get('custom_metadata'), dict):
            caller_tags = request.data['custom_metadata']
            disallowed_prefixes = ('voice_consent_', 'consent_')
            disallowed_exact = {
                'initiated_by_user_id',
                'source',
                'lead_id',
                'call_session_id',
                'has_voice_consent',
                'voice_consent_verified',
                'voice_consent_source',
                'voice_consent_recorded_at',
                'voice_consent_method',
                'consent_voice',
            }
            for k, v in caller_tags.items():
                k_clean = str(k).strip()
                k_lower = k_clean.lower()
                if (
                    k_lower not in disallowed_exact
                    and not any(k_lower.startswith(pfx) for pfx in disallowed_prefixes)
                    and isinstance(v, (str, int, float, bool))
                ):
                    custom_metadata[k_clean[:64]] = v

        try:
            session = VoiceCallingService.initiate_outbound_call(
                lead=lead,
                actor_user=request.user,
                idempotency_key=idempotency_key,
                custom_metadata=custom_metadata,
                db_alias=alias,
            )
        except ValueError as val_err:
            err_msg = str(val_err)
            err_code = 'OUTSIDE_CALLING_HOURS' if 'permitted between' in err_msg.lower() else 'INVALID_RECIPIENT_OR_CONSENT'
            return Response(
                {
                    'error': err_msg,
                    'code': err_code,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except (ProgrammingError, OperationalError) as db_err:
            logger.error("CallSession database error in db %s: %s", alias, db_err)
            return Response(
                {
                    'error': 'Voice calling service is unavailable: database migration is pending.',
                    'code': 'MIGRATION_PENDING',
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as unhandled_err:
            logger.error("Unhandled error initiating outbound call for lead %s: %s", lead.id, unhandled_err, exc_info=True)
            return Response(
                {
                    'error': 'Failed to initiate outbound call due to internal error.',
                    'code': 'INTERNAL_ERROR',
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # 6. Check for concurrent active call collision (different idempotency key)
        if session.idempotency_key != idempotency_key and session.status in ['QUEUED', 'INITIATED', 'RINGING', 'CONNECTED']:
            return Response(
                {
                    'error': 'A call is already in progress for this lead.',
                    'code': 'CALL_ALREADY_IN_PROGRESS',
                    'call_session_id': str(session.id),
                    'status': session.status,
                    'provider': session.provider,
                },
                status=status.HTTP_409_CONFLICT,
            )

        # 7. Handle Provider Failures / Unconfigured / Timeouts
        if session.error_code in ('TIMEOUT', 'TIMEOUT_UNCONFIRMED'):
            return Response(
                {
                    'error': 'Voice provider timed out while initiating call. Call may be in progress; awaiting provider webhook reconciliation.',
                    'code': 'TIMEOUT_PENDING_RECONCILIATION',
                    'call_session_id': str(session.id),
                    'status': session.status,
                    'is_duplicate': False,
                },
                status=status.HTTP_504_GATEWAY_TIMEOUT,
            )

        if session.status == 'FAILED':
            if session.error_code == 'UNCONFIGURED':
                return Response(
                    {
                        'error': 'Voice calling provider is not configured for this tenant.',
                        'code': 'UNCONFIGURED',
                        'call_session_id': str(session.id),
                        'status': 'FAILED',
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            else:
                return Response(
                    {
                        'error': 'Voice provider failed to initiate call.',
                        'code': session.error_code or 'PROVIDER_FAILURE',
                        'call_session_id': str(session.id),
                        'status': 'FAILED',
                    },
                    status=status.HTTP_502_BAD_GATEWAY,
                )

        # 8. Successful dispatch response
        safe_data = {
            'call_session_id': str(session.id),
            'status': session.status,
            'provider': session.provider,
            'direction': session.direction,
            'recipient_phone': session.user_phone_number,
            'provider_attempt_id': session.provider_attempt_id,
            'started_at': session.started_at.isoformat() if session.started_at else None,
            'is_duplicate': False,
        }
        return Response(safe_data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='voice-consent')
    def voice_consent(self, request, pk=None):
        """
        Records or updates authoritative voice-calling consent for a lead.
        POST /api/v1/tenant/leads/{id}/voice-consent/
        Payload: { status: 'GRANTED' | 'WITHDRAWN', source: 'STAFF_VERIFIED', notes: '...' }
        """
        lead = self.get_object()
        alias = _get_db(request)

        # 1. RBAC Check
        from .rbac_engine import RBACAuthorizationEngine
        allowed, reason, check_code = RBACAuthorizationEngine.evaluate(
            user=request.user,
            required_module='crm',
            required_submodule='leads',
            required_permission='crm.leads.edit',
            branch_id=str(lead.branch_id) if lead.branch_id else None,
            request=request,
        )
        if not allowed:
            raise PermissionDenied(f"Permission denied: crm.leads.edit required ({reason})")

        status_param = (request.data.get('status') or 'GRANTED').strip().upper()
        if status_param not in ('GRANTED', 'WITHDRAWN'):
            return Response({'error': "status must be either 'GRANTED' or 'WITHDRAWN'."}, status=status.HTTP_400_BAD_REQUEST)

        source = (request.data.get('source') or 'STAFF_VERIFIED').strip()
        notes = (request.data.get('notes') or '').strip()
        actor = request.user if (hasattr(request, 'user') and getattr(request.user, 'is_authenticated', False)) else None

        from .models_privacy import ProcessingPurpose, ConsentRecord
        from .models_users import TenantUser
        from .services_voice_calling import VoiceCallingService

        purpose = ProcessingPurpose.objects.using(alias).filter(code='VOICE_CALL').first()
        if not purpose:
            purpose = ProcessingPurpose.objects.using(alias).create(
                code='VOICE_CALL',
                name='AI Voice Calling',
                description='Consent to receive automated AI voice calls regarding trial bookings and schedule inquiries.',
                status='ACTIVE',
            )

        consent_user = actor
        if not consent_user or not isinstance(consent_user, TenantUser):
            consent_user = lead.assigned_sales_user or TenantUser.objects.using(alias).filter(organization=lead.organization).first()
            if not consent_user:
                consent_user = TenantUser.objects.using(alias).first()

        rec = ConsentRecord.objects.using(alias).create(
            user=consent_user,
            purpose=purpose,
            subject_type='lead',
            subject_id=lead.id,
            status=status_param,
            capture_source=source,
            consent_method=source,
            notes=notes or f"Voice calling consent {status_param.lower()} by staff ({actor.email if actor else 'Staff'})",
            recorded_at=timezone.now(),
        )

        lead.consent_voice = (status_param == 'GRANTED')
        lead.consent_voice_source = source
        lead.consent_voice_recorded_at = timezone.now()
        if hasattr(lead, '_cached_voice_consent'):
            delattr(lead, '_cached_voice_consent')

        from .models_crm import LeadActivity
        LeadActivity.objects.using(alias).create(
            lead=lead,
            activity_type='STATUS_CHANGE',
            outcome=f"Voice Calling Consent: {status_param}",
            notes=f"Voice calling permission marked as {status_param} by {actor.email if actor else 'Staff'}. Source: {source}.",
            performed_by_user=actor if isinstance(actor, TenantUser) else None,
        )

        status_info = VoiceCallingService.get_lead_voice_consent_status(lead, db_alias=alias)
        return Response({
            'status': status_param,
            'is_eligible': status_param == 'GRANTED',
            'voice_consent': status_info,
            'message': f"Voice calling consent successfully updated to {status_param}."
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'], url_path='offers')
    def offers(self, request, pk=None):
        """
        Lead 360 commercial tab: returns eligible promotional campaigns,
        available coupons, redemption history, and conversion offer details.
        """
        lead = self.get_object()
        alias = _get_db(request)
        org = lead.organization
        now = timezone.now()

        from .models_discounts import DiscountCampaign, DiscountCode, DiscountRedemption, DiscountEligibilityRule
        from .serializers_discounts import (
            DiscountCampaignSerializer,
            DiscountCodeSerializer,
            DiscountRedemptionSerializer,
            DiscountEligibilityRuleSerializer,
        )

        # 1. Active promotional discount campaigns
        campaigns_qs = DiscountCampaign.objects.using(alias).filter(
            organization=org,
            status='ACTIVE',
        ).filter(
            Q(valid_from__isnull=True) | Q(valid_from__lte=now)
        ).filter(
            Q(valid_until__isnull=True) | Q(valid_until__gte=now)
        ).prefetch_related('codes', 'redemptions').order_by('-created_at')

        # 2. Available coupons for lead's branch / package
        codes_qs = DiscountCode.objects.using(alias).filter(
            campaign__organization=org,
            status='ACTIVE',
            campaign__status='ACTIVE',
        ).filter(
            Q(branch__isnull=True) | Q(branch=lead.branch)
        )
        if lead.interested_program_id:
            codes_qs = codes_qs.filter(
                Q(package__isnull=True) | Q(package__program_id=lead.interested_program_id)
            )
        codes_qs = codes_qs.select_related('campaign', 'branch', 'package').order_by('code')

        # 3. Redemption history for this lead
        redemptions_qs = DiscountRedemption.objects.using(alias).filter(
            Q(order__lead=lead) | Q(user_profile__lead_conversions__lead=lead)
        ).select_related('discount_code', 'campaign', 'order').distinct().order_by('-redeemed_at')

        # 4. Conversion offer details (if converted)
        conversion_offer = None
        if lead.current_status == 'CONVERTED':
            conv = LeadConversion.objects.using(alias).filter(lead=lead).order_by('-converted_at').first()
            if conv:
                redemption = None
                if conv.order_id:
                    redemption = DiscountRedemption.objects.using(alias).filter(order_id=conv.order_id).select_related('discount_code', 'campaign').first()
                conversion_offer = {
                    'conversion_id': str(conv.id),
                    'converted_at': conv.converted_at.isoformat(),
                    'order_id': str(conv.order_id) if conv.order_id else None,
                    'has_discount': redemption is not None,
                    'coupon_code': redemption.discount_code.code if (redemption and redemption.discount_code) else None,
                    'campaign_name': redemption.campaign.name if (redemption and redemption.campaign) else None,
                    'discount_amount': str(redemption.discount_amount) if redemption else '0.00',
                }

        # 5. Dynamic eligibility rules
        rules_qs = DiscountEligibilityRule.objects.using(alias).filter(
            organization=org,
            status='ACTIVE',
        ).filter(
            Q(branch__isnull=True) | Q(branch=lead.branch)
        ).prefetch_related('conditions', 'actions').order_by('priority')

        return Response({
            'lead_id': str(lead.id),
            'lead_name': f"{lead.first_name} {lead.last_name}".strip(),
            'current_status': lead.current_status,
            'branch_id': str(lead.branch_id) if lead.branch_id else None,
            'branch_name': lead.branch.name if lead.branch else None,
            'campaigns': DiscountCampaignSerializer(campaigns_qs, many=True).data,
            'available_coupons': DiscountCodeSerializer(codes_qs, many=True).data,
            'redemptions': DiscountRedemptionSerializer(redemptions_qs, many=True).data,
            'conversion_offer': conversion_offer,
            'rules': DiscountEligibilityRuleSerializer(rules_qs, many=True).data,
        })

    @action(detail=False, methods=['get'], url_path='attention')
    def attention(self, request):
        """
        Paginated Attention Queue endpoint.
        Returns active leads requiring operational attention with full explanation,
        plus authoritative tenant-level summary metrics.
        """
        alias = _get_db(request)
        org = _get_org(request)
        from .services_attention import LeadAttentionService, ACTIVE_PIPELINE_STAGES

        qs = self.get_queryset().filter(current_status__in=ACTIVE_PIPELINE_STAGES)

        # Filters
        branch = request.query_params.get('branch') or request.query_params.get('branch_id')
        if branch and branch != 'ALL':
            qs = qs.filter(branch_id=branch)

        assigned_to = request.query_params.get('assigned_to') or request.query_params.get('assigned_sales_user_id')
        if assigned_to and assigned_to != 'ALL':
            if assigned_to == 'UNASSIGNED':
                qs = qs.filter(assigned_sales_user__isnull=True)
            else:
                qs = qs.filter(assigned_sales_user_id=assigned_to)

        stage = request.query_params.get('stage') or request.query_params.get('current_status')
        if stage and stage != 'ALL':
            qs = qs.filter(current_status=stage)

        source = request.query_params.get('source') or request.query_params.get('lead_source')
        if source and source != 'ALL':
            qs = qs.filter(lead_source_id=source)

        search_q = (request.query_params.get('search') or '').strip()
        if search_q:
            qs = qs.filter(
                Q(first_name__icontains=search_q) |
                Q(last_name__icontains=search_q) |
                Q(phone_normalized__icontains=search_q) |
                Q(email_normalized__icontains=search_q)
            )

        policy = LeadAttentionService.get_attention_policy(org, db_alias=alias)
        reason_filter = request.query_params.get('reason') or request.query_params.get('primary_reason')
        severity_filter = request.query_params.get('severity')

        all_leads = list(qs)
        evaluated_leads = []
        for lead in all_leads:
            eval_res = LeadAttentionService.evaluate_lead(lead, db_alias=alias, policy=policy)
            if eval_res['is_stuck']:
                if reason_filter and reason_filter != 'ALL' and eval_res['primary_reason'] != reason_filter:
                    continue
                if severity_filter and severity_filter != 'ALL' and eval_res['severity'] != severity_filter:
                    continue
                lead._attention_summary = eval_res
                lead._full_attention = eval_res
                evaluated_leads.append(lead)

        # Sort attention queue by overdue urgency descending
        evaluated_leads.sort(
            key=lambda l: getattr(l, '_full_attention', {}).get('overdue_by_seconds', 0),
            reverse=True
        )

        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 20))
        total_count = len(evaluated_leads)
        start_idx = (page - 1) * page_size
        end_idx = start_idx + page_size
        page_slice = evaluated_leads[start_idx:end_idx]

        serialized_data = []
        for l in page_slice:
            s_data = LeadSerializer(l).data
            s_data['attention'] = getattr(l, '_full_attention', None)
            serialized_data.append(s_data)

        metrics = LeadAttentionService.get_attention_metrics(
            organization=org,
            branch_id=branch,
            db_alias=alias,
        )

        return Response({
            'count': total_count,
            'page': page,
            'page_size': page_size,
            'total_pages': max(1, (total_count + page_size - 1) // page_size),
            'results': serialized_data,
            'metrics': metrics,
        })

    @action(detail=False, methods=['get'], url_path='attention/metrics')
    def attention_metrics(self, request):
        """
        Authoritative aggregate counts for Attention Queue KPI headers.
        """
        alias = _get_db(request)
        org = _get_org(request)
        from .services_attention import LeadAttentionService

        branch = request.query_params.get('branch') or request.query_params.get('branch_id')
        metrics = LeadAttentionService.get_attention_metrics(
            organization=org,
            branch_id=branch,
            db_alias=alias,
        )
        return Response(metrics)

    @action(detail=True, methods=['get'], url_path='next-action')
    def next_action(self, request, pk=None):
        """
        Returns the complete explainable Next Best Action payload for Lead 360.
        """
        lead = self.get_object()
        alias = _get_db(request)
        from .services_attention import LeadAttentionService
        attention_payload = LeadAttentionService.evaluate_lead(lead, db_alias=alias)
        return Response(attention_payload)

    @action(detail=False, methods=['post'], url_path='scan-sla-breaches')
    def scan_sla_breaches(self, request):
        """
        Admin/worker endpoint to scan active leads and enqueue idempotent DomainOutboxEvents for SLA breaches.
        """
        alias = _get_db(request)
        org = _get_org(request)
        from .services_attention import LeadAttentionService
        count = LeadAttentionService.scan_and_emit_sla_breaches(org, db_alias=alias)
        return Response({
            'status': 'SUCCESS',
            'emitted_events_count': count,
        })

    @action(detail=False, methods=['post'], url_path='recycle-stale')
    def recycle_stale_leads(self, request):
        """
        Admin/Manager action to scan and recycle uncontacted leads (>4h SLA breach)
        and dormant untouched leads (>7d) to available on-duty sales representatives.
        """
        alias = _get_db(request)
        org = _get_org(request)
        dry_run = str(request.data.get('dry_run', 'false')).lower() in ('true', '1')
        sla_hours = int(request.data.get('sla_hours', 4))
        dormant_days = int(request.data.get('dormant_days', 7))

        from .services_lead_recycling import LeadRecyclingService
        results = LeadRecyclingService.run_tenant_recycling(
            organization=org,
            sla_hours=sla_hours,
            dormant_days=dormant_days,
            db_alias=alias,
            dry_run=dry_run,
        )
        return Response({
            'status': 'SUCCESS',
            'results': results,
        })


    # ------------------------------------------------------------------
    # CRM PHASE 8 — CONVERSION ENDPOINTS
    # ------------------------------------------------------------------

    @action(detail=True, methods=['get'], url_path='conversion-eligibility')
    def conversion_eligibility(self, request, pk=None):
        """
        GET /api/v1/tenant/leads/{id}/conversion-eligibility/

        Returns backend-authoritative eligibility status for the conversion wizard.
        Frontend must not decide eligibility solely from lead.current_status.
        """
        from .services_crm import LeadConversionService
        lead = self.get_object()
        alias = _get_db(request)
        result = LeadConversionService.get_conversion_eligibility(lead=lead, db_alias=alias)
        return Response(result)

    @action(detail=True, methods=['post'], url_path='conversion-quote')
    def conversion_quote(self, request, pk=None):
        """
        POST /api/v1/tenant/leads/{id}/conversion-quote/

        Read-only pricing preview. No DB writes. No coupon redemption.
        Required body: { package_version_id, branch_id }
        Optional body: { coupon_code }

        Returns: catalog snapshot, priced breakdown, entitlements.
        """
        from .services_crm import LeadConversionService
        lead = self.get_object()
        alias = _get_db(request)

        package_version_id = request.data.get('package_version_id')
        branch_id = request.data.get('branch_id')
        coupon_code = request.data.get('coupon_code')
        order_type = request.data.get('order_type') or request.query_params.get('order_type') or 'NEW_MEMBERSHIP'

        if not package_version_id:
            return Response(
                {'error': 'package_version_id is required'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not branch_id:
            return Response(
                {'error': 'branch_id is required'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        permitted_branches = get_user_effective_branch_ids(request.user, alias)
        if permitted_branches is not None and str(branch_id) not in permitted_branches:
            return Response(
                {'error': 'You do not have permission to access pricing for this branch.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            channel = request.query_params.get('channel') or request.data.get('channel', 'STAFF')
            quote = LeadConversionService.get_conversion_quote(
                lead=lead,
                package_version_id=str(package_version_id),
                branch_id=str(branch_id),
                coupon_code=coupon_code,
                channel=channel,
                order_type=order_type,
                db_alias=alias,
            )
            return Response(quote)
        except ValidationError as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            code = getattr(exc, 'code', 'VALIDATION_ERROR')
            return Response({'error': msg, 'code': code}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.exception("Error in conversion_quote: %s", exc)
            return Response({'error': str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['post'], url_path='checkout-order')
    def checkout_order(self, request, pk=None):
        """
        POST /api/v1/tenant/leads/{id}/checkout-order/

        Prepares a checkout session for a lead purchase.
        For Razorpay:
          - Server-side authoritative pricing (quote, discount, tax)
          - Creates or reuses pending internal Order
          - Creates official Razorpay order in integer paise
          - Returns public key_id, razorpay_order_id, amount, and prefill
        """
        from .services_crm import (
            LeadConversionService, check_payment_recording_permission
        )
        lead = self.get_object()
        alias = _get_db(request)

        package_version_id = request.data.get('package_version_id')
        branch_id = request.data.get('branch_id')
        coupon_code = request.data.get('coupon_code')
        order_type = request.data.get('order_type') or request.query_params.get('order_type') or 'NEW_MEMBERSHIP'

        if not package_version_id or not branch_id:
            return Response(
                {'error': 'package_version_id and branch_id are required'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        permitted_branches = get_user_effective_branch_ids(request.user, alias)
        if permitted_branches is not None and str(branch_id) not in permitted_branches:
            return Response(
                {'error': 'You do not have permission to initiate checkout for this branch.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        has_pay_perm, _ = check_payment_recording_permission(
            request.user, branch_id=str(branch_id), request=request, db_alias=alias
        )
        if not has_pay_perm:
            return Response(
                {
                    'error': 'Permission denied: payment confirmation permission (finance.payments.create) required to initiate payment.',
                    'code': 'PAYMENT_AUTHORITY_REQUIRED',
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            is_partial = request.data.get('is_partial_payment', False)
            partial_amt = request.data.get('partial_amount')
            channel = request.data.get('channel', 'STAFF')
            parq_sub_id = request.data.get('parq_submission_id')
            checkout_data = LeadConversionService.create_checkout_order(
                lead=lead,
                package_version_id=str(package_version_id),
                branch_id=str(branch_id),
                coupon_code=coupon_code,
                is_partial_payment=is_partial,
                partial_amount=partial_amt,
                channel=channel,
                parq_submission_id=parq_sub_id,
                actor_user=request.user,
                db_alias=alias,
            )
            return Response(checkout_data, status=status.HTTP_200_OK)
        except ValidationError as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            code = getattr(exc, 'code', 'VALIDATION_ERROR')
            return Response({'error': msg, 'code': code}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.exception("Error in checkout_order: %s", exc)
            return Response({'error': str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['post'], url_path='convert')
    def convert(self, request, pk=None):
        """
        POST /api/v1/tenant/leads/{id}/convert/

        Execute the full Lead → Member conversion.

        Required body:
          - package_version_id: UUID
          - branch_id: UUID
          - payment_provider: CASH | RAZORPAY | ICICI_POS | BANK_TRANSFER | STRIPE | OTHER
          - payment_amount: Decimal string (must equal or exceed quoted total)

        Optional body:
          - payment_method: str (defaults to payment_provider)
          - coupon_code: str
          - start_date: ISO date string (YYYY-MM-DD)
          - idempotency_key: str (for retry safety)

        Returns: conversion_id, order, membership, invoice details.
        """
        from .services_crm import (
            LeadConversionService, IdentityConflictError, LeadAlreadyConvertedError,
            check_payment_recording_permission
        )
        from .services_reliability import IdempotencyConflictError
        from rest_framework.exceptions import PermissionDenied
        lead = self.get_object()
        alias = _get_db(request)

        # Idempotency check: If lead is already converted (e.g. via mobile verifyPayment), return success
        if lead.current_status == 'CONVERTED' or getattr(lead, 'converted_user_profile_id', None) or LeadConversion.objects.using(alias).filter(lead=lead).exists():
            from apps.tenant_core.models_memberships import Membership
            conv = LeadConversion.objects.using(alias).filter(lead=lead).first()
            membership = Membership.objects.using(alias).filter(user_profile=lead.converted_user_profile).first() if lead.converted_user_profile else None
            return Response({
                'detail': 'Lead successfully converted to an active Member.',
                'conversion_id': str(conv.id) if conv else str(lead.id),
                'member_id': str(lead.converted_user_profile_id) if lead.converted_user_profile_id else None,
                'membership_id': str(membership.id) if membership else None,
                'status': 'CONVERTED',
                'already_converted': True,
            }, status=status.HTTP_200_OK)

        # Validate required fields
        package_version_id = request.data.get('package_version_id')
        branch_id = request.data.get('branch_id')
        payment_provider = request.data.get('payment_provider')
        payment_amount = request.data.get('payment_amount')

        missing = [f for f in ('package_version_id', 'branch_id', 'payment_provider', 'payment_amount')
                   if not request.data.get(f)]
        if missing:
            return Response(
                {'error': f"Required fields missing: {', '.join(missing)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Branch scope check
        permitted_branches = get_user_effective_branch_ids(request.user, alias)
        if permitted_branches is not None and str(branch_id) not in permitted_branches:
            return Response(
                {'error': 'You do not have permission to convert leads for this branch.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Payment recording authority check (strictly separate from crm.leads.convert)
        if payment_provider and payment_amount:
            has_pay_perm, pay_reason = check_payment_recording_permission(
                request.user, branch_id=str(branch_id), request=request, db_alias=alias
            )
            if not has_pay_perm:
                return Response(
                    {
                        'error': 'Permission denied: payment confirmation permission (finance.payments.create) required to record payment.',
                        'code': 'PAYMENT_AUTHORITY_REQUIRED',
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

            # Cash is admin-only (hard block, 2026-12-15)
            from .security_utils import assert_can_accept_cash
            try:
                assert_can_accept_cash(
                    request, provider=payment_provider, payment_method=request.data.get('payment_method')
                )
            except PermissionDenied as e:
                return Response(
                    {'error': str(e), 'code': 'CASH_ADMIN_ONLY'},
                    status=status.HTTP_403_FORBIDDEN,
                )

        try:
            channel = request.data.get('channel', 'STAFF')
            result = LeadConversionService.execute_conversion(
                lead=lead,
                package_version_id=str(package_version_id),
                branch_id=str(branch_id),
                payment_provider=str(payment_provider),
                payment_amount=payment_amount,
                payment_method=request.data.get('payment_method'),
                coupon_code=request.data.get('coupon_code'),
                start_date=request.data.get('start_date'),
                actor_user=request.user,
                idempotency_key=request.data.get('idempotency_key'),
                db_alias=alias,
                razorpay_order_id=request.data.get('razorpay_order_id'),
                razorpay_payment_id=request.data.get('razorpay_payment_id'),
                razorpay_signature=request.data.get('razorpay_signature'),
                order_id=request.data.get('order_id'),
                channel=channel,
                parq_submission_id=request.data.get('parq_submission_id'),
                terms_document_version_id=request.data.get('terms_document_version_id'),
                terms_consent_accepted=request.data.get('terms_consent_accepted'),
                terms_signature_data=request.data.get('terms_signature_data'),
            )
            if result.get('status') == 'PENDING_APPROVAL':
                return Response(result, status=status.HTTP_202_ACCEPTED)
            return Response(result, status=status.HTTP_201_CREATED)

        except IdempotencyConflictError as exc:
            return Response(
                {'error': str(exc), 'code': 'IDEMPOTENCY_CONFLICT'},
                status=status.HTTP_409_CONFLICT,
            )
        except PermissionDenied as exc:
            return Response(
                {'error': str(exc), 'code': 'PAYMENT_AUTHORITY_REQUIRED'},
                status=status.HTTP_403_FORBIDDEN,
            )
        except LeadAlreadyConvertedError as exc:
            return Response(
                {'error': str(exc), 'code': 'ALREADY_CONVERTED'},
                status=status.HTTP_409_CONFLICT,
            )
        except IdentityConflictError as exc:
            return Response(
                {'error': str(exc), 'code': 'IDENTITY_CONFLICT'},
                status=status.HTTP_409_CONFLICT,
            )
        except ValidationError as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.exception("Error in lead convert: %s", exc)
            return Response({'error': str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class LeadAttributionViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = LeadAttributionSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    ordering = ['-captured_at', '-created_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        qs = LeadAttribution.objects.using(alias).select_related('lead', 'lead_source')
        if org:
            qs = qs.filter(organization=org)
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(lead__branch_id__in=permitted_branches)
        lead_id = self.request.query_params.get('lead_id')
        if lead_id:
            qs = qs.filter(lead_id=lead_id)
        return qs


class LeadStatusHistoryViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = LeadStatusHistorySerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    ordering = ['-changed_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        qs = LeadStatusHistory.objects.using(alias).select_related('lead', 'changed_by_user')
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(lead__branch_id__in=permitted_branches)
        lead_id = self.request.query_params.get('lead_id')
        if lead_id:
            qs = qs.filter(lead_id=lead_id)
        return qs


class LeadAssignmentViewSet(viewsets.ModelViewSet):
    serializer_class = LeadAssignmentSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    permission_action_map = {
        'create': 'crm.leads.create',
        'update': 'crm.leads.edit',
        'partial_update': 'crm.leads.edit',
        'destroy': 'crm.leads.delete',
    }
    ordering = ['-assigned_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        qs = LeadAssignment.objects.using(alias).select_related('lead', 'assigned_to_user', 'assigned_by_user')
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(lead__branch_id__in=permitted_branches)
        lead_id = self.request.query_params.get('lead_id')
        if lead_id:
            qs = qs.filter(lead_id=lead_id)
        return qs


class LeadNoteViewSet(viewsets.ModelViewSet):
    serializer_class = LeadNoteSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    permission_action_map = {
        'create': 'crm.leads.create',
        'update': 'crm.leads.edit',
        'partial_update': 'crm.leads.edit',
        'destroy': 'crm.leads.delete',
    }
    ordering = ['-created_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        qs = LeadNote.objects.using(alias).select_related('lead', 'created_by_user')
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(lead__branch_id__in=permitted_branches)
        lead_id = self.request.query_params.get('lead_id')
        if lead_id:
            qs = qs.filter(lead_id=lead_id)
        return qs

    def perform_create(self, serializer):
        alias = _get_db(self.request)
        lead = serializer.validated_data.get('lead')
        if lead:
            permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
            if permitted_branches is not None and lead.branch_id and str(lead.branch_id) not in permitted_branches:
                raise PermissionDenied("You do not have permission to add notes for this lead's branch.")
        serializer.save(created_by_user=self.request.user)


class LeadActivityViewSet(viewsets.ModelViewSet):
    serializer_class = LeadActivitySerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    permission_action_map = {
        'create': 'crm.leads.create',
        'update': 'crm.leads.edit',
        'partial_update': 'crm.leads.edit',
        'destroy': 'crm.leads.delete',
    }
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['activity_type', 'outcome', 'notes', 'lead__first_name', 'lead__last_name']
    ordering_fields = ['activity_at', 'created_at']
    ordering = ['-activity_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        qs = LeadActivity.objects.using(alias).select_related('lead', 'lead__branch', 'performed_by_user')
        if org:
            qs = qs.filter(Q(lead__organization=org) | Q(lead__branch__organization=org))
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(lead__branch_id__in=permitted_branches)
        lead_id = self.request.query_params.get('lead_id')
        if lead_id:
            qs = qs.filter(lead_id=lead_id)
        branch_id = self.request.query_params.get('branch_id') or self.request.query_params.get('branch')
        if branch_id:
            if permitted_branches is not None and str(branch_id) not in permitted_branches:
                return qs.none()
            qs = qs.filter(lead__branch_id=branch_id)
        activity_type = self.request.query_params.get('activity_type')
        if activity_type:
            qs = qs.filter(activity_type=activity_type)
        performed_by = self.request.query_params.get('performed_by_user_id')
        if performed_by:
            qs = qs.filter(performed_by_user_id=performed_by)
        start_date = self.request.query_params.get('start_date')
        if start_date:
            qs = qs.filter(activity_at__date__gte=start_date)
        end_date = self.request.query_params.get('end_date')
        if end_date:
            qs = qs.filter(activity_at__date__lte=end_date)
        q = self.request.query_params.get('search') or self.request.query_params.get('q')
        if q:
            qs = qs.filter(
                Q(lead__first_name__icontains=q) |
                Q(lead__last_name__icontains=q) |
                Q(notes__icontains=q) |
                Q(outcome__icontains=q)
            )
        return qs

    def perform_create(self, serializer):
        alias = _get_db(self.request)
        lead = serializer.validated_data.get('lead')
        if not lead:
            raise serializers.ValidationError({"lead": "Lead is required."})
        org = _get_org(self.request)
        if org and lead.organization_id != org.id:
            raise PermissionDenied("Cannot record activities for a lead belonging to another organization.")
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None and lead.branch_id and str(lead.branch_id) not in permitted_branches:
            raise PermissionDenied("You do not have permission to record activities for this lead's branch.")
        activity = CRMLeadService.record_lead_activity(
            lead=lead,
            activity_type=serializer.validated_data.get('activity_type'),
            outcome=serializer.validated_data.get('outcome'),
            notes=serializer.validated_data.get('notes'),
            performed_by_user=serializer.validated_data.get('performed_by_user') or self.request.user,
            activity_at=serializer.validated_data.get('activity_at') or timezone.now(),
            external_reference=serializer.validated_data.get('external_reference'),
            actor_user=self.request.user,
            db_alias=alias,
        )
        serializer.instance = activity


class IntakeFormViewSet(viewsets.ModelViewSet):
    serializer_class = IntakeFormSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    permission_action_map = {
        'create': 'crm.leads.create',
        'update': 'crm.leads.edit',
        'partial_update': 'crm.leads.edit',
        'destroy': 'crm.leads.delete',
        'submit': 'crm.leads.create',
        'applicable_parq': 'crm.leads.view',
        'submit_purchase': 'crm.leads.create',
    }
    ordering = ['-version_number']

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        qs = IntakeForm.objects.using(alias).prefetch_related('questions', 'questions__options')
        if org:
            org_qs = qs.filter(organization=org)
            if org_qs.exists():
                qs = org_qs
        status_val = self.request.query_params.get('status')
        if status_val:
            qs = qs.filter(status=status_val)
        return qs

    def perform_create(self, serializer):
        org = _get_org(self.request)
        alias = _get_db(self.request)
        form_type = serializer.validated_data.get('form_type')
        version = serializer.validated_data.get('version_number', 1)
        if IntakeForm.objects.using(alias).filter(organization=org, form_type=form_type, version_number=version).exists():
            max_v = IntakeForm.objects.using(alias).filter(organization=org, form_type=form_type).order_by('-version_number').values_list('version_number', flat=True).first() or 0
            serializer.save(organization=org, version_number=max_v + 1)
        else:
            serializer.save(organization=org, version_number=version)

    @action(detail=True, methods=['post'], url_path='submit')
    def submit(self, request, pk=None):
        alias = _get_db(request)
        form = self.get_object()
        answers = request.data.get('answers', [])
        lead_id = request.data.get('lead_id')
        user_profile_id = request.data.get('user_profile_id')

        lead = None
        if lead_id:
            lead = Lead.objects.using(alias).filter(id=lead_id).first()

        user_profile = None
        if user_profile_id:
            user_profile = UserProfile.objects.using(alias).filter(id=user_profile_id).first()
        elif lead and getattr(lead, 'converted_member_profile', None):
            user_profile = lead.converted_member_profile

        submission = CRMLeadService.submit_intake_form(
            intake_form=form,
            answers=answers,
            lead=lead,
            user_profile=user_profile,
            submitted_by_user=request.user,
            db_alias=alias,
        )
        return Response(IntakeSubmissionSerializer(submission).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['get'], url_path='applicable-parq')
    def applicable_parq(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        program_id = request.query_params.get('program_id')
        lead_id = request.query_params.get('lead_id')
        user_profile_id = request.query_params.get('user_profile_id')

        res = CRMLeadService.resolve_applicable_parq(
            organization=org,
            program_id=program_id,
            lead_id=lead_id,
            user_profile_id=user_profile_id,
            db_alias=alias,
        )
        return Response(res, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='submit-purchase')
    def submit_purchase(self, request, pk=None):
        alias = _get_db(request)
        form = self.get_object()
        answers = request.data.get('answers', [])
        lead_id = request.data.get('lead_id')
        user_profile_id = request.data.get('user_profile_id')
        program_id = request.data.get('program_id')
        order_id = request.data.get('order_id')
        agreement_accepted = bool(request.data.get('agreement_accepted', False))
        agreement_text_snapshot = request.data.get('agreement_text_snapshot', '')
        accepted_by_name = request.data.get('accepted_by_name')
        signer_type = request.data.get('signer_type', 'MEMBER_DIRECT')
        channel = request.data.get('channel', 'STAFF_ASSISTED')
        idempotency_key = request.data.get('idempotency_key')

        lead = None
        if lead_id:
            lead = Lead.objects.using(alias).filter(id=lead_id).first()

        user_profile = None
        if user_profile_id:
            user_profile = UserProfile.objects.using(alias).filter(id=user_profile_id).first()
        elif lead and getattr(lead, 'converted_member_profile', None):
            user_profile = lead.converted_member_profile

        program = None
        if program_id:
            program = Program.objects.using(alias).filter(id=program_id).first()

        order = None
        if order_id:
            order = Order.objects.using(alias).filter(id=order_id).first()

        try:
            submission = CRMLeadService.submit_purchase_parq(
                intake_form=form,
                answers=answers,
                lead=lead,
                user_profile=user_profile,
                program=program,
                order=order,
                agreement_accepted=agreement_accepted,
                agreement_text_snapshot=agreement_text_snapshot,
                accepted_by_name=accepted_by_name,
                signer_type=signer_type,
                channel=channel,
                idempotency_key=idempotency_key,
                actor_user=request.user if request.user and request.user.is_authenticated else None,
                db_alias=alias,
            )
            return Response(IntakeSubmissionSerializer(submission).data, status=status.HTTP_201_CREATED)
        except ValidationError as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.exception("Error in submit_purchase PAR-Q: %s", exc)
            return Response({'error': str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class IntakeQuestionViewSet(viewsets.ModelViewSet):
    serializer_class = IntakeQuestionSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    permission_action_map = {
        'create': 'crm.leads.create',
        'update': 'crm.leads.edit',
        'partial_update': 'crm.leads.edit',
        'destroy': 'crm.leads.delete',
    }
    ordering = ['display_order']

    def get_queryset(self):
        alias = _get_db(self.request)
        qs = IntakeQuestion.objects.using(alias).prefetch_related('options')
        form_id = self.request.query_params.get('intake_form_id')
        if form_id:
            qs = qs.filter(intake_form_id=form_id)
        return qs


class IntakeQuestionOptionViewSet(viewsets.ModelViewSet):
    serializer_class = IntakeQuestionOptionSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    permission_action_map = {
        'create': 'crm.leads.create',
        'update': 'crm.leads.edit',
        'partial_update': 'crm.leads.edit',
        'destroy': 'crm.leads.delete',
    }
    ordering = ['display_order']

    def get_queryset(self):
        alias = _get_db(self.request)
        qs = IntakeQuestionOption.objects.using(alias).all()
        q_id = self.request.query_params.get('question_id')
        if q_id:
            qs = qs.filter(question_id=q_id)
        return qs


class IntakeSubmissionViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = IntakeSubmissionSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'cs'
    required_submodule = 'member-health'
    required_permission = 'cs.member-health.view'
    ordering = ['-submitted_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        qs = IntakeSubmission.objects.using(alias).select_related(
            'intake_form', 'lead', 'lead__branch', 'user_profile', 'user_profile__preferred_branch'
        ).prefetch_related('answers', 'answers__question')
        lead_id = self.request.query_params.get('lead_id')
        if lead_id:
            qs = qs.filter(lead_id=lead_id)
        user_profile_id = self.request.query_params.get('user_profile_id')
        if user_profile_id:
            qs = qs.filter(user_profile_id=user_profile_id)
        branch_id = self.request.query_params.get('branch_id') or self.request.query_params.get('branch') or self.request.query_params.get('location')
        if branch_id and branch_id != 'all':
            qs = qs.filter(Q(user_profile__preferred_branch_id=branch_id) | Q(lead__branch_id=branch_id))
        return qs.order_by('-submitted_at')


class TrialBookingViewSet(viewsets.ModelViewSet):
    serializer_class = TrialBookingSerializer
    pagination_class = ConfigurablePageNumberPagination
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    permission_action_map = {
        'create': 'crm.leads.create',
        'update': 'crm.leads.edit',
        'partial_update': 'crm.leads.edit',
        'destroy': 'crm.leads.delete',
        'transition_status': 'crm.leads.edit',
        'confirm': 'crm.leads.edit',
        'request_reschedule': 'crm.leads.edit',
        'reschedule': 'crm.leads.edit',
        'cancel': 'crm.leads.edit',
        'mark_attended': 'crm.leads.edit',
        'mark_no_show': 'crm.leads.edit',
        'filter_options': 'crm.leads.view',
        'filter_options_hyphen': 'crm.leads.view',
        'summary_counts': 'crm.leads.view',
        'summary_counts_hyphen': 'crm.leads.view',
        'available_slots': 'crm.leads.view',
        'available_slots_hyphen': 'crm.leads.view',
        'eligible_programs': 'crm.leads.view',
        'eligible_programs_hyphen': 'crm.leads.view',
    }
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = [
        'lead__first_name',
        'lead__last_name',
        'lead__phone_normalized',
        'lead__email_normalized',
        'trial_type',
        'notes',
        'branch__name',
        'created_by_user__first_name',
        'created_by_user__last_name',
    ]
    ordering_fields = ['scheduled_start', 'created_at', 'status', 'confirmation_status']
    ordering = ['-scheduled_start', '-created_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        qs = TrialBooking.objects.using(alias).select_related(
            'lead',
            'branch',
            'created_by_user',
            'assigned_trainer_profile',
            'assigned_trainer_profile__employee_profile',
            'assigned_trainer_profile__employee_profile__user_profile',
            'assigned_trainer_profile__employee_profile__user_profile__user',
        )
        if org:
            qs = qs.filter(Q(lead__organization=org) | Q(branch__organization=org))

        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(branch_id__in=permitted_branches)

        # 1. Lifecycle Status Filter
        status_val = self.request.query_params.get('status')
        if status_val and status_val.strip().upper() != 'ALL':
            qs = qs.filter(status__iexact=status_val.strip())

        # 2. Confirmation Status Filter
        conf_status = self.request.query_params.get('confirmation_status')
        if conf_status and conf_status.strip().upper() != 'ALL':
            qs = qs.filter(confirmation_status__iexact=conf_status.strip())

        # 3. Branch Filter
        branch_id = self.request.query_params.get('branch_id') or self.request.query_params.get('branch')
        if branch_id and branch_id.strip() and branch_id.strip().upper() != 'ALL':
            branch_id_clean = branch_id.strip()
            target_branch = Branch.objects.using(alias).filter(id=branch_id_clean).first()
            if target_branch and target_branch.code:
                branch_ids = list(Branch.objects.using(alias).filter(
                    organization=target_branch.organization,
                    code=target_branch.code
                ).values_list('id', flat=True))
                if permitted_branches is not None:
                    branch_ids = [bid for bid in branch_ids if str(bid) in permitted_branches]
                qs = qs.filter(branch_id__in=branch_ids)
            else:
                if permitted_branches is not None and str(branch_id_clean) not in permitted_branches:
                    return qs.none()
                qs = qs.filter(branch_id=branch_id_clean)

        # 4. Lead Scoping
        lead_id = self.request.query_params.get('lead') or self.request.query_params.get('lead_id')
        if lead_id:
            qs = qs.filter(lead_id=lead_id)

        # 5. Date Filter (Supports 'date', 'start_date'/'end_date', 'date_from'/'date_to')
        date_val = self.request.query_params.get('date')
        date_from = self.request.query_params.get('date_from') or self.request.query_params.get('start_date')
        date_to = self.request.query_params.get('date_to') or self.request.query_params.get('end_date')

        if date_val:
            qs = qs.filter(scheduled_start__date=date_val)
        elif date_from and date_to and date_from == date_to:
            qs = qs.filter(scheduled_start__date=date_from)
        else:
            if date_from:
                qs = qs.filter(scheduled_start__date__gte=date_from)
            if date_to:
                qs = qs.filter(scheduled_start__date__lte=date_to)

        # 6. Search Filter (First name, last name, full name, phone, email, notes, class/type, branch)
        search_query = self.request.query_params.get('search', '').strip()
        if search_query:
            digits_only = re.sub(r'[^\d]', '', search_query)
            search_q = (
                Q(lead__first_name__icontains=search_query) |
                Q(lead__last_name__icontains=search_query) |
                Q(lead__email_normalized__icontains=search_query) |
                Q(trial_type__icontains=search_query) |
                Q(branch__name__icontains=search_query) |
                Q(notes__icontains=search_query)
            )
            if ' ' in search_query:
                parts = search_query.split()
                if len(parts) >= 2:
                    search_q |= (
                        Q(lead__first_name__icontains=parts[0], lead__last_name__icontains=parts[-1]) |
                        Q(lead__first_name__icontains=parts[-1], lead__last_name__icontains=parts[0])
                    )
            if digits_only:
                search_q |= Q(lead__phone_normalized__icontains=digits_only)
            qs = qs.filter(search_q)

        return qs

    def list(self, request, *args, **kwargs):
        alias = _get_db(request)
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        items = list(page) if page is not None else list(queryset)

        from .services_crm_trials_enrichment import build_trial_enrichment_map
        enrichment_map = build_trial_enrichment_map(items, alias)
        context = self.get_serializer_context()
        context['trial_enrichment_map'] = enrichment_map

        serializer = self.get_serializer(items, many=True, context=context)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    def create(self, request, *args, **kwargs):
        alias = _get_db(request)
        lead_id = request.data.get('lead_id') or request.data.get('lead')
        branch_id = request.data.get('branch_id') or request.data.get('branch')
        class_occurrence_id = request.data.get('class_occurrence_id')

        if not lead_id or (not branch_id and not class_occurrence_id):
            return super().create(request, *args, **kwargs)

        if class_occurrence_id and not branch_id:
            from .models_classes import ClassOccurrence
            occ = get_object_or_404(ClassOccurrence.objects.using(alias), id=class_occurrence_id)
            branch_id = occ.branch_id

        # Policy 2026-12-03: trial booking allowed for any permitted staff at ANY branch.
        get_user_effective_branch_ids(request.user, alias)

        org = _get_org(request)
        lead_qs = Lead.objects.using(alias)
        branch_qs = Branch.objects.using(alias)
        if org:
            lead_qs = lead_qs.filter(organization=org)
            branch_qs = branch_qs.filter(organization=org)
        lead = get_object_or_404(lead_qs, id=lead_id)
        branch = get_object_or_404(branch_qs, id=branch_id)

        try:
            start_str = request.data.get('scheduled_start')
            end_str = request.data.get('scheduled_end')
            scheduled_start = parse_datetime(start_str) if start_str else None
            scheduled_end = parse_datetime(end_str) if end_str else None

            trial = CRMLeadService.book_trial(
                lead=lead,
                branch=branch,
                scheduled_start=scheduled_start,
                scheduled_end=scheduled_end,
                class_occurrence_id=class_occurrence_id,
                trial_type=request.data.get('trial_type', 'GROUP_CLASS'),
                booking_source=request.data.get('booking_source', 'FRONT_DESK'),
                notes=request.data.get('notes'),
                actor_user=request.user,
                confirm_upfront=True,
                db_alias=alias,
            )
            resp_data = TrialBookingSerializer(trial).data
            resp_data['whatsapp_sent'] = getattr(trial, '_whatsapp_sent', False)
            resp_data['whatsapp_error'] = getattr(trial, '_whatsapp_error', None)
            resp_data['whatsapp_message_id'] = getattr(trial, '_whatsapp_message_id', None)
            return Response(resp_data, status=status.HTTP_201_CREATED)
        except (ValueError, ValidationError) as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['get'], url_path='available_slots')
    def available_slots(self, request):
        alias = _get_db(request)
        branch_id = request.query_params.get('branch_id')
        if not branch_id:
            return Response({'error': 'branch_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        permitted_branches = get_user_effective_branch_ids(request.user, alias)
        if permitted_branches is not None and str(branch_id) not in permitted_branches:
            raise PermissionDenied("You do not have permission to view slots for this branch.")

        lead_id = request.query_params.get('lead_id')
        date_from = request.query_params.get('date_from') or request.query_params.get('date')
        date_to = request.query_params.get('date_to') or request.query_params.get('date')
        class_template_id = request.query_params.get('class_template_id')
        program_id = request.query_params.get('program_id')

        slots = CRMLeadService.get_available_trial_slots(
            branch_id=branch_id,
            lead_id=lead_id,
            date_from=date_from,
            date_to=date_to,
            class_template_id=class_template_id,
            program_id=program_id,
            db_alias=alias,
        )
        return Response({'slots': slots, 'results': slots})

    @action(detail=False, methods=['get'], url_path='available-slots')
    def available_slots_hyphen(self, request):
        return self.available_slots(request)

    @action(detail=False, methods=['get'], url_path='eligible_programs')
    def eligible_programs(self, request):
        alias = _get_db(request)
        branch_id = request.query_params.get('branch_id')
        if not branch_id:
            return Response({'error': 'branch_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        permitted_branches = get_user_effective_branch_ids(request.user, alias)
        if permitted_branches is not None and str(branch_id) not in permitted_branches:
            raise PermissionDenied("You do not have permission to view programs for this branch.")

        lead_id = request.query_params.get('lead_id')
        date = request.query_params.get('date') or request.query_params.get('date_from')

        programs = CRMLeadService.get_eligible_trial_programs(
            branch_id=branch_id,
            date=date,
            lead_id=lead_id,
            db_alias=alias,
        )
        return Response({'programs': programs, 'results': programs})

    @action(detail=False, methods=['get'], url_path='eligible-programs')
    def eligible_programs_hyphen(self, request):
        return self.eligible_programs(request)

    @action(detail=False, methods=['get'], url_path='summary_counts')
    def summary_counts(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        qs = TrialBooking.objects.using(alias)
        if org:
            qs = qs.filter(Q(lead__organization=org) | Q(branch__organization=org))
        permitted_branches = get_user_effective_branch_ids(request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(branch_id__in=permitted_branches)

        branch_id = request.query_params.get('branch_id') or request.query_params.get('branch')
        if branch_id and branch_id.strip() and branch_id.strip().upper() != 'ALL':
            branch_id_clean = branch_id.strip()
            target_branch = Branch.objects.using(alias).filter(id=branch_id_clean).first()
            if target_branch and target_branch.code:
                branch_ids = list(Branch.objects.using(alias).filter(
                    organization=target_branch.organization,
                    code=target_branch.code
                ).values_list('id', flat=True))
                if permitted_branches is not None:
                    branch_ids = [bid for bid in branch_ids if str(bid) in permitted_branches]
                qs = qs.filter(branch_id__in=branch_ids)
            else:
                if permitted_branches is not None and str(branch_id_clean) not in permitted_branches:
                    return Response({'counts': {}, 'total': 0})
                qs = qs.filter(branch_id=branch_id_clean)

        now = timezone.now()
        today = now.date()

        counts = {
            'total': qs.count(),
            'upcoming': qs.filter(status='BOOKED', scheduled_start__gte=now).count(),
            'booked': qs.filter(status='BOOKED').count(),
            'confirmed': qs.filter(Q(confirmation_status='CONFIRMED') | Q(status='CONFIRMED')).count(),
            'awaiting_confirmation': qs.filter(confirmation_status='PENDING', status='BOOKED').count(),
            'today': qs.filter(scheduled_start__date=today).count(),
            'attended': qs.filter(status='ATTENDED').count(),
            'no_show': qs.filter(status='NO_SHOW').count(),
            'rescheduled': qs.filter(Q(status='RESCHEDULED')).count(),
            'reschedule_requested': qs.filter(confirmation_status='RESCHEDULE_REQUESTED').count(),
            'cancelled': qs.filter(status='CANCELLED').count(),
        }
        return Response({'counts': counts, **counts})

    @action(detail=False, methods=['get'], url_path='summary-counts')
    def summary_counts_hyphen(self, request):
        return self.summary_counts(request)

    @action(detail=False, methods=['get'], url_path='filter_options')
    def filter_options(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        permitted_branches = get_user_effective_branch_ids(request.user, alias)

        # 1. Branches from database
        branch_qs = Branch.objects.using(alias).filter(status='ACTIVE')
        if org:
            branch_qs = branch_qs.filter(organization=org)
        if permitted_branches is not None:
            branch_qs = branch_qs.filter(id__in=permitted_branches)

        branches_data = []
        for b in branch_qs.order_by('name'):
            trial_count = TrialBooking.objects.using(alias).filter(branch_id=b.id).count()
            branches_data.append({
                'id': str(b.id),
                'name': b.name,
                'code': b.code,
                'city': getattr(b, 'city', '') or getattr(b, 'location_name', '') or '',
                'location_name': getattr(b, 'location_name', '') or getattr(b, 'address_line_1', '') or '',
                'address': b.address or b.address_line_1 or '',
                'trial_count': trial_count,
            })

        # 2. Lifecycle Statuses with actual database counts
        base_trial_qs = TrialBooking.objects.using(alias)
        if org:
            base_trial_qs = base_trial_qs.filter(Q(lead__organization=org) | Q(branch__organization=org))
        if permitted_branches is not None:
            base_trial_qs = base_trial_qs.filter(branch_id__in=permitted_branches)

        status_counts_map = dict(
            base_trial_qs.values_list('status').annotate(c=Count('id')).values_list('status', 'c')
        )
        lifecycle_statuses = []
        for val, label in TrialBooking.STATUSES:
            lifecycle_statuses.append({
                'value': val,
                'label': label,
                'count': status_counts_map.get(val, 0),
            })

        # 3. Confirmation Statuses with actual database counts
        conf_counts_map = dict(
            base_trial_qs.values_list('confirmation_status').annotate(c=Count('id')).values_list('confirmation_status', 'c')
        )
        confirmation_statuses = []
        for val, label in TrialBooking.CONFIRMATION_STATUSES:
            confirmation_statuses.append({
                'value': val,
                'label': label,
                'count': conf_counts_map.get(val, 0),
            })

        # 4. Confirmation Channels
        confirmation_channels = [
            {'value': val, 'label': label}
            for val, label in TrialBooking.CONFIRMATION_CHANNELS
        ]

        # 5. Cancellation Reasons
        cancellation_reasons = [
            {'value': 'CUSTOMER_CANCELLED', 'label': 'Customer cancelled directly'},
            {'value': 'SCHEDULE_CONFLICT', 'label': 'Schedule conflict'},
            {'value': 'NOT_INTERESTED', 'label': 'No longer interested in trial'},
            {'value': 'UNABLE_TO_REACH', 'label': 'Unable to reach / contact'},
            {'value': 'HEALTH_ISSUE', 'label': 'Health or injury concern'},
            {'value': 'OTHER', 'label': 'Other / Custom'},
        ]

        return Response({
            'branches': branches_data,
            'lifecycle_statuses': lifecycle_statuses,
            'confirmation_statuses': confirmation_statuses,
            'confirmation_channels': confirmation_channels,
            'cancellation_reasons': cancellation_reasons,
            'total_trials': base_trial_qs.count(),
        })

    @action(detail=False, methods=['get'], url_path='filter-options')
    def filter_options_hyphen(self, request):
        return self.filter_options(request)

    @action(detail=True, methods=['post'], url_path='confirm')
    def confirm(self, request, pk=None):
        trial = self.get_object()
        channel = request.data.get('channel', 'MANUAL')
        notes = request.data.get('notes')
        confirmed_trial = CRMLeadService.confirm_trial(
            trial=trial,
            channel=channel,
            notes=notes,
            actor_user=request.user,
            db_alias=_get_db(request),
        )
        return Response(TrialBookingSerializer(confirmed_trial).data)

    @action(detail=True, methods=['post'], url_path='request-reschedule')
    def request_reschedule(self, request, pk=None):
        trial = self.get_object()
        if trial.status == 'ATTENDED':
            return Response({'error': 'Cannot request reschedule for an already attended trial.'}, status=status.HTTP_400_BAD_REQUEST)
        reason = request.data.get('cancellation_reason') or request.data.get('reason') or request.data.get('notes')
        try:
            updated_trial = CRMLeadService.request_reschedule_trial(
                trial=trial,
                reason=reason,
                actor_user=request.user,
                db_alias=_get_db(request),
            )
            return Response(TrialBookingSerializer(updated_trial).data)
        except (ValueError, ValidationError) as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='request_reschedule')
    def request_reschedule_underscore(self, request, pk=None):
        return self.request_reschedule(request, pk=pk)

    @action(detail=True, methods=['post'], url_path='reschedule')
    def reschedule(self, request, pk=None):
        trial = self.get_object()
        if trial.status == 'ATTENDED':
            return Response({'error': 'Cannot reschedule an already attended trial.'}, status=status.HTTP_400_BAD_REQUEST)
        start_str = request.data.get('new_scheduled_start') or request.data.get('scheduled_start')
        end_str = request.data.get('new_scheduled_end') or request.data.get('scheduled_end')
        new_start = parse_datetime(start_str) if start_str else None
        new_end = parse_datetime(end_str) if end_str else None
        occ_id = request.data.get('new_class_occurrence_id') or request.data.get('class_occurrence_id')
        reason = request.data.get('cancellation_reason') or request.data.get('reason') or request.data.get('notes')

        try:
            new_trial = CRMLeadService.reschedule_trial(
                trial=trial,
                new_scheduled_start=new_start,
                new_scheduled_end=new_end,
                new_class_occurrence_id=occ_id,
                reason=reason,
                actor_user=request.user,
                db_alias=_get_db(request),
            )
            return Response({'new_trial': TrialBookingSerializer(new_trial).data, **TrialBookingSerializer(new_trial).data}, status=status.HTTP_200_OK)
        except (ValueError, ValidationError) as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        trial = self.get_object()
        if trial.status == 'ATTENDED':
            return Response({'error': 'Cannot cancel an already attended trial.'}, status=status.HTTP_400_BAD_REQUEST)
        reason = request.data.get('cancellation_reason') or request.data.get('reason') or request.data.get('notes')
        _cancel_override = bool(request.data.get('override', False))
        try:
            cancelled_trial = CRMLeadService.cancel_trial(
                trial=trial,
                reason=reason,
                actor_user=request.user,
                db_alias=_get_db(request),
                allow_override=_cancel_override,
            )
            return Response(TrialBookingSerializer(cancelled_trial).data)
        except (ValueError, ValidationError) as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='mark-attended')
    def mark_attended(self, request, pk=None):
        trial = self.get_object()
        notes = request.data.get('notes')
        allow_override = request.data.get('override')
        if allow_override is None:
            allow_override = True  # Staff initiating attendance from CRM has permission to override window
        else:
            allow_override = bool(allow_override)
        try:
            alias = _get_db(request)
            attended_trial = CRMLeadService.mark_trial_attended(
                trial=trial,
                notes=notes,
                actor_user=request.user,
                allow_override=allow_override,
                db_alias=alias,
            )
            data = TrialBookingSerializer(attended_trial, context={'request': request}).data
            followup = getattr(attended_trial, '_generated_followup', None)
            if not followup:
                followup = SalesFollowupTask.objects.using(alias).filter(
                    external_reference=f"TRIAL_ATTENDED_{attended_trial.id}"
                ).first()
            if followup:
                data['followup_task'] = SalesFollowupTaskSerializer(followup, context={'request': request}).data
                data['followup_created'] = True
                u = followup.assigned_to_user
                assigned_name = getattr(u, 'full_name', None) or (f"{u.first_name} {u.last_name}".strip() if u else None) or (u.email if u else 'assigned sales agent')
                lead_name = attended_trial.lead.first_name if attended_trial.lead else 'Lead'
                data['followup_message'] = (
                    f"Post-trial follow-up scheduled for {assigned_name}. "
                    f"Next expected action: Contact {lead_name} to gather workout feedback and explore membership options."
                )
            return Response(data)
        except (ValueError, ValidationError) as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='mark_attended')
    def mark_attended_underscore(self, request, pk=None):
        return self.mark_attended(request, pk=pk)

    @action(detail=True, methods=['post'], url_path='mark-no-show')
    def mark_no_show(self, request, pk=None):
        trial = self.get_object()
        notes = request.data.get('notes')
        allow_override = request.data.get('override')
        if allow_override is None:
            allow_override = True  # Staff initiating no-show from CRM has permission to override window
        else:
            allow_override = bool(allow_override)
        try:
            alias = _get_db(request)
            noshow_trial = CRMLeadService.mark_trial_no_show(
                trial=trial,
                notes=notes,
                actor_user=request.user,
                allow_override=allow_override,
                db_alias=alias,
            )
            data = TrialBookingSerializer(noshow_trial, context={'request': request}).data
            followup = getattr(noshow_trial, '_generated_followup', None)
            if not followup:
                followup = SalesFollowupTask.objects.using(alias).filter(
                    external_reference=f"TRIAL_NOSHOW_{noshow_trial.id}"
                ).first()
            if followup:
                data['followup_task'] = SalesFollowupTaskSerializer(followup, context={'request': request}).data
                data['followup_created'] = True
                u = followup.assigned_to_user
                assigned_name = getattr(u, 'full_name', None) or (f"{u.first_name} {u.last_name}".strip() if u else None) or (u.email if u else 'assigned sales agent')
                lead_name = noshow_trial.lead.first_name if noshow_trial.lead else 'Lead'
                data['followup_message'] = (
                    f"Recovery follow-up scheduled for {assigned_name}. "
                    f"Next expected action: Reach out to {lead_name} to understand why they missed the workout and reschedule."
                )
            return Response(data)
        except (ValueError, ValidationError) as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='mark_no_show')
    def mark_no_show_underscore(self, request, pk=None):
        return self.mark_no_show(request, pk=pk)

    @action(detail=True, methods=['get'], url_path='followup')
    def followup_task(self, request, pk=None):
        trial = self.get_object()
        alias = _get_db(request)
        task = SalesFollowupTask.objects.using(alias).filter(
            Q(external_reference__in=[f"TRIAL_ATTENDED_{trial.id}", f"TRIAL_NOSHOW_{trial.id}"]) |
            Q(lead_id=trial.lead_id, task_type='TRIAL_FOLLOWUP')
        ).select_related('lead', 'assigned_to_user', 'created_by_user').order_by('-created_at').first()
        if not task:
            task = SalesFollowupTask.objects.using(alias).filter(
                lead_id=trial.lead_id
            ).select_related('lead', 'assigned_to_user', 'created_by_user').order_by('-created_at').first()
        if not task:
            return Response({'detail': 'No follow-up task found for this trial booking.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(SalesFollowupTaskSerializer(task, context={'request': request}).data)

    @action(detail=True, methods=['get'], url_path='reminder-schedule')
    def reminder_schedule(self, request, pk=None):
        trial = self.get_object()
        schedule = CRMLeadService.calculate_trial_reminder_schedule(
            trial=trial,
            db_alias=_get_db(request),
        )
        return Response({'reminder_schedule': schedule, 'points': schedule})

    @action(detail=True, methods=['get'], url_path='reminder_schedule')
    def reminder_schedule_underscore(self, request, pk=None):
        return self.reminder_schedule(request, pk=pk)

    @action(detail=True, methods=['post'], url_path='transition-status')
    def transition_status(self, request, pk=None):
        trial = self.get_object()
        new_status = request.data.get('new_status')
        reason_code = request.data.get('reason_code')

        if not new_status:
            return Response({'error': 'new_status is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            updated_trial = CRMLeadService.transition_trial_status(
                trial=trial,
                new_status=new_status,
                reason_code=reason_code,
                actor_user=request.user,
                db_alias=_get_db(request),
            )
            return Response(TrialBookingSerializer(updated_trial).data)
        except (ValueError, ValidationError) as exc:
            msg = exc.message if hasattr(exc, 'message') else str(exc)
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)


class TrialStatusHistoryViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = TrialStatusHistorySerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    ordering = ['-changed_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        qs = TrialStatusHistory.objects.using(alias).select_related('trial_booking')
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(trial_booking__branch_id__in=permitted_branches)
        trial_id = self.request.query_params.get('trial_booking_id')
        if trial_id:
            qs = qs.filter(trial_booking_id=trial_id)
        return qs


class LeadConversionViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = LeadConversionSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    ordering = ['-converted_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        qs = LeadConversion.objects.using(alias).select_related('lead', 'user_profile')
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(lead__branch_id__in=permitted_branches)
        lead_id = self.request.query_params.get('lead_id')
        if lead_id:
            qs = qs.filter(lead_id=lead_id)
        return qs


class SalesFollowupTaskViewSet(viewsets.ModelViewSet):
    serializer_class = SalesFollowupTaskSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    permission_action_map = {
        'create': 'crm.leads.create',
        'update': 'crm.leads.edit',
        'partial_update': 'crm.leads.edit',
        'destroy': 'crm.leads.delete',
        'complete': 'crm.leads.edit',
        'reschedule': 'crm.leads.edit',
        'cancel': 'crm.leads.edit',
        'work_queue': 'crm.leads.view',
    }
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['task_type', 'priority', 'outcome', 'lead__first_name', 'lead__last_name']
    ordering_fields = ['due_at', 'created_at', 'priority']
    ordering = ['due_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        qs = SalesFollowupTask.objects.using(alias).select_related(
            'lead', 'lead__branch', 'assigned_to_user', 'created_by_user'
        )
        if org:
            qs = qs.filter(lead__organization=org)
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(lead__branch_id__in=permitted_branches)
        lead_id = self.request.query_params.get('lead_id')
        if lead_id:
            qs = qs.filter(lead_id=lead_id)
        assigned_to = self.request.query_params.get('assigned_to_user_id') or self.request.query_params.get('assigned_to')
        if assigned_to:
            qs = qs.filter(assigned_to_user_id=assigned_to)
        status_val = self.request.query_params.get('status')
        if status_val:
            qs = qs.filter(status=status_val)
        priority = self.request.query_params.get('priority')
        if priority:
            qs = qs.filter(priority=priority)
        task_type = self.request.query_params.get('task_type')
        if task_type:
            qs = qs.filter(task_type=task_type)
        branch_id = self.request.query_params.get('branch_id') or self.request.query_params.get('branch')
        if branch_id:
            if permitted_branches is not None and str(branch_id) not in permitted_branches:
                return qs.none()
            qs = qs.filter(lead__branch_id=branch_id)

        now = timezone.now()
        today = now.date()

        is_overdue = self.request.query_params.get('is_overdue')
        if is_overdue and str(is_overdue).lower() in ('true', '1'):
            qs = qs.filter(status__in=['PENDING', 'IN_PROGRESS'], due_at__lt=now)

        due_today = self.request.query_params.get('due_today')
        if due_today and str(due_today).lower() in ('true', '1'):
            qs = qs.filter(status__in=['PENDING', 'IN_PROGRESS'], due_at__date=today)

        due_filter = self.request.query_params.get('due_filter')
        if due_filter == 'overdue':
            qs = qs.filter(status__in=['PENDING', 'IN_PROGRESS'], due_at__lt=now)
        elif due_filter == 'today':
            qs = qs.filter(status__in=['PENDING', 'IN_PROGRESS'], due_at__date=today)
        elif due_filter == 'upcoming':
            qs = qs.filter(status__in=['PENDING', 'IN_PROGRESS'], due_at__date__gt=today)
        elif due_filter == 'high_priority':
            qs = qs.filter(status__in=['PENDING', 'IN_PROGRESS'], priority__in=['HIGH', 'URGENT'])
        elif due_filter == 'completed':
            qs = qs.filter(status='COMPLETED')

        date_from = self.request.query_params.get('date_from')
        if date_from:
            parsed_from = parse_date(date_from)
            if parsed_from:
                qs = qs.filter(due_at__date__gte=parsed_from)

        date_to = self.request.query_params.get('date_to')
        if date_to:
            parsed_to = parse_date(date_to)
            if parsed_to:
                qs = qs.filter(due_at__date__lte=parsed_to)

        q = self.request.query_params.get('search') or self.request.query_params.get('q')
        if q:
            qs = qs.filter(
                Q(lead__first_name__icontains=q) |
                Q(lead__last_name__icontains=q) |
                Q(task_type__icontains=q) |
                Q(outcome__icontains=q)
            )
        return qs

    def perform_create(self, serializer):
        alias = _get_db(self.request)
        lead = serializer.validated_data.get('lead')
        if not lead:
            raise serializers.ValidationError({"lead": "Lead is required."})
        org = _get_org(self.request)
        if org and lead.organization_id != org.id:
            raise PermissionDenied("Cannot create follow-up task for a lead belonging to another organization.")
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None and lead.branch_id and str(lead.branch_id) not in permitted_branches:
            raise PermissionDenied("You do not have permission to create tasks for this lead's branch.")

        assigned_to = serializer.validated_data.get('assigned_to_user') or self.request.user
        task = CRMLeadService.create_followup_task(
            lead=lead,
            assigned_to_user=assigned_to,
            task_type=serializer.validated_data.get('task_type', 'CALL'),
            due_at=serializer.validated_data.get('due_at'),
            priority=serializer.validated_data.get('priority', 'NORMAL'),
            outcome=serializer.validated_data.get('outcome'),
            created_by_user=self.request.user,
            db_alias=alias,
        )
        serializer.instance = task

    @action(detail=False, methods=['get'], url_path='work-queue')
    def work_queue(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        qs = SalesFollowupTask.objects.using(alias).select_related('lead')
        if org:
            qs = qs.filter(lead__organization=org)
        permitted_branches = get_user_effective_branch_ids(request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(lead__branch_id__in=permitted_branches)

        assigned_to = request.query_params.get('assigned_to_user_id') or request.query_params.get('assigned_to')
        if assigned_to:
            qs = qs.filter(assigned_to_user_id=assigned_to)

        branch_id = request.query_params.get('branch_id') or request.query_params.get('branch')
        if branch_id:
            if permitted_branches is not None and str(branch_id) not in permitted_branches:
                return Response({
                    'counts': {
                        'overdue': 0,
                        'due_today': 0,
                        'due_later': 0,
                        'high_priority': 0,
                        'completed_today': 0,
                        'total_pending': 0,
                    }
                })
            qs = qs.filter(lead__branch_id=branch_id)

        now = timezone.now()
        today = now.date()

        overdue_count = qs.filter(status__in=['PENDING', 'IN_PROGRESS'], due_at__lt=now).count()
        due_today_count = qs.filter(status__in=['PENDING', 'IN_PROGRESS'], due_at__date=today).count()
        due_later_count = qs.filter(status__in=['PENDING', 'IN_PROGRESS'], due_at__date__gt=today).count()
        high_priority_count = qs.filter(status__in=['PENDING', 'IN_PROGRESS'], priority__in=['HIGH', 'URGENT']).count()
        completed_today_count = qs.filter(status='COMPLETED', updated_at__date=today).count()
        total_pending = qs.filter(status__in=['PENDING', 'IN_PROGRESS']).count()

        return Response({
            'counts': {
                'overdue': overdue_count,
                'due_today': due_today_count,
                'due_later': due_later_count,
                'high_priority': high_priority_count,
                'completed_today': completed_today_count,
                'total_pending': total_pending,
            }
        })

    @action(detail=True, methods=['post'], url_path='complete')
    def complete(self, request, pk=None):
        task = self.get_object()
        alias = _get_db(request)
        outcome = request.data.get('outcome', '').strip()
        next_followup_at = request.data.get('next_followup_at')
        next_dt = parse_datetime(next_followup_at) if next_followup_at else None
        log_activity = bool(request.data.get('log_activity', False))

        updated_task = CRMLeadService.complete_followup_task(
            task=task,
            outcome=outcome,
            next_followup_at=next_dt,
            log_activity=log_activity,
            actor_user=request.user,
            db_alias=alias,
        )
        return Response(SalesFollowupTaskSerializer(updated_task).data)

    @action(detail=True, methods=['post'], url_path='reschedule')
    def reschedule(self, request, pk=None):
        task = self.get_object()
        alias = _get_db(request)
        due_at_str = request.data.get('due_at')
        if not due_at_str:
            return Response({'error': 'due_at is required'}, status=status.HTTP_400_BAD_REQUEST)
        new_due = parse_datetime(due_at_str)
        if not new_due:
            return Response({'error': 'Invalid datetime format for due_at'}, status=status.HTTP_400_BAD_REQUEST)
        reason = request.data.get('reason', '')

        updated_task = CRMLeadService.reschedule_followup_task(
            task=task,
            new_due_at=new_due,
            reason=reason,
            actor_user=request.user,
            db_alias=alias,
        )
        return Response(SalesFollowupTaskSerializer(updated_task).data)

    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        task = self.get_object()
        alias = _get_db(request)
        reason = request.data.get('reason', '')
        updated_task = CRMLeadService.cancel_followup_task(
            task=task,
            reason=reason,
            actor_user=request.user,
            db_alias=alias,
        )
        return Response(SalesFollowupTaskSerializer(updated_task).data)


class CRMStageSlaPolicyViewSet(viewsets.ModelViewSet):
    serializer_class = CRMStageSlaPolicySerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.settings.view'
    permission_action_map = {
        'create': 'crm.settings.edit',
        'update': 'crm.settings.edit',
        'partial_update': 'crm.settings.edit',
        'destroy': 'crm.settings.edit',
    }
    ordering = ['display_order', 'created_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        qs = CRMStageSlaPolicy.objects.using(alias).all()
        if org:
            qs = qs.filter(organization=org)
            if not qs.exists():
                defaults = [
                    ('NEW_LEAD', 'New Lead', 15, 'MINUTES', True, False, None, None, 1),
                    ('TRIAL_BOOKED', 'Trial Booked', 2, 'HOURS', True, False, None, None, 2),
                    ('TRIAL_ATTENDED', 'Trial Attended', 2, 'HOURS', True, True, 24, 'HOURS', 3),
                    ('FOLLOW_UP_PENDING', 'Follow-up Pending', 4, 'HOURS', True, True, 24, 'HOURS', 4),
                    ('INTERESTED', 'Interested', 4, 'HOURS', True, False, None, None, 5),
                    ('HOT_LEAD', 'Hot Lead', 1, 'HOURS', True, True, 6, 'HOURS', 6),
                    ('PAYMENT_PENDING', 'Payment Pending', 24, 'HOURS', True, True, 48, 'HOURS', 7),
                ]
                for stage, label, val, unit, en, esc_en, esc_v, esc_u, order in defaults:
                    CRMStageSlaPolicy.objects.using(alias).get_or_create(
                        organization=org,
                        canonical_stage=stage,
                        defaults={
                            'display_label': label,
                            'response_target_value': val,
                            'response_target_unit': unit,
                            'is_enabled': en,
                            'escalation_enabled': esc_en,
                            'escalation_after_value': esc_v,
                            'escalation_after_unit': esc_u,
                            'display_order': order,
                        },
                    )
                qs = CRMStageSlaPolicy.objects.using(alias).filter(organization=org)
        return qs

    def perform_create(self, serializer):
        org = _get_org(self.request)
        alias = _get_db(self.request)
        instance = serializer.save(organization=org)
        record_business_audit(
            organization=org,
            module='crm',
            action_code='CRM_SLA_POLICY_CREATED',
            entity_type='CRMStageSlaPolicy',
            entity_id=instance.id,
            actor_user=self.request.user if (hasattr(self.request, 'user') and getattr(self.request.user, 'is_authenticated', False) and hasattr(self.request.user, 'organization_id')) else None,
            metadata={'stage': instance.canonical_stage, 'target': f"{instance.response_target_value} {instance.response_target_unit}"},
            db_alias=alias,
        )

    def perform_update(self, serializer):
        org = _get_org(self.request)
        alias = _get_db(self.request)
        instance = serializer.save()
        record_business_audit(
            organization=org,
            module='crm',
            action_code='CRM_SLA_POLICY_UPDATED',
            entity_type='CRMStageSlaPolicy',
            entity_id=instance.id,
            actor_user=self.request.user if (hasattr(self.request, 'user') and getattr(self.request.user, 'is_authenticated', False) and hasattr(self.request.user, 'organization_id')) else None,
            metadata={'stage': instance.canonical_stage, 'target': f"{instance.response_target_value} {instance.response_target_unit}"},
            db_alias=alias,
        )


class CRMStageAutomationRuleViewSet(viewsets.ModelViewSet):
    serializer_class = CRMStageAutomationRuleSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.settings.view'
    permission_action_map = {
        'create': 'crm.settings.edit',
        'update': 'crm.settings.edit',
        'partial_update': 'crm.settings.edit',
        'destroy': 'crm.settings.edit',
    }
    ordering = ['priority', 'created_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        if not org:
            return CRMStageAutomationRule.objects.none()
        from .services_stage_automation import CRMStageAutomationService
        # Ensure default automation rules are seeded
        CRMStageAutomationService.get_rules_for_event(org, trigger_event='FOLLOWUP_COMPLETED', db_alias=alias)
        return CRMStageAutomationRule.objects.using(alias).filter(organization=org).order_by('priority', 'created_at')

    def perform_create(self, serializer):
        org = _get_org(self.request)
        alias = _get_db(self.request)
        instance = serializer.save(organization=org)
        record_business_audit(
            organization=org,
            module='crm',
            action_code='CRM_STAGE_AUTOMATION_RULE_CREATED',
            entity_type='CRMStageAutomationRule',
            entity_id=instance.id,
            actor_user=self.request.user if (hasattr(self.request, 'user') and getattr(self.request.user, 'is_authenticated', False) and hasattr(self.request.user, 'organization_id')) else None,
            metadata={'event': instance.trigger_event, 'to_stage': instance.to_stage},
            db_alias=alias,
        )

    def perform_update(self, serializer):
        org = _get_org(self.request)
        alias = _get_db(self.request)
        instance = serializer.save()
        record_business_audit(
            organization=org,
            module='crm',
            action_code='CRM_STAGE_AUTOMATION_RULE_UPDATED',
            entity_type='CRMStageAutomationRule',
            entity_id=instance.id,
            actor_user=self.request.user if (hasattr(self.request, 'user') and getattr(self.request.user, 'is_authenticated', False) and hasattr(self.request.user, 'organization_id')) else None,
            metadata={'event': instance.trigger_event, 'to_stage': instance.to_stage, 'is_enabled': instance.is_enabled},
            db_alias=alias,
        )

    def perform_destroy(self, instance):
        org = _get_org(self.request)
        alias = _get_db(self.request)
        record_business_audit(
            organization=org,
            module='crm',
            action_code='CRM_STAGE_AUTOMATION_RULE_DELETED',
            entity_type='CRMStageAutomationRule',
            entity_id=instance.id,
            actor_user=self.request.user if (hasattr(self.request, 'user') and getattr(self.request.user, 'is_authenticated', False) and hasattr(self.request.user, 'organization_id')) else None,
            metadata={'event': instance.trigger_event, 'to_stage': instance.to_stage},
            db_alias=alias,
        )
        instance.delete(using=alias)



class CRMTrialReminderPolicyViewSet(viewsets.ViewSet):
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.settings.view'
    permission_action_map = {
        'list': 'crm.settings.view',
        'create': 'crm.settings.edit',
        'update': 'crm.settings.edit',
        'partial_update': 'crm.settings.edit',
    }

    def list(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'error': 'Organization context missing'}, status=status.HTTP_400_BAD_REQUEST)

        policy, _ = CRMTrialReminderPolicy.objects.using(alias).get_or_create(
            organization=org,
            defaults={
                'immediate_whatsapp': True,
                'immediate_email': True,
                'immediate_sms': False,
                'reminder_offsets': [1440, 120, 30],
                'ask_attendance_confirmation': True,
                'confirmation_wait_duration_value': 2,
                'confirmation_wait_duration_unit': 'HOURS',
                'no_response_action': 'CREATE_FOLLOWUP',
                'ai_calling_enabled': False,
            }
        )
        return Response(CRMTrialReminderPolicySerializer(policy).data)

    def create(self, request):
        return self._save(request)

    def update(self, request, pk=None):
        return self._save(request)

    def partial_update(self, request, pk=None):
        return self._save(request)

    def _save(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'error': 'Organization context missing'}, status=status.HTTP_400_BAD_REQUEST)

        policy, _ = CRMTrialReminderPolicy.objects.using(alias).get_or_create(
            organization=org,
            defaults={
                'immediate_whatsapp': True,
                'immediate_email': True,
                'immediate_sms': False,
                'reminder_offsets': [1440, 120, 30],
            }
        )
        serializer = CRMTrialReminderPolicySerializer(policy, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated_policy = serializer.save()

        record_business_audit(
            organization=org,
            module='crm',
            action_code='CRM_TRIAL_REMINDER_POLICY_UPDATED',
            entity_type='CRMTrialReminderPolicy',
            entity_id=updated_policy.id,
            actor_user=getattr(request, 'user', None),
            metadata={'whatsapp': updated_policy.immediate_whatsapp, 'email': updated_policy.immediate_email, 'offsets': updated_policy.reminder_offsets},
            db_alias=alias,
        )
        return Response(CRMTrialReminderPolicySerializer(updated_policy).data)


class CRMCommunicationChannelsViewSet(viewsets.ViewSet):
    """
    Returns safe status overview of communication channel integrations.
    NO secrets or private credentials are ever returned to the frontend.
    Inspects tenant Integrations and ProviderRegistry.
    """
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.communications.view'

    def list(self, request):
        alias = _get_db(request)
        org = _get_org(request)

        from .models_infra import Integration

        # Active integrations in tenant database
        integrations = {
            i.provider.upper(): i
            for i in Integration.objects.using(alias).filter(status='ACTIVE')
        }

        # Resolve WhatsApp status
        wa_adapter, wa_integ = CommunicationProviderRegistry.resolve_for_tenant('WHATSAPP')
        wa_connected = bool(wa_adapter and wa_adapter.is_configured())
        wa_sender = 'Not set'
        if wa_integ and wa_integ.configuration:
            raw_s = wa_integ.configuration.get('sender_id') or wa_integ.configuration.get('phone_number_id') or ''
            wa_sender = f"+91******{raw_s[-4:]}" if len(raw_s) >= 4 else (raw_s or 'Not set')

        # Resolve Email status
        email_adapter, email_integ = CommunicationProviderRegistry.resolve_for_tenant('EMAIL')
        email_connected = bool(email_adapter and email_adapter.is_configured())
        email_sender = 'welcome@sweat.fit'
        if email_integ and email_integ.configuration:
            email_sender = email_integ.configuration.get('from_email') or 'welcome@sweat.fit'

        # Resolve SMS status
        sms_adapter, sms_integ = CommunicationProviderRegistry.resolve_for_tenant('SMS')
        sms_connected = bool(sms_adapter and sms_adapter.is_configured())
        sms_sender = 'SWTFIT'
        if sms_integ and sms_integ.configuration:
            sms_sender = sms_integ.configuration.get('sender_id') or 'SWTFIT'

        # Resolve Voice (Sarvam) status
        voice_adapter, voice_integ = CommunicationProviderRegistry.resolve_for_tenant('VOICE', provider_preference='SARVAM')
        voice_is_fully_configured = bool(voice_adapter and voice_adapter.is_configured())

        voice_sender = 'Not configured'
        if voice_integ and voice_integ.configuration:
            raw_phone = voice_integ.configuration.get('agent_phone_number') or ''
            if len(raw_phone) >= 4:
                voice_sender = f"+91******{raw_phone[-4:]}"
            elif raw_phone:
                voice_sender = raw_phone

        # Determine accurate status:
        # - CONNECTED: Integration is ACTIVE, and all telephony + credentials are valid (is_configured == True)
        # - CONFIGURED: Integration record exists and is ACTIVE, but missing required parameters/credentials
        # - NOT_CONFIGURED: No active Integration record found for Sarvam
        if voice_integ and voice_integ.status == 'ACTIVE' and voice_is_fully_configured:
            voice_status = 'CONNECTED'
        elif voice_integ and voice_integ.status == 'ACTIVE':
            voice_status = 'CONFIGURED'
        else:
            voice_status = 'NOT_CONFIGURED'

        channels = [
            {
                'id': 'whatsapp',
                'name': 'WhatsApp Business API',
                'channel_type': 'WHATSAPP',
                'provider': wa_adapter.provider_name if wa_adapter else 'Unconfigured',
                'status': 'CONNECTED' if wa_connected else 'NOT_CONFIGURED',
                'is_configured': wa_connected,
                'sender_identity': wa_sender,
                'description': 'Automated booking confirmations, trial reminders, and lead follow-ups via WhatsApp.',
                'capabilities': wa_adapter.capabilities if wa_adapter else ['OUTBOUND', 'INBOUND_WEBHOOK', 'TEMPLATES', 'DELIVERY_RECEIPTS'],
                'implemented_adapters': ['MetaWhatsAppAdapter', 'GupshupWhatsAppAdapter'],
                'last_sync_at': wa_integ.last_sync_at if wa_integ else None,
            },
            {
                'id': 'email',
                'name': 'Transactional Email (SMTP/SES)',
                'channel_type': 'EMAIL',
                'provider': email_adapter.provider_name if email_adapter else 'SMTP',
                'status': 'CONNECTED' if email_connected else 'NOT_CONFIGURED',
                'is_configured': email_connected,
                'sender_identity': email_sender,
                'description': 'Welcome emails, rich schedule reminders, and invoice notifications.',
                'capabilities': email_adapter.capabilities if email_adapter else ['OUTBOUND', 'DELIVERY_RECEIPTS'],
                'implemented_adapters': ['SMTPEmailAdapter', 'SESEmailAdapter'],
                'last_sync_at': email_integ.last_sync_at if email_integ else None,
            },
            {
                'id': 'sms',
                'name': 'SMS Gateway (DLT / Telecom)',
                'channel_type': 'SMS',
                'provider': sms_adapter.provider_name if sms_adapter else 'Unconfigured',
                'status': 'CONNECTED' if sms_connected else 'NOT_CONFIGURED',
                'is_configured': sms_connected,
                'sender_identity': sms_sender,
                'description': 'High-priority OTP delivery and critical trial check-in reminders.',
                'capabilities': sms_adapter.capabilities if sms_adapter else ['OUTBOUND', 'DELIVERY_RECEIPTS'],
                'implemented_adapters': ['TwilioSMSAdapter', 'MSG91SMSAdapter', 'GupshupSMSAdapter'],
                'last_sync_at': sms_integ.last_sync_at if sms_integ else None,
            },
            {
                'id': 'ai_calling',
                'name': 'Sarvam AI Voice Agent',
                'channel_type': 'VOICE_AI',
                'provider': 'SARVAM',
                'status': voice_status,
                'is_configured': voice_is_fully_configured,
                'sender_identity': voice_sender,
                'description': 'Autonomous conversational AI voice agent for manual Lead 360 outbound qualification calls.',
                'capabilities': voice_adapter.capabilities if voice_adapter else ['OUTBOUND_CALL', 'WEBHOOK_STATUS', 'TRANSCRIPT', 'AGENT_VARIABLES'],
                'implemented_adapters': ['SarvamVoiceAdapter'],
                'last_sync_at': voice_integ.last_sync_at if voice_integ else None,
            },
        ]
        return Response(channels)


class CommunicationMessageViewSet(viewsets.ReadOnlyModelViewSet):
    """
    ViewSet for listing and retrieving customer communication records.
    Provides action /send/ to dispatch outbound messages with consent enforcement.
    """
    serializer_class = CommunicationMessageSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.communications.view'
    permission_action_map = {
        'send': 'crm.communications.send',
    }
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['recipient', 'sender', 'subject', 'body_snapshot', 'sender_identifier']
    ordering = ['-created_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        if not org:
            return CommunicationMessage.objects.none()

        qs = CommunicationMessage.objects.using(alias).filter(
            organization=org,
        ).select_related(
            'lead', 'created_by_user', 'template', 'related_trial', 'related_followup', 'in_reply_to',
        ).prefetch_related('status_events', 'replies')

        # Filter by lead_id
        lead_id = self.request.query_params.get('lead_id')
        if lead_id:
            qs = qs.filter(lead_id=lead_id)

        # Filter by channel
        channel = self.request.query_params.get('channel')
        if channel:
            qs = qs.filter(channel=channel.upper())

        # Filter by direction
        direction = self.request.query_params.get('direction')
        if direction:
            qs = qs.filter(direction=direction.upper())

        # Filter by status
        status_val = self.request.query_params.get('status')
        if status_val:
            qs = qs.filter(status=status_val.upper())

        # Filter by resolution_status
        res_status = self.request.query_params.get('resolution_status')
        if res_status:
            qs = qs.filter(resolution_status=res_status.upper())

        # Branch scoping: enforce branch isolation on lead communications
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(
                Q(lead__branch_id__in=permitted_branches) |
                Q(related_trial__branch_id__in=permitted_branches) |
                Q(lead__isnull=True)
            )

        return qs

    @action(detail=False, methods=['post'], url_path='send')
    def send(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'error': 'Organization context missing'}, status=status.HTTP_400_BAD_REQUEST)

        serializer = CommunicationSendInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        lead = None
        if data.get('lead_id'):
            try:
                lead = Lead.objects.using(alias).get(id=data['lead_id'], organization=org)
            except Lead.DoesNotExist:
                return Response({'error': 'Lead not found'}, status=status.HTTP_404_NOT_FOUND)

            # Check branch access
            permitted_branches = get_user_effective_branch_ids(request.user, alias)
            if permitted_branches is not None and lead.branch_id and str(lead.branch_id) not in permitted_branches:
                raise PermissionDenied("You do not have permission to send communications to leads in this branch.")

        template = None
        if data.get('template_id'):
            from .models_govern import NotificationTemplate
            try:
                template = NotificationTemplate.objects.using(alias).get(id=data['template_id'], organization=org)
            except NotificationTemplate.DoesNotExist:
                return Response({'error': 'NotificationTemplate not found'}, status=status.HTTP_404_NOT_FOUND)

        trial = None
        if data.get('related_trial_id'):
            trial = TrialBooking.objects.using(alias).filter(id=data['related_trial_id'], organization=org).first()

        followup = None
        if data.get('related_followup_id'):
            followup = SalesFollowupTask.objects.using(alias).filter(id=data['related_followup_id'], organization=org).first()

        from .security_utils import is_masked_phone
        recipient_val = (data.get('recipient') or '').strip()
        if lead and (not recipient_val or is_masked_phone(recipient_val)):
            if data['channel'] == 'EMAIL':
                recipient_val = (lead.email_normalized or '').strip()
            else:
                recipient_val = (lead.phone_normalized or '').strip()
        if not recipient_val:
            return Response(
                {'error': 'Recipient phone or email is not available on this lead.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            msg = CommunicationService.send_communication(
                organization=org,
                channel=data['channel'],
                recipient=recipient_val,
                lead=lead,
                template=template,
                subject=data.get('subject', ''),
                body=data.get('body', ''),
                purpose=data.get('purpose', 'TRANSACTIONAL'),
                idempotency_key=data.get('idempotency_key'),
                trigger_type=data.get('trigger_type', 'MANUAL'),
                related_trial=trial,
                related_followup=followup,
                created_by_user=request.user,
                provider_preference=data.get('provider_preference'),
            )
            return Response(
                CommunicationMessageSerializer(msg, context={'request': request}).data,
                status=status.HTTP_201_CREATED,
            )
        except ConsentViolationError as cve:
            return Response({'error': str(cve), 'code': 'CONSENT_DENIED'}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.error("Error in CommunicationMessageViewSet.send: %s", exc)
            return Response({'error': str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class CRMAttentionPolicyViewSet(viewsets.ModelViewSet):
    """
    ViewSet for tenant-configurable CRM Attention & Next Action rules.
    """
    serializer_class = CRMAttentionPolicySerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.settings.view'
    permission_action_map = {
        'create': 'crm.settings.edit',
        'update': 'crm.settings.edit',
        'partial_update': 'crm.settings.edit',
        'destroy': 'crm.settings.edit',
    }

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        qs = CRMAttentionPolicy.objects.using(alias).all()
        if org:
            qs = qs.filter(organization=org)
            if not qs.exists():
                CRMAttentionPolicy.objects.using(alias).get_or_create(organization=org)
                qs = CRMAttentionPolicy.objects.using(alias).filter(organization=org)
        return qs

    def perform_create(self, serializer):
        org = _get_org(self.request)
        alias = _get_db(self.request)
        instance = serializer.save(organization=org)
        record_business_audit(
            organization=org,
            module='crm',
            action_code='CRM_ATTENTION_POLICY_CREATED',
            entity_type='CRMAttentionPolicy',
            entity_id=instance.id,
            actor_user=self.request.user if (hasattr(self.request, 'user') and getattr(self.request.user, 'is_authenticated', False) and hasattr(self.request.user, 'organization_id')) else None,
            db_alias=alias,
        )

    def perform_update(self, serializer):
        org = _get_org(self.request)
        alias = _get_db(self.request)
        instance = serializer.save()
        record_business_audit(
            organization=org,
            module='crm',
            action_code='CRM_ATTENTION_POLICY_UPDATED',
            entity_type='CRMAttentionPolicy',
            entity_id=instance.id,
            actor_user=self.request.user if (hasattr(self.request, 'user') and getattr(self.request.user, 'is_authenticated', False) and hasattr(self.request.user, 'organization_id')) else None,
            db_alias=alias,
        )


class CRMAgentAssignmentConfigViewSet(viewsets.ViewSet):
    """
    ViewSet for managing tenant-configurable sales roles and agent eligibility.
    """
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.settings.view'
    permission_action_map = {
        'list': 'crm.settings.view',
        'create': 'crm.settings.edit',
        'update': 'crm.settings.edit',
        'partial_update': 'crm.settings.edit',
    }

    def list(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'error': 'Organization context missing'}, status=status.HTTP_400_BAD_REQUEST)

        config, created = CRMAgentAssignmentConfig.objects.using(alias).get_or_create(
            organization=org,
            defaults={
                'allowed_role_codes': ['SALES_REP', 'BRANCH_MANAGER', 'FRONT_DESK', 'ORG_ADMIN'],
                'require_branch_match': True,
                'allow_all_staff_fallback': True,
            }
        )
        # Preserve an intentionally empty saved selection; seed defaults only on creation.

        from .models_rbac import Role, RoleAssignment
        roles_qs = Role.objects.using(alias).filter(organization=org, is_active=True).order_by('name')

        # Active staff and workforce users in this organization (excluding customer members and leads)
        staff_users_qs = TenantUser.objects.using(alias).filter(
            organization=org,
            status='ACTIVE',
        ).exclude(
            user_type__in=['MEMBER', 'LEAD']
        )

        role_data = []
        for r in roles_qs:
            # Count distinct active staff members who hold this role (matching by direct FK, code, or name)
            user_count = staff_users_qs.filter(
                role_assignments__is_active=True,
            ).filter(
                Q(role_assignments__role=r) |
                Q(role_assignments__role__code__iexact=r.code) |
                Q(role_assignments__role__name__iexact=r.name)
            ).exclude(
                role_assignments__status='INACTIVE'
            ).distinct().count()

            role_data.append({
                'id': str(r.id),
                'code': r.code,
                'name': r.name,
                'scope': r.scope,
                'description': r.description or '',
                'user_count': user_count,
                'is_system': bool(r.is_system or r.is_system_role),
            })

        # Fetch all active staff users with prefetched relationships
        users_qs = staff_users_qs.prefetch_related(
            'role_assignments__role',
            'home_branch'
        ).order_by('first_name', 'last_name')

        users_data = []
        for u in users_qs:
            user_roles = []
            for ra in u.role_assignments.all():
                if ra.role and ra.is_active and str(ra.status or 'ACTIVE').upper() != 'INACTIVE':
                    user_roles.append({
                        'id': str(ra.role.id),
                        'code': ra.role.code,
                        'name': ra.role.name,
                        'scope': getattr(ra.role, 'scope', 'BRANCH'),
                        'scope_type': ra.scope_type,
                    })

            users_data.append({
                'id': str(u.id),
                'name': f"{u.first_name} {u.last_name}".strip() or u.email,
                'email': u.email,
                'user_type': u.user_type,
                'home_branch_id': str(u.home_branch_id) if u.home_branch_id else None,
                'home_branch_name': u.home_branch.name if u.home_branch else None,
                'roles': user_roles,
            })

        res_data = CRMAgentAssignmentConfigSerializer(config).data
        res_data['available_roles'] = role_data
        res_data['available_users'] = users_data
        return Response(res_data)

    def create(self, request):
        return self._save(request)

    def update(self, request, pk=None):
        return self._save(request)

    def partial_update(self, request, pk=None):
        return self._save(request)

    def _save(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'error': 'Organization context missing'}, status=status.HTTP_400_BAD_REQUEST)

        config, _ = CRMAgentAssignmentConfig.objects.using(alias).get_or_create(
            organization=org,
            defaults={
                'allowed_role_codes': ['SALES_REP', 'BRANCH_MANAGER', 'FRONT_DESK', 'ORG_ADMIN'],
                'require_branch_match': True,
            }
        )

        serializer = CRMAgentAssignmentConfigSerializer(config, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated_config = serializer.save()

        record_business_audit(
            organization=org,
            module='crm',
            action_code='CRM_AGENT_ASSIGNMENT_CONFIG_UPDATED',
            entity_type='CRMAgentAssignmentConfig',
            entity_id=updated_config.id,
            actor_user=getattr(request, 'user', None),
            metadata={
                'allowed_role_codes': updated_config.allowed_role_codes,
                'excluded_user_ids': updated_config.excluded_user_ids,
                'require_branch_match': updated_config.require_branch_match,
                'allow_all_staff_fallback': updated_config.allow_all_staff_fallback,
                'assignment_mode_allowed': updated_config.assignment_mode_allowed,
                'default_assignment_mode': updated_config.default_assignment_mode,
                'auto_assignment_strategy': updated_config.auto_assignment_strategy,
                'allow_unassigned_fallback': updated_config.allow_unassigned_fallback,
                'consider_leave_availability': updated_config.consider_leave_availability,
                'notify_manager_on_unassigned': updated_config.notify_manager_on_unassigned,
            },
            db_alias=alias,
        )

        return self.list(request)


class CRMCampaignPerformanceViewSet(viewsets.ViewSet):
    """
    Marketing acquisition campaign performance analytics workspace.
    Groups LeadAttribution by (campaign_name, platform) and computes:
    - Leads generated
    - Trials booked
    - Converted members
    - Conversion rate
    - Paid revenue (strictly from paid Orders / successful transactions)
    Plus drill-down endpoints for explainability.
    """
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.view'
    permission_action_map = {
        'list': 'crm.leads.view',
        'leads': 'crm.leads.view',
        'trials': 'crm.leads.view',
        'conversions': 'crm.leads.view',
        'revenue': 'crm.leads.view',
        'redemptions': 'crm.leads.view',
        'platforms': 'crm.leads.view',
        'create': 'crm.leads.edit',
    }

    def list(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'summary': {}, 'campaigns': []})

        from .models_crm import LeadAttribution, Lead, TrialBooking, LeadConversion
        from .models_commerce import Order

        qs = LeadAttribution.objects.using(alias).filter(organization=org).select_related('lead', 'lead__branch')

        # Filters
        branch_id = request.query_params.get('branch_id') or request.query_params.get('branch')
        if branch_id and branch_id != 'ALL':
            qs = qs.filter(lead__branch_id=branch_id)

        platform = request.query_params.get('platform')
        if platform and platform != 'ALL':
            qs = qs.filter(Q(platform__iexact=platform) | Q(utm_source__iexact=platform))

        source = request.query_params.get('source')
        if source and source != 'ALL':
            qs = qs.filter(Q(lead_source_id=source) | Q(utm_source__iexact=source))

        start_date = request.query_params.get('start_date')
        if start_date:
            qs = qs.filter(captured_at__date__gte=start_date)

        end_date = request.query_params.get('end_date')
        if end_date:
            qs = qs.filter(captured_at__date__lte=end_date)

        search = request.query_params.get('search')
        if search and search.strip():
            s = search.strip()
            qs = qs.filter(
                Q(campaign_name__icontains=s) |
                Q(platform__icontains=s) |
                Q(utm_campaign__icontains=s) |
                Q(utm_source__icontains=s) |
                Q(utm_medium__icontains=s)
            )

        campaign_map = {}
        for attr in qs:
            camp_name = (attr.campaign_name or attr.utm_campaign or 'Direct / Unattributed').strip()
            plat = (attr.platform or attr.utm_source or 'Direct').strip().upper()
            key = (camp_name, plat)
            if key not in campaign_map:
                campaign_map[key] = {
                    'campaign_name': camp_name,
                    'platform': plat,
                    'lead_ids': set(),
                    'utm_source': attr.utm_source or plat,
                    'utm_medium': attr.utm_medium or '',
                    'utm_campaign': attr.utm_campaign or camp_name,
                    'utm_content': attr.utm_content or '',
                    'utm_term': attr.utm_term or '',
                    'first_captured_at': attr.captured_at or attr.created_at,
                    'branches': set(),
                }
            campaign_map[key]['lead_ids'].add(attr.lead_id)
            if attr.lead and getattr(attr.lead, 'branch', None):
                campaign_map[key]['branches'].add(attr.lead.branch.name)
            if attr.captured_at and (not campaign_map[key]['first_captured_at'] or attr.captured_at < campaign_map[key]['first_captured_at']):
                campaign_map[key]['first_captured_at'] = attr.captured_at

        all_lead_ids = set()
        for data in campaign_map.values():
            all_lead_ids.update(data['lead_ids'])

        trials_per_lead = {}
        if all_lead_ids:
            for row in TrialBooking.objects.using(alias).filter(lead_id__in=all_lead_ids).values('lead_id'):
                lid = row['lead_id']
                trials_per_lead[lid] = trials_per_lead.get(lid, 0) + 1

        conversions = list(
            LeadConversion.objects.using(alias).filter(lead_id__in=all_lead_ids).values('id', 'lead_id', 'order_id')
        ) if all_lead_ids else []

        conversions_per_lead = {}
        order_ids = set()
        for conv in conversions:
            lid = conv['lead_id']
            conversions_per_lead[lid] = conversions_per_lead.get(lid, 0) + 1
            if conv['order_id']:
                order_ids.add(conv['order_id'])

        paid_orders_map = {}
        if order_ids:
            for ord_obj in Order.objects.using(alias).filter(id__in=order_ids, status='PAID').values('id', 'total_amount'):
                paid_orders_map[ord_obj['id']] = ord_obj['total_amount']

        results = []
        for (camp_name, plat), data in campaign_map.items():
            l_ids = data['lead_ids']
            leads_count = len(l_ids)
            trials_count = sum(trials_per_lead.get(lid, 0) for lid in l_ids)
            conv_count = sum(conversions_per_lead.get(lid, 0) for lid in l_ids)
            c_rate = round((conv_count / leads_count * 100), 1) if leads_count > 0 else 0.0

            camp_order_ids = {conv['order_id'] for conv in conversions if conv['lead_id'] in l_ids and conv['order_id']}
            camp_revenue = sum((paid_orders_map.get(oid, Decimal('0.00')) for oid in camp_order_ids), Decimal('0.00'))

            results.append({
                'id': f"{camp_name}::{plat}",
                'campaign_name': camp_name,
                'platform': plat,
                'leads_count': leads_count,
                'trials_count': trials_count,
                'conversions_count': conv_count,
                'conversion_rate': c_rate,
                'paid_revenue': str(camp_revenue),
                'utm_source': data.get('utm_source'),
                'utm_medium': data.get('utm_medium'),
                'utm_campaign': data.get('utm_campaign'),
                'utm_content': data.get('utm_content'),
                'utm_term': data.get('utm_term'),
                'created_at': data.get('first_captured_at').isoformat() if data.get('first_captured_at') else None,
                'branches': sorted(list(data.get('branches', []))),
                'status': 'ACTIVE',
            })

        results.sort(key=lambda x: (-x['leads_count'], -Decimal(x['paid_revenue'])))

        # Deduplicated summary metrics across all matching campaigns (zero double counting)
        tot_unique_leads = len(all_lead_ids)
        tot_unique_trials = sum(trials_per_lead.values())
        tot_unique_conversions = len(conversions_per_lead)
        all_order_ids = {conv['order_id'] for conv in conversions if conv['order_id']}
        tot_unique_revenue = sum((paid_orders_map.get(oid, Decimal('0.00')) for oid in all_order_ids), Decimal('0.00'))
        overall_conv_rate = round((tot_unique_conversions / tot_unique_leads * 100), 1) if tot_unique_leads > 0 else 0.0

        return Response({
            'summary': {
                'total_campaigns': len(results),
                'total_leads': tot_unique_leads,
                'total_trials': tot_unique_trials,
                'total_conversions': tot_unique_conversions,
                'overall_conversion_rate': overall_conv_rate,
                'total_paid_revenue': str(tot_unique_revenue),
            },
            'campaigns': results,
        })

    def create(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'error': 'Organization not found'}, status=status.HTTP_400_BAD_REQUEST)

        camp_name = (request.data.get('campaign_name') or '').strip()
        if not camp_name:
            return Response({'error': 'Campaign name is required'}, status=status.HTTP_400_BAD_REQUEST)

        platform = (request.data.get('platform') or 'META').strip().upper()
        utm_source = (request.data.get('utm_source') or platform.lower()).strip()
        utm_medium = (request.data.get('utm_medium') or 'cpc').strip()
        utm_campaign = (request.data.get('utm_campaign') or camp_name.lower().replace(' ', '_')).strip()
        utm_content = (request.data.get('utm_content') or '').strip()
        utm_term = (request.data.get('utm_term') or '').strip()
        landing_page = (request.data.get('landing_page_url') or 'https://sweatfitwellness.com/trial').strip()
        branch_id = request.data.get('branch_id')

        from .models_org import Branch
        from urllib.parse import urlencode

        branch = None
        if branch_id and branch_id != 'ALL':
            branch = Branch.objects.using(alias).filter(organization=org, id=branch_id).first()

        qp = {
            'utm_source': utm_source,
            'utm_medium': utm_medium,
            'utm_campaign': utm_campaign,
        }
        if utm_content:
            qp['utm_content'] = utm_content
        if utm_term:
            qp['utm_term'] = utm_term
        if branch:
            qp['branch'] = branch.code or str(branch.id)

        delim = '&' if '?' in landing_page else '?'
        tracking_url = f"{landing_page}{delim}{urlencode(qp)}"

        return Response({
            'id': f"{camp_name}::{platform}",
            'campaign_name': camp_name,
            'platform': platform,
            'utm_source': utm_source,
            'utm_medium': utm_medium,
            'utm_campaign': utm_campaign,
            'utm_content': utm_content,
            'utm_term': utm_term,
            'landing_page_url': landing_page,
            'tracking_url': tracking_url,
            'branch_name': branch.name if branch else 'All Branches',
            'branches': [branch.name] if branch else ['All Branches (Global)'],
            'created_at': timezone.now().isoformat(),
            'leads_count': 0,
            'trials_count': 0,
            'conversions_count': 0,
            'conversion_rate': 0.0,
            'paid_revenue': '0.00',
            'status': 'ACTIVE',
        }, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['get'], url_path='platforms')
    def platforms(self, request):
        alias = _get_db(request)
        org = _get_org(request)

        from .models_meta_leads import MetaPageConnection, MetaConnection

        platforms_list = []

        # 1. Meta Ads (Facebook & Instagram)
        meta_conn = MetaConnection.objects.using(alias).filter(organization=org).first()
        meta_pages = MetaPageConnection.objects.using(alias).filter(organization=org, is_active=True)
        pages_count = meta_pages.count()
        last_meta_lead = meta_pages.order_by('-last_lead_received_at').first()
        meta_status = 'CONNECTED' if meta_conn and meta_conn.status == 'CONNECTED' else ('ACTIVE' if pages_count > 0 else 'STANDBY')
        platforms_list.append({
            'platform': 'META',
            'label': 'Meta Ads (Facebook & Instagram)',
            'status': meta_status,
            'pages_count': pages_count,
            'last_lead_at': last_meta_lead.last_lead_received_at.isoformat() if last_meta_lead and last_meta_lead.last_lead_received_at else None,
            'details': f"{pages_count} active page(s) mapped to branch routing" if pages_count > 0 else "Webhook listener ready",
        })

        # 2. Google Ads
        platforms_list.append({
            'platform': 'GOOGLE',
            'label': 'Google Ads & Search',
            'status': 'ACTIVE',
            'pages_count': 0,
            'last_lead_at': None,
            'details': 'UTM parameter tracking active on landing pages',
        })

        # 3. WhatsApp Direct
        platforms_list.append({
            'platform': 'WHATSAPP',
            'label': 'WhatsApp Business Marketing',
            'status': 'ACTIVE',
            'pages_count': 0,
            'last_lead_at': None,
            'details': 'WhatsApp click-to-chat campaign attribution enabled',
        })

        # 4. Website Direct
        platforms_list.append({
            'platform': 'WEBSITE',
            'label': 'Direct Website & Landing Forms',
            'status': 'ACTIVE',
            'pages_count': 0,
            'last_lead_at': None,
            'details': 'Client trial booking widget and lead capture active',
        })

        return Response(platforms_list)

    @action(detail=False, methods=['get'], url_path='trials')
    def trials(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        campaign_name = request.query_params.get('campaign_name')
        platform = request.query_params.get('platform')

        from .models_crm import LeadAttribution, TrialBooking

        qs = LeadAttribution.objects.using(alias).filter(organization=org)
        if campaign_name:
            if campaign_name == 'Direct / Unattributed':
                qs = qs.filter(
                    (Q(campaign_name__isnull=True) | Q(campaign_name='')) &
                    (Q(utm_campaign__isnull=True) | Q(utm_campaign=''))
                )
            else:
                qs = qs.filter(Q(campaign_name=campaign_name) | Q(utm_campaign=campaign_name))
        if platform and platform != 'ALL':
            qs = qs.filter(Q(platform__iexact=platform) | Q(utm_source__iexact=platform))

        lead_ids = qs.values_list('lead_id', flat=True).distinct()
        trials_qs = TrialBooking.objects.using(alias).filter(lead_id__in=lead_ids).select_related('lead', 'branch', 'assigned_trainer_profile__employee_profile__user_profile__user').order_by('-scheduled_start')

        results = []
        for t in trials_qs:
            trainer_name = None
            if t.assigned_trainer_profile:
                try:
                    ep = t.assigned_trainer_profile.employee_profile
                    if ep and ep.user_profile and ep.user_profile.user:
                        u = ep.user_profile.user
                        trainer_name = f"{u.first_name} {u.last_name}".strip()
                except Exception:
                    pass
            results.append({
                'id': str(t.id),
                'lead_id': str(t.lead_id),
                'lead_name': f"{t.lead.first_name} {t.lead.last_name}".strip() if t.lead else 'Prospect',
                'phone_normalized': t.lead.phone_normalized if t.lead else None,
                'branch_name': t.branch.name if t.branch else 'All Branches',
                'scheduled_start': t.scheduled_start.isoformat() if t.scheduled_start else None,
                'scheduled_end': t.scheduled_end.isoformat() if t.scheduled_end else None,
                'status': t.status,
                'confirmation_status': getattr(t, 'confirmation_status', 'UNCONFIRMED'),
                'attended': (t.status == 'ATTENDED'),
                'trainer_name': trainer_name,
                'created_at': t.created_at.isoformat() if t.created_at else None,
            })
        return Response(results)

    @action(detail=False, methods=['get'], url_path='leads')
    def leads(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        campaign_name = request.query_params.get('campaign_name')
        platform = request.query_params.get('platform')

        from .models_crm import LeadAttribution, Lead
        from .serializers_crm import LeadSerializer

        qs = LeadAttribution.objects.using(alias).filter(organization=org)
        if campaign_name:
            if campaign_name == 'Direct / Unattributed':
                qs = qs.filter(
                    (Q(campaign_name__isnull=True) | Q(campaign_name='')) &
                    (Q(utm_campaign__isnull=True) | Q(utm_campaign=''))
                )
            else:
                qs = qs.filter(Q(campaign_name=campaign_name) | Q(utm_campaign=campaign_name))
        if platform and platform != 'ALL':
            qs = qs.filter(Q(platform__iexact=platform) | Q(utm_source__iexact=platform))

        lead_ids = qs.values_list('lead_id', flat=True).distinct()
        leads_qs = Lead.objects.using(alias).filter(id__in=lead_ids).select_related('branch', 'assigned_sales_user').order_by('-created_at')
        return Response(LeadSerializer(leads_qs, many=True).data)

    @action(detail=False, methods=['get'], url_path='conversions')
    def conversions(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        campaign_name = request.query_params.get('campaign_name')
        platform = request.query_params.get('platform')

        from .models_crm import LeadAttribution, LeadConversion
        from .models_commerce import Order

        qs = LeadAttribution.objects.using(alias).filter(organization=org)
        if campaign_name:
            if campaign_name == 'Direct / Unattributed':
                qs = qs.filter(
                    (Q(campaign_name__isnull=True) | Q(campaign_name='')) &
                    (Q(utm_campaign__isnull=True) | Q(utm_campaign=''))
                )
            else:
                qs = qs.filter(Q(campaign_name=campaign_name) | Q(utm_campaign=campaign_name))
        if platform and platform != 'ALL':
            qs = qs.filter(Q(platform__iexact=platform) | Q(utm_source__iexact=platform))

        lead_ids = qs.values_list('lead_id', flat=True).distinct()
        conversions = LeadConversion.objects.using(alias).filter(lead_id__in=lead_ids).select_related('lead', 'user_profile').order_by('-converted_at')

        results = []
        for conv in conversions:
            order = None
            if conv.order_id:
                order = Order.objects.using(alias).filter(id=conv.order_id).first()
            results.append({
                'id': str(conv.id),
                'lead_id': str(conv.lead_id),
                'lead_name': f"{conv.lead.first_name} {conv.lead.last_name}".strip(),
                'member_name': f"{conv.user_profile.first_name_snapshot} {conv.user_profile.last_name_snapshot}".strip(),
                'converted_at': conv.converted_at.isoformat(),
                'order_id': str(conv.order_id) if conv.order_id else None,
                'order_number': order.order_number if order else None,
                'order_total': str(order.total_amount) if order else '0.00',
                'order_status': order.status if order else None,
            })
        return Response(results)

    @action(detail=False, methods=['get'], url_path='revenue')
    def revenue(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        campaign_name = request.query_params.get('campaign_name')
        platform = request.query_params.get('platform')

        from .models_crm import LeadAttribution, LeadConversion
        from .models_commerce import Order, PaymentTransaction

        qs = LeadAttribution.objects.using(alias).filter(organization=org)
        if campaign_name:
            if campaign_name == 'Direct / Unattributed':
                qs = qs.filter(
                    (Q(campaign_name__isnull=True) | Q(campaign_name='')) &
                    (Q(utm_campaign__isnull=True) | Q(utm_campaign=''))
                )
            else:
                qs = qs.filter(Q(campaign_name=campaign_name) | Q(utm_campaign=campaign_name))
        if platform and platform != 'ALL':
            qs = qs.filter(Q(platform__iexact=platform) | Q(utm_source__iexact=platform))

        lead_ids = qs.values_list('lead_id', flat=True).distinct()
        order_ids = LeadConversion.objects.using(alias).filter(lead_id__in=lead_ids, order_id__isnull=False).values_list('order_id', flat=True).distinct()

        paid_orders = Order.objects.using(alias).filter(id__in=order_ids, status='PAID').select_related('lead', 'user_profile').order_by('-created_at')
        results = []
        for ord_obj in paid_orders:
            ptxn = PaymentTransaction.objects.using(alias).filter(order=ord_obj, status='SUCCESS').first()
            results.append({
                'order_id': str(ord_obj.id),
                'order_number': ord_obj.order_number,
                'lead_name': f"{ord_obj.lead.first_name} {ord_obj.lead.last_name}".strip() if ord_obj.lead else None,
                'amount': str(ord_obj.total_amount),
                'status': ord_obj.status,
                'payment_provider': ptxn.provider if ptxn else 'OFFLINE',
                'created_at': ord_obj.created_at.isoformat(),
            })
        return Response(results)

    @action(detail=False, methods=['get'], url_path='redemptions')
    def redemptions(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        campaign_name = request.query_params.get('campaign_name')

        from .models_discounts import DiscountRedemption
        from .serializers_discounts import DiscountRedemptionSerializer

        qs = DiscountRedemption.objects.using(alias).filter(campaign__organization=org).select_related('discount_code', 'campaign', 'user_profile', 'order')
        if campaign_name:
            qs = qs.filter(campaign__name=campaign_name)
        return Response(DiscountRedemptionSerializer(qs.order_by('-redeemed_at')[:100], many=True).data)


class CRMDashboardViewSet(viewsets.ViewSet):
    """
    CRMDashboardViewSet — Layer 2 Module B Phase 10: CRM Dashboard & Sales Analytics
    Authoritative backend aggregation of leads, funnel, attribution, trials,
    follow-ups, attention, agent/branch metrics, and verified commercial revenue.
    """
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.dashboard.view'
    permission_action_map = {
        'list': 'crm.dashboard.view',
    }

    def list(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'error': 'Organization not found'}, status=400)

        from django.core.cache import cache
        from .services_crm_dashboard import CRMDashboardService

        # 60-second Redis cache key based on org, user, and active query filters
        query_sig = '&'.join(f"{k}={v}" for k, v in sorted(request.query_params.items()))
        cache_key = f"crm_dash:{alias}:{org.id}:{getattr(request.user, 'id', 'anon')}:{query_sig}"
        cached_data = cache.get(cache_key)
        if cached_data is not None:
            return Response(cached_data)

        try:
            data = CRMDashboardService.get_dashboard_data(
                organization=org,
                user=request.user,
                filters=request.query_params,
                db_alias=alias,
            )
            # Cache for 60 seconds
            cache.set(cache_key, data, timeout=60)
            return Response(data)
        except PermissionDenied as e:
            return Response({'error': str(e)}, status=403)
        except ValidationError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception("CRM Dashboard aggregation failed")
            return Response({'error': 'Failed to load CRM dashboard metrics'}, status=500)

class InAppNotificationViewSet(viewsets.ModelViewSet):
    serializer_class = InAppNotificationSerializer
    permission_classes = [RequireActiveTenantAndOrg]
    filter_backends = [filters.OrderingFilter]
    ordering = ['-created_at']

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        user = self.request.user
        from .services_renewal_alerts import generate_renewal_and_followup_alerts
        generate_renewal_and_followup_alerts(alias, org)
        qs = InAppNotification.objects.using(alias).filter(user=user)
        if org:
            qs = qs.filter(organization=org)

        unread_only = self.request.query_params.get('unread')
        if unread_only and str(unread_only).lower() in ('true', '1'):
            qs = qs.filter(is_read=False)
        return qs

    @action(detail=False, methods=['get'], url_path='unread-count')
    def unread_count(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        qs = InAppNotification.objects.using(alias).filter(user=request.user, is_read=False)
        if org:
            qs = qs.filter(organization=org)
        return Response({'unread_count': qs.count()})

    @action(detail=True, methods=['post'], url_path='mark-read')
    def mark_read(self, request, pk=None):
        alias = _get_db(request)
        notification = self.get_object()
        if not notification.is_read:
            notification.is_read = True
            notification.read_at = timezone.now()
            notification.save(using=alias, update_fields=['is_read', 'read_at'])
        return Response(InAppNotificationSerializer(notification).data)

    @action(detail=False, methods=['post'], url_path='mark-all-read')
    def mark_all_read(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        now = timezone.now()
        qs = InAppNotification.objects.using(alias).filter(user=request.user, is_read=False)
        if org:
            qs = qs.filter(organization=org)
        count = qs.update(is_read=True, read_at=now)
        return Response({'marked_read': count})


class LeadTransferViewSet(viewsets.ViewSet):
    """
    ViewSet for bulk lead and pipeline transfers, RM offboarding reassignments, and audit history.
    """
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'crm'
    required_submodule = 'leads'
    required_permission = 'crm.leads.transfer'
    permission_action_map = {
        'source_reps': 'crm.leads.transfer',
        'preview': 'crm.leads.transfer',
        'execute': 'crm.leads.transfer',
        'rollback': 'crm.leads.transfer',
        'history': 'crm.leads.transfer',
    }

    @action(detail=False, methods=['get'], url_path='source-reps')
    def source_reps(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'error': 'Organization context missing'}, status=status.HTTP_400_BAD_REQUEST)

        from .services_lead_transfer import get_transfer_source_reps
        source_reps = get_transfer_source_reps(org, db_alias=alias)
        return Response({'source_reps': source_reps})

    @action(detail=False, methods=['post'], url_path='preview')
    def preview(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'error': 'Organization context missing'}, status=status.HTTP_400_BAD_REQUEST)

        from .services_lead_transfer import preview_transfer
        data = request.data or {}
        preview_data = preview_transfer(
            organization=org,
            source_user_id=data.get('source_user_id'),
            lead_ids=data.get('lead_ids'),
            is_all_matching=data.get('is_all_matching', False),
            branch_id=data.get('branch_id'),
            stage_filter=data.get('stage_filter'),
            include_converted=data.get('include_converted', True),
            include_lost=data.get('include_lost', True),
            db_alias=alias,
        )
        return Response(preview_data)

    @action(detail=False, methods=['post'], url_path='execute')
    def execute(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'error': 'Organization context missing'}, status=status.HTTP_400_BAD_REQUEST)

        from .services_lead_transfer import execute_transfer
        data = request.data or {}
        try:
            result = execute_transfer(
                organization=org,
                actor_user=request.user,
                source_user_id=data.get('source_user_id'),
                lead_ids=data.get('lead_ids'),
                is_all_matching=data.get('is_all_matching', False),
                target_user_ids=data.get('target_user_ids', []),
                transfer_mode=data.get('transfer_mode', 'ROUND_ROBIN'),
                custom_weights=data.get('custom_weights'),
                branch_id=data.get('branch_id'),
                stage_filter=data.get('stage_filter'),
                include_converted=data.get('include_converted', True),
                include_lost=data.get('include_lost', True),
                stop_auto_assign=data.get('stop_auto_assign', True),
                auto_switch_meta=data.get('auto_switch_meta', True),
                reason=data.get('reason', ''),
                db_alias=alias,
            )
            return Response(result, status=status.HTTP_200_OK)
        except ValidationError as e:
            return Response({'error': e.message_dict if hasattr(e, 'message_dict') else str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.exception("Failed to execute lead transfer")
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['post'], url_path='rollback')
    def rollback(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'error': 'Organization context missing'}, status=status.HTTP_400_BAD_REQUEST)

        from .services_lead_transfer import rollback_transfer
        batch_id = request.data.get('batch_id')
        if not batch_id:
            return Response({'error': 'batch_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            result = rollback_transfer(
                organization=org,
                batch_id=batch_id,
                actor_user=request.user,
                db_alias=alias,
            )
            return Response(result, status=status.HTTP_200_OK)
        except ValidationError as e:
            return Response({'error': e.message_dict if hasattr(e, 'message_dict') else str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.exception("Failed to rollback lead transfer")
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get'], url_path='history')
    def history(self, request):
        alias = _get_db(request)
        org = _get_org(request)
        if not org:
            return Response({'error': 'Organization context missing'}, status=status.HTTP_400_BAD_REQUEST)

        from .services_lead_transfer import get_transfer_history
        limit = int(request.query_params.get('limit', 50))
        history_data = get_transfer_history(org, db_alias=alias, limit=limit)
        return Response({'history': history_data})


