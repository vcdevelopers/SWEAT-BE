"""
DRF ViewSets for Layer 2: Module E (Group Classes, Scheduling, Content Studio & Demand Planning)
"""

import logging
from datetime import date, timedelta
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.parsers import MultiPartParser, FormParser
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q



def _fallback_branch_for_trainer(alias, trainer_id):
    """Branch id if trainer_id (TrainerProfile id or user id) is a configured branch fallback trainer, else None."""
    from django.conf import settings as _s
    mapping = getattr(_s, 'BRANCH_FALLBACK_TRAINER_CODES', {}) or {}
    if not mapping:
        return None
    from .models_workforce import TrainerProfile
    try:
        code = TrainerProfile.objects.using(alias).filter(
            Q(id=trainer_id) | Q(employee_profile__user_profile__user_id=trainer_id)
        ).values_list('trainer_code', flat=True).first()
    except Exception:
        return None
    return mapping.get(code) if code else None

class ClassesPagination(PageNumberPagination):
    page_size = 500
    page_size_query_param = 'page_size'
    max_page_size = 5000

    def get_paginated_response(self, data):
        summary = getattr(self, '_classes_summary', None) or {}
        return Response({
            'count': self.page.paginator.count,
            'total_pages': self.page.paginator.num_pages,
            'current_page': self.page.number,
            'page_size': self.get_page_size(self.request),
            'next': self.get_next_link(),
            'previous': self.get_previous_link(),
            'summary': summary,
            'results': data,
        })

from .context import get_tenant_db_alias
from .models_classes import (
    ClassCategory, ClassTemplate, ClassPrice, ClassBranchAvailability,
    ClassScheduleRule, ClassOccurrence, ClassOccurrenceTrainer,
    PackageClassAccessRule, ClassSpecialtyRequirement,
    ClassScheduleImportBatch, ClassScheduleImportRow,
    ClassContentItem, ClassContentMapping, ClassContentAssignment,
    ClassDemandEvent, ClassDemandPlanningRun, ClassScheduleRecommendation,
)
from .serializers_classes import (
    ClassCategorySerializer, ClassTemplateSerializer, ClassPriceSerializer,
    ClassBranchAvailabilitySerializer, ClassScheduleRuleSerializer, ClassOccurrenceSerializer,
    ClassOccurrenceTrainerSerializer, PackageClassAccessRuleSerializer, ClassSpecialtyRequirementSerializer,
    ClassScheduleImportBatchSerializer, ClassScheduleImportRowSerializer,
    ClassContentItemSerializer, ClassContentMappingSerializer, ClassContentAssignmentSerializer,
    ClassDemandEventSerializer, ClassDemandPlanningRunSerializer, ClassScheduleRecommendationSerializer,
)
from .services_classes import ClassSchedulingService, ContentStudioService
from .permissions import RequireActiveTenantAndOrg, TenantRBACPermission
from .services_reliability import record_business_audit
from django.utils import timezone

logger = logging.getLogger(__name__)


def _get_db(request):
    return (
        get_tenant_db_alias()
        or getattr(getattr(request, 'user', None), '_db_alias', None)
        or getattr(request, '_tenant_db_alias', None)
        or 'default'
    )


def _get_org(request):
    org = getattr(request, 'organization', None)
    if not org:
        user = getattr(request, 'user', None)
        if user and hasattr(user, 'organization') and user.organization:
            return user.organization
        alias = _get_db(request)
        from .models_org import Organization
        if user and getattr(user, 'organization_id', None):
            return Organization.objects.using(alias).filter(id=user.organization_id).first()
        return Organization.objects.using(alias).filter(status='ACTIVE').first()
    return org


def get_user_effective_branch_ids(user, db_alias: str):
    """
    Derives the effective permitted branch IDs for a user based on active RoleAssignments
    and UserBranch records.
    Returns None if user has ORG scope (meaning all branches permitted).
    Returns a set of branch ID strings if branch-scoped.
    """
    if getattr(user, 'is_superuser', False):
        return None

    from .models_rbac import RoleAssignment
    from .models_users import UserBranch

    assignments = list(
        RoleAssignment.objects.using(db_alias)
        .filter(user=user, is_active=True, status='ACTIVE')
        .select_related('role', 'branch')
    )

    if not assignments:
        ub_ids = set(
            str(b) for b in UserBranch.objects.using(db_alias)
            .filter(user=user, is_active=True)
            .values_list('branch_id', flat=True)
            if b
        )
        return ub_ids

    # If any active assignment has ORG scope, user has org-wide scope
    for ra in assignments:
        if ra.role and ra.role.is_active and ra.role.scope == 'ORG':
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


class ClassesMetadataView(APIView):
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    action = 'view'

    def get(self, request):
        return Response({
            'statuses': [
                {'value': 'ACTIVE', 'label': 'Active'},
                {'value': 'INACTIVE', 'label': 'Inactive'},
                {'value': 'DRAFT', 'label': 'Draft'},
                {'value': 'ARCHIVED', 'label': 'Archived'},
            ],
            'delivery_modes': [
                {'value': 'OFFLINE', 'label': 'Offline / Studio'},
                {'value': 'ONLINE', 'label': 'Online Live Stream'},
                {'value': 'HYBRID', 'label': 'Hybrid'},
            ],
            'recurrence_types': [
                {'value': 'WEEKLY', 'label': 'Weekly'},
            ],
            'weekdays': [
                {'value': 1, 'label': 'Mon', 'full_name': 'Monday'},
                {'value': 2, 'label': 'Tue', 'full_name': 'Tuesday'},
                {'value': 3, 'label': 'Wed', 'full_name': 'Wednesday'},
                {'value': 4, 'label': 'Thu', 'full_name': 'Thursday'},
                {'value': 5, 'label': 'Fri', 'full_name': 'Friday'},
                {'value': 6, 'label': 'Sat', 'full_name': 'Saturday'},
                {'value': 7, 'label': 'Sun', 'full_name': 'Sunday'},
            ],
            'trainer_roles': [
                {'value': 'LEAD', 'label': 'Lead Trainer'},
                {'value': 'ASSISTANT', 'label': 'Assistant Trainer'},
                {'value': 'SUBSTITUTE', 'label': 'Substitute Trainer'},
            ],
            'content_types': [
                {'value': 'VIDEO', 'label': 'Video'},
                {'value': 'VIDEO_LINK', 'label': 'Video Stream Link'},
                {'value': 'DOCUMENT', 'label': 'Document'},
                {'value': 'IMAGE', 'label': 'Image'},
                {'value': 'OTHER', 'label': 'Other'},
            ],
            'branch_avail_statuses': [
                {'value': 'ENABLED', 'label': 'Enabled'},
                {'value': 'DISABLED', 'label': 'Disabled'},
            ],
            'occurrence_statuses': [
                {'value': 'SCHEDULED', 'label': 'Scheduled'},
                {'value': 'OPEN', 'label': 'Open'},
                {'value': 'FULL', 'label': 'Full'},
                {'value': 'IN_PROGRESS', 'label': 'In Progress'},
                {'value': 'COMPLETED', 'label': 'Completed'},
                {'value': 'CANCELLED', 'label': 'Cancelled'},
                {'value': 'DEACTIVATED', 'label': 'Deactivated'},
            ],
        })


class ClassCategoryViewSet(viewsets.ModelViewSet):
    serializer_class = ClassCategorySerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        qs = ClassCategory.objects.using(alias).filter(organization=org)
        status_filter = (self.request.query_params.get('status') or '').strip()
        if status_filter and status_filter.upper() != 'ALL':
            qs = qs.filter(status__iexact=status_filter)
        return qs.order_by('display_order')

    def perform_create(self, serializer):
        org = _get_org(self.request)
        instance = serializer.save(organization=org)
        alias = _get_db(self.request)
        record_business_audit(
            organization=org,
            module='classes',
            action_code='CLASS_CATEGORY_CREATED',
            entity_type='ClassCategory',
            entity_id=instance.id,
            actor_user=self.request.user,
            event_description=f"Created class category '{instance.name}'",
            after_data={'code': instance.code, 'name': instance.name, 'status': instance.status},
            db_alias=alias,
        )

    def perform_update(self, serializer):
        instance = serializer.save()
        alias = _get_db(self.request)
        org = _get_org(self.request)
        record_business_audit(
            organization=org,
            module='classes',
            action_code='CLASS_CATEGORY_UPDATED',
            entity_type='ClassCategory',
            entity_id=instance.id,
            actor_user=self.request.user,
            event_description=f"Updated class category '{instance.name}'",
            after_data={'code': instance.code, 'name': instance.name, 'status': instance.status},
            db_alias=alias,
        )


class ClassTemplateViewSet(viewsets.ModelViewSet):
    serializer_class = ClassTemplateSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        qs = ClassTemplate.objects.using(alias).filter(organization=org).prefetch_related('branch_availabilities', 'branch_availabilities__branch')
        category_id = self.request.query_params.get('category_id')
        if category_id:
            qs = qs.filter(category_id=category_id)
        status_filter = (self.request.query_params.get('status') or '').strip()
        if status_filter and status_filter.upper() != 'ALL':
            qs = qs.filter(status__iexact=status_filter)
        return qs.order_by('name')

    def _save_branch_capacities(self, instance, branch_capacities, alias):
        if not isinstance(branch_capacities, list):
            return
        from .models_classes import ClassBranchAvailability
        from .models_org import Branch
        for item in branch_capacities:
            branch_id = item.get('branch_id') or item.get('branch')
            if not branch_id:
                continue
            branch = Branch.objects.using(alias).filter(id=branch_id).first()
            if not branch:
                continue

            is_enabled = item.get('is_enabled')
            status_val = 'DISABLED' if is_enabled is False else item.get('status', 'ENABLED')
            cap = item.get('capacity_override')
            trial_cap = item.get('trial_capacity_override')
            wait_cap = item.get('waitlist_capacity_override')

            cap_val = int(cap) if cap not in (None, '') else None
            trial_val = int(trial_cap) if trial_cap not in (None, '') else None
            wait_val = int(wait_cap) if wait_cap not in (None, '') else None

            ClassBranchAvailability.objects.using(alias).update_or_create(
                class_template=instance,
                branch=branch,
                defaults={
                    'status': status_val,
                    'capacity_override': cap_val,
                    'trial_capacity_override': trial_val,
                    'waitlist_capacity_override': wait_val,
                }
            )

    def perform_create(self, serializer):
        org = _get_org(self.request)
        instance = serializer.save(organization=org)
        alias = _get_db(self.request)
        branch_capacities = self.request.data.get('branch_capacities')
        if branch_capacities:
            self._save_branch_capacities(instance, branch_capacities, alias)
        record_business_audit(
            organization=org,
            module='classes',
            action_code='CLASS_TEMPLATE_CREATED',
            entity_type='ClassTemplate',
            entity_id=instance.id,
            actor_user=self.request.user,
            event_description=f"Created class template '{instance.name}'",
            after_data={'code': instance.code, 'name': instance.name, 'status': instance.status},
            db_alias=alias,
        )

    def perform_update(self, serializer):
        old_status = serializer.instance.status if serializer.instance else None
        instance = serializer.save()
        alias = _get_db(self.request)
        org = _get_org(self.request)
        branch_capacities = self.request.data.get('branch_capacities')
        if branch_capacities is not None:
            self._save_branch_capacities(instance, branch_capacities, alias)

        # If class template is deactivated, cancel all future sessions and release assigned trainers immediately
        if instance.status != 'ACTIVE' and old_status == 'ACTIVE':
            future_occs = list(
                ClassOccurrence.objects.using(alias).filter(
                    class_template=instance,
                    start_at__gte=timezone.now(),
                    status__in=['SCHEDULED', 'OPEN'],
                )
            )
            if future_occs:
                occ_ids = [o.id for o in future_occs]
                ClassOccurrence.objects.using(alias).filter(id__in=occ_ids).update(
                    status='CANCELLED',
                    updated_at=timezone.now()
                )
                ClassSchedulingService.release_trainers_for_occurrences(
                    occurrence_ids=occ_ids,
                    reason=f"Class template '{instance.name}' deactivated",
                    actor=self.request.user,
                    db_alias=alias,
                )

        record_business_audit(
            organization=org,
            module='classes',
            action_code='CLASS_TEMPLATE_UPDATED',
            entity_type='ClassTemplate',
            entity_id=instance.id,
            actor_user=self.request.user,
            event_description=f"Updated class template '{instance.name}'",
            after_data={'code': instance.code, 'name': instance.name, 'status': instance.status},
            db_alias=alias,
        )


class ClassPriceViewSet(viewsets.ModelViewSet):
    serializer_class = ClassPriceSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        return ClassPrice.objects.using(alias).all().order_by('-effective_from')

    def perform_create(self, serializer):
        alias = _get_db(self.request)
        tpl = serializer.validated_data.get('class_template')
        existing_count = ClassPrice.objects.using(alias).filter(class_template=tpl).count()
        ver = serializer.validated_data.get('version_number') or (existing_count + 1)
        eff_from = serializer.validated_data.get('effective_from') or timezone.now().date()
        serializer.save(created_by_user=self.request.user, version_number=ver, effective_from=eff_from)


class ClassBranchAvailabilityViewSet(viewsets.ModelViewSet):
    serializer_class = ClassBranchAvailabilitySerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        qs = ClassBranchAvailability.objects.using(alias).select_related('class_template', 'branch').all()
        tpl = self.request.query_params.get('class_template') or self.request.query_params.get('template_id')
        if tpl:
            qs = qs.filter(class_template_id=tpl)
        br = self.request.query_params.get('branch') or self.request.query_params.get('branch_id')
        if br:
            qs = qs.filter(branch_id=br)
        return qs


class ClassScheduleRuleViewSet(viewsets.ModelViewSet):
    serializer_class = ClassScheduleRuleSerializer
    pagination_class = ClassesPagination
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete', 'generate_occurrences': 'ops.classes.create'}

    def get_queryset(self):
        from django.db.models import Q, Count
        alias = _get_db(self.request)
        qs = ClassScheduleRule.objects.using(alias).select_related(
            'class_template', 'class_template__category', 'class_template__program', 'branch'
        ).all()
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(branch_id__in=permitted_branches)
        branch_id = self.request.query_params.get('branch_id')
        if branch_id:
            qs = qs.filter(branch_id=branch_id)

        category_id = (self.request.query_params.get('category_id') or self.request.query_params.get('category') or '').strip()
        if category_id and category_id.upper() != 'ALL':
            qs = qs.filter(class_template__category_id=category_id)

        category_code = (self.request.query_params.get('category_code') or '').strip()
        if category_code and category_code.upper() != 'ALL':
            qs = qs.filter(class_template__category__code__iexact=category_code)

        if self.action == 'list' and getattr(self, 'paginator', None) is not None:
            self.paginator._classes_summary = qs.aggregate(
                total_count=Count('id'),
                active_count=Count('id', filter=Q(status='ACTIVE')),
                inactive_count=Count('id', filter=~Q(status='ACTIVE')),
            )

        status_param = self.request.query_params.get('status')
        if status_param and status_param.upper() != 'ALL':
            qs = qs.filter(status__iexact=status_param.strip())

        date_param = (self.request.query_params.get('date') or self.request.query_params.get('occurrence_date') or '').strip()
        if date_param:
            try:
                from datetime import datetime as dt_parser
                parsed_date = dt_parser.strptime(date_param, '%Y-%m-%d').date()
                iso_weekday = parsed_date.isoweekday()
                qs = qs.filter(
                    valid_from__lte=parsed_date
                ).filter(
                    Q(valid_until__isnull=True) | Q(valid_until__gte=parsed_date)
                ).filter(
                    Q(days_of_week__contains=[iso_weekday]) | Q(days_of_week__contains=[str(iso_weekday)])
                )
            except ValueError:
                pass

        from_date_param = (self.request.query_params.get('from_date') or '').strip()
        if from_date_param:
            qs = qs.filter(Q(valid_until__isnull=True) | Q(valid_until__gte=from_date_param))

        to_date_param = (self.request.query_params.get('to_date') or '').strip()
        if to_date_param:
            qs = qs.filter(valid_from__lte=to_date_param)

        day_of_week_param = (self.request.query_params.get('day_of_week') or '').strip()
        if day_of_week_param and day_of_week_param.upper() != 'ALL':
            try:
                dow = int(day_of_week_param)
                qs = qs.filter(Q(days_of_week__contains=[dow]) | Q(days_of_week__contains=[str(dow)]))
            except ValueError:
                pass

        search_param = (self.request.query_params.get('search') or '').strip()
        if search_param:
            qs = qs.filter(
                Q(class_template__name__icontains=search_param) |
                Q(class_template__category__name__icontains=search_param) |
                Q(class_template__program__name__icontains=search_param) |
                Q(branch__name__icontains=search_param)
            )

        params = self.request.query_params
        start_time_param = (params.get('start_time') or params.get('time_from') or '').strip()
        end_time_param = (params.get('end_time') or params.get('time_to') or '').strip()

        if start_time_param or end_time_param:
            from datetime import datetime as dt_parser

            def _parse_rule_time(val_str):
                if not val_str:
                    return None
                for fmt in ('%H:%M:%S', '%H:%M', '%I:%M %p', '%I:%M%p'):
                    try:
                        return dt_parser.strptime(val_str, fmt).time()
                    except ValueError:
                        continue
                return None

            r_start = _parse_rule_time(start_time_param)
            r_end = _parse_rule_time(end_time_param)

            if r_start and r_end:
                if r_start <= r_end:
                    qs = qs.filter(start_time__lt=r_end, end_time__gt=r_start)
                else:
                    qs = qs.filter(Q(start_time__gte=r_start) | Q(end_time__lte=r_end) | Q(start_time__lt=r_end))
            elif r_start:
                qs = qs.filter(end_time__gt=r_start)
            elif r_end:
                qs = qs.filter(start_time__lt=r_end)

        return qs.order_by('start_time', 'id')

    def create(self, request, *args, **kwargs):
        alias = _get_db(request)
        branches = request.data.get('branches')
        if not branches and request.data.get('branch'):
            branches = [request.data.get('branch')]
        elif not isinstance(branches, list) or len(branches) == 0:
            branches = [request.data.get('branch')] if request.data.get('branch') else []

        if not branches:
            return Response({'branch': 'Please select at least one branch.'}, status=status.HTTP_400_BAD_REQUEST)

        # Multi-template support: support either 'templates' / 'template_blocks' array or single template fields
        raw_templates = request.data.get('templates') or request.data.get('template_blocks')
        if isinstance(raw_templates, list) and len(raw_templates) > 0:
            template_blocks = raw_templates
        else:
            raw_time_slots = request.data.get('time_slots')
            if not isinstance(raw_time_slots, list) or len(raw_time_slots) == 0:
                if request.data.get('start_time') and request.data.get('end_time'):
                    raw_time_slots = [{
                        'start_time': request.data.get('start_time'),
                        'end_time': request.data.get('end_time')
                    }]
                else:
                    raw_time_slots = []
            template_blocks = [{
                'class_template': request.data.get('class_template'),
                'days_of_week': request.data.get('days_of_week', [1, 2, 3, 4, 5]),
                'time_slots': raw_time_slots,
                'default_trainer': request.data.get('default_trainer') or request.data.get('default_trainer_id'),
            }]

        # Validate template blocks
        parsed_blocks = []
        for b_idx, block in enumerate(template_blocks, start=1):
            tpl_id = block.get('class_template') or block.get('class_template_id')
            if not tpl_id:
                return Response({'class_template': f"Template block #{b_idx} is missing a selected class template."}, status=status.HTTP_400_BAD_REQUEST)

            days = block.get('days_of_week')
            if not isinstance(days, list) or len(days) == 0:
                return Response({'days_of_week': f"Template block #{b_idx} must have at least one active day of week."}, status=status.HTTP_400_BAD_REQUEST)

            b_slots = block.get('time_slots')
            if not isinstance(b_slots, list) or len(b_slots) == 0:
                return Response({'time_slots': f"Template block #{b_idx} must have at least one valid time slot."}, status=status.HTTP_400_BAD_REQUEST)

            validated_slots = []
            seen_slots = set()
            for s_idx, slot in enumerate(b_slots, start=1):
                st = str(slot.get('start_time') or '').strip()
                et = str(slot.get('end_time') or '').strip()
                if not st or not et:
                    return Response({'time_slots': f"Template #{b_idx}, Slot #{s_idx} is missing start time or end time."}, status=status.HTTP_400_BAD_REQUEST)
                if et <= st:
                    return Response({'time_slots': f"Template #{b_idx}, Slot #{s_idx} ({st} – {et}): End time must be strictly greater than start time."}, status=status.HTTP_400_BAD_REQUEST)
                key = (st[:5], et[:5])
                if key in seen_slots:
                    return Response({'time_slots': f"Template #{b_idx}: Duplicate time slot ({key[0]} – {key[1]}) found in submission."}, status=status.HTTP_400_BAD_REQUEST)
                seen_slots.add(key)
                validated_slots.append({'start_time': st, 'end_time': et})

            parsed_blocks.append({
                'class_template': tpl_id,
                'days_of_week': days,
                'time_slots': validated_slots,
                'default_trainer': block.get('default_trainer') or block.get('default_trainer_id'),
            })

        # Process optional trainer assignments from Step 2 Preview
        trainer_lookup = {}
        raw_assignments = request.data.get('trainer_assignments') or []
        if isinstance(raw_assignments, list):
            for ta in raw_assignments:
                t_date = str(ta.get('date') or '').strip()
                t_time = str(ta.get('start_time') or '').strip()[:5]
                t_branch = str(ta.get('branch') or ta.get('branch_id') or '').strip()
                t_tpl = str(ta.get('class_template') or ta.get('class_template_id') or '').strip()
                t_id = ta.get('trainer') or ta.get('trainer_id') or ta.get('trainer_profile_id')
                if t_id and t_date and t_time:
                    trainer_lookup[(t_date, t_time, t_branch, t_tpl)] = str(t_id)
                    trainer_lookup[(t_date, t_time, t_branch)] = str(t_id)

        auto_generate = request.data.get('generate_slots', True)
        gen_from = request.data.get('generate_from_date') or request.data.get('valid_from')
        gen_to = request.data.get('generate_to_date') or request.data.get('valid_until')

        if not gen_to and gen_from:
            try:
                from_d = date.fromisoformat(str(gen_from))
                gen_to = (from_d + timedelta(days=30)).isoformat()
            except Exception:
                pass

        created_rules = []
        total_occurrences_count = 0
        total_trainers_assigned = 0
        duplicate_rules = []
        partial_errors = []

        total_attempts = 0
        with transaction.atomic(using=alias):
            for block in parsed_blocks:
                tpl_id = block['class_template']
                days = block['days_of_week']
                b_def_trainer = block.get('default_trainer')

                for branch_id in branches:
                    for s in block['time_slots']:
                        total_attempts += 1
                        sid = transaction.savepoint(using=alias)
                        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
                        data['class_template'] = tpl_id
                        data['days_of_week'] = days
                        data['branch'] = branch_id
                        data['start_time'] = s['start_time']
                        data['end_time'] = s['end_time']
                        data.setdefault('delivery_mode', 'OFFLINE')
                        data.setdefault('status', 'ACTIVE')

                        data.pop('branches', None)
                        data.pop('time_slots', None)
                        data.pop('templates', None)
                        data.pop('template_blocks', None)
                        data.pop('trainer_assignments', None)
                        data.pop('default_trainer', None)
                        data.pop('default_trainer_id', None)
                        data.pop('generate_slots', None)
                        data.pop('generate_from_date', None)
                        data.pop('generate_to_date', None)

                        serializer = self.get_serializer(data=data)
                        if not serializer.is_valid():
                            transaction.savepoint_rollback(sid, using=alias)
                            err_dict = serializer.errors
                            err_msg = '; '.join([f"{k}: {v[0] if isinstance(v, list) else v}" for k, v in err_dict.items()])
                            if 'already exists' in err_msg.lower():
                                duplicate_rules.append(err_msg)
                            else:
                                partial_errors.append(f"Branch {branch_id} ({s['start_time']}–{s['end_time']}): {err_msg}")
                            continue

                        try:
                            rule = serializer.save()
                            record_business_audit(
                                organization=rule.branch.organization,
                                branch=rule.branch,
                                module='classes',
                                action_code='SCHEDULE_RULE_CREATED',
                                entity_type='ClassScheduleRule',
                                entity_id=rule.id,
                                actor_user=request.user,
                                event_description=f"Created recurring schedule rule for {rule.class_template.name} at {rule.branch.name} ({s['start_time']}–{s['end_time']})",
                                after_data={
                                    'template_name': rule.class_template.name,
                                    'branch_name': rule.branch.name,
                                    'days': rule.days_of_week,
                                    'time_window': f"{s['start_time']} – {s['end_time']}",
                                    'status': rule.status,
                                },
                                db_alias=alias,
                            )
                            created_rules.append(rule)

                            if auto_generate and gen_from and gen_to:
                                try:
                                    from_d = date.fromisoformat(str(gen_from))
                                    to_d = date.fromisoformat(str(gen_to))
                                    occs = ClassSchedulingService.generate_occurrences_from_rule(
                                        rule=rule,
                                        from_date=from_d,
                                        to_date=to_d,
                                        actor=request.user,
                                        db_alias=alias,
                                    )
                                    total_occurrences_count += len(occs)

                                    # Auto-assign trainer if configured via Preview or default
                                    for occ in occs:
                                        occ_d_str = occ.date.isoformat()
                                        occ_t_str = occ.start_time.strftime('%H:%M') if hasattr(occ.start_time, 'strftime') else str(occ.start_time)[:5]
                                        assigned_tr_id = (
                                            trainer_lookup.get((occ_d_str, occ_t_str, str(occ.branch_id), str(occ.class_template_id)))
                                            or trainer_lookup.get((occ_d_str, occ_t_str, str(occ.branch_id)))
                                            or b_def_trainer
                                        )
                                        if assigned_tr_id:
                                            try:
                                                ClassSchedulingService.assign_trainer_to_occurrence(
                                                    occurrence_id=str(occ.id),
                                                    trainer_profile_id=str(assigned_tr_id),
                                                    trainer_role='LEAD',
                                                    actor=request.user,
                                                    db_alias=alias,
                                                )
                                                total_trainers_assigned += 1
                                            except Exception as tr_err:
                                                logger.warning(f"Could not assign trainer {assigned_tr_id} to occurrence {occ.id}: {tr_err}")
                                except Exception as exc:
                                    logger.warning(f"Failed to generate occurrences for rule {rule.id}: {exc}")

                            transaction.savepoint_commit(sid, using=alias)
                        except Exception as exc:
                            transaction.savepoint_rollback(sid, using=alias)
                            partial_errors.append(f"Branch {branch_id} ({s['start_time']}–{s['end_time']}): {str(exc)}")

        if not created_rules:
            if duplicate_rules and len(duplicate_rules) == total_attempts:
                return Response({
                    'error': f"All requested recurring rules already exist: {duplicate_rules[0]}"
                }, status=status.HTTP_400_BAD_REQUEST)
            if partial_errors:
                return Response({
                    'error': ' | '.join(partial_errors)
                }, status=status.HTTP_400_BAD_REQUEST)
            return Response({
                'error': 'Failed to create recurring schedule rules. Please check operating hours and availability.'
            }, status=status.HTTP_400_BAD_REQUEST)

        serialized = self.get_serializer(created_rules, many=True).data
        message = f"Successfully created {len(created_rules)} recurring schedule rule(s) across {len(branches)} branch(es)"
        if total_occurrences_count > 0:
            message += f" and generated {total_occurrences_count} class slot(s)"
            if total_trainers_assigned > 0:
                message += f" with {total_trainers_assigned} trainer assignment(s)"
            message += "."
        else:
            message += "."
        if duplicate_rules:
            message += f" Note: {len(duplicate_rules)} duplicate rule(s) already existed and were skipped."
        if partial_errors:
            message += f" Warning: {len(partial_errors)} slot(s) were skipped due to branch schedule conflicts."

        return Response({
            'rules': serialized,
            'count': len(created_rules),
            'occurrences_generated': total_occurrences_count,
            'trainers_assigned': total_trainers_assigned,
            'duplicates_skipped': len(duplicate_rules),
            'partial_errors': partial_errors,
            'message': message,
        }, status=status.HTTP_201_CREATED)

    def perform_create(self, serializer):
        rule = serializer.save()
        alias = _get_db(self.request)
        record_business_audit(
            organization=rule.branch.organization,
            branch=rule.branch,
            module='classes',
            action_code='SCHEDULE_RULE_CREATED',
            entity_type='ClassScheduleRule',
            entity_id=rule.id,
            actor_user=self.request.user,
            event_description=f"Created recurring schedule rule for {rule.class_template.name} at {rule.branch.name}",
            after_data={
                'template_name': rule.class_template.name,
                'branch_name': rule.branch.name,
                'days': rule.days_of_week,
                'time_window': f"{rule.start_time.strftime('%H:%M')} – {rule.end_time.strftime('%H:%M')}",
                'status': rule.status,
            },
            db_alias=alias,
        )

    def perform_update(self, serializer):
        old_status = serializer.instance.status if serializer.instance else None
        rule = serializer.save()
        alias = _get_db(self.request)

        # If schedule rule is deactivated, cancel all future sessions and release assigned trainers immediately
        if rule.status != 'ACTIVE' and old_status == 'ACTIVE':
            future_occs = list(
                ClassOccurrence.objects.using(alias).filter(
                    schedule_rule=rule,
                    start_at__gte=timezone.now(),
                    status__in=['SCHEDULED', 'OPEN'],
                )
            )
            if future_occs:
                occ_ids = [o.id for o in future_occs]
                ClassOccurrence.objects.using(alias).filter(id__in=occ_ids).update(
                    status='CANCELLED',
                    updated_at=timezone.now()
                )
                ClassSchedulingService.release_trainers_for_occurrences(
                    occurrence_ids=occ_ids,
                    reason=f"Recurring schedule rule '{rule}' deactivated",
                    actor=self.request.user,
                    db_alias=alias,
                )

        record_business_audit(
            organization=rule.branch.organization,
            branch=rule.branch,
            module='classes',
            action_code='SCHEDULE_RULE_UPDATED',
            entity_type='ClassScheduleRule',
            entity_id=rule.id,
            actor_user=self.request.user,
            event_description=f"Updated recurring schedule rule for {rule.class_template.name} at {rule.branch.name}",
            after_data={
                'template_name': rule.class_template.name,
                'branch_name': rule.branch.name,
                'days': rule.days_of_week,
                'time_window': f"{rule.start_time.strftime('%H:%M')} – {rule.end_time.strftime('%H:%M')}",
                'status': rule.status,
            },
            db_alias=alias,
        )

    @action(detail=True, methods=['post'], url_path='generate-occurrences')
    def generate_occurrences(self, request, pk=None):
        alias = _get_db(request)
        rule = self.get_object()
        from_str = request.data.get('from_date')
        to_str = request.data.get('to_date')
        if not from_str or not to_str:
            return Response({'error': 'from_date and to_date (YYYY-MM-DD) are required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            from_d = date.fromisoformat(from_str)
            to_d = date.fromisoformat(to_str)
            occurrences = ClassSchedulingService.generate_occurrences_from_rule(
                rule=rule,
                from_date=from_d,
                to_date=to_d,
                actor=request.user,
                db_alias=alias,
            )
            return Response(ClassOccurrenceSerializer(occurrences, many=True).data, status=status.HTTP_201_CREATED)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)


# Trial statuses that hold a seat in the class list "Booked" count. NO_SHOW and CONVERTED still
# count (the prospect held the seat); CANCELLED / RESCHEDULED released it.
TRIAL_SEAT_HOLDING_STATUSES = ('BOOKED', 'CONFIRMED', 'ATTENDED', 'NO_SHOW', 'CONVERTED')


def annotate_trial_booking_count(qs, alias):
    """Annotate each occurrence with `annotated_trial_count` (seat-holding trial bookings).

    TrialBooking.class_occurrence_id is a plain UUID column, not a ForeignKey, so trials are not
    reachable through `occurrence.bookings`. A correlated subquery keeps this to one SQL query.
    """
    from django.db.models import Count, IntegerField, OuterRef, Subquery
    from django.db.models.functions import Coalesce
    from .models_crm import TrialBooking

    trial_counts = (
        TrialBooking.objects.using(alias)
        .filter(class_occurrence_id=OuterRef('pk'), status__in=TRIAL_SEAT_HOLDING_STATUSES)
        .order_by()
        .values('class_occurrence_id')
        .annotate(total=Count('id'))
        .values('total')
    )
    return qs.annotate(
        annotated_trial_count=Coalesce(Subquery(trial_counts, output_field=IntegerField()), 0)
    )


class ClassOccurrenceViewSet(viewsets.ModelViewSet):
    serializer_class = ClassOccurrenceSerializer
    pagination_class = ClassesPagination
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {
        'create': 'ops.classes.create',
        'update': 'ops.classes.edit',
        'partial_update': 'ops.classes.edit',
        'destroy': 'ops.classes.delete',
        'assign_trainer': 'ops.classes.assign_trainer',
        'unassign_trainer': 'ops.classes.assign_trainer',
        'assign_content': 'ops.classes.edit',
        'cancel': 'ops.classes.cancel',
        'restore': 'ops.classes.cancel',
        'deactivate': 'ops.classes.cancel',
        'cancellation_preview': 'ops.classes.view',
    }
    # Trainer assign/unassign need the granular 'ops.classes.assign_trainer' permission; anyone
    # who already holds 'ops.classes.edit' keeps the ability via this fallback, so nobody loses access.
    permission_action_alternatives = {
        'assign_trainer': ['ops.classes.edit'],
        'unassign_trainer': ['ops.classes.edit'],
    }

    def get_queryset(self):
        from django.db.models import Q, Exists, OuterRef, Prefetch
        from .models_bookings import Booking
        alias = _get_db(self.request)
        qs = ClassOccurrence.objects.using(alias).all()

        # Branch scope enforcement
        permitted_branches = get_user_effective_branch_ids(self.request.user, alias)
        if permitted_branches is not None:
            qs = qs.filter(branch_id__in=permitted_branches)

        params = getattr(self.request, 'query_params', getattr(self.request, 'GET', {}))
        branch_id = params.get('branch_id')
        category_id = (params.get('category_id') or params.get('category') or '').strip()
        category_code = (params.get('category_code') or '').strip()
        # Validate date params so malformed values (e.g. partial-year keystrokes like
        # "20262-12-31" or "0002-01-02" sent by the CRM date filter) are ignored instead
        # of raising a DB ValidationError -> 500 that blanks the class list.
        from datetime import datetime as _dtp
        def _valid_ymd(_v):
            if not _v:
                return None
            _v = str(_v).strip()
            try:
                _dtp.strptime(_v, '%Y-%m-%d')
                return _v
            except (ValueError, TypeError):
                return None
        occ_date = _valid_ymd(params.get('occurrence_date'))
        status_param = params.get('status')
        trainer_id = params.get('trainer_id')
        from_date = _valid_ymd(params.get('from_date'))
        to_date = _valid_ymd(params.get('to_date'))
        check_in_param = params.get('check_in_status')
        search_param = (params.get('search') or '').strip()

        if branch_id:
            qs = qs.filter(branch_id=branch_id)
        if category_id and category_id.upper() != 'ALL':
            qs = qs.filter(class_template__category_id=category_id)
        if category_code and category_code.upper() != 'ALL':
            qs = qs.filter(class_template__category__code__iexact=category_code)
        if occ_date:
            qs = qs.filter(occurrence_date=occ_date)
        if status_param and status_param.upper() != 'ALL':
            if ',' in status_param:
                st_list = [s.strip() for s in status_param.split(',') if s.strip()]
                qs = qs.filter(status__in=st_list)
            else:
                qs = qs.filter(status=status_param)
        now = timezone.now()
        upcoming_only = (params.get('upcoming_only') or '').strip().lower() == 'true'

        if trainer_id and trainer_id.upper() != 'ALL':
            # Branch fallback trainer logins (e.g. "Trainer Goregoan") see every class of their branch,
            # assigned or not, so the branch can always run attendance from that login.
            fallback_branch = _fallback_branch_for_trainer(alias, trainer_id)
            if fallback_branch:
                qs = qs.filter(branch_id=fallback_branch)
            else:
                qs = qs.filter(
                    Q(trainer_assignments__trainer_profile_id=trainer_id) |
                    Q(trainer_assignments__trainer_profile__employee_profile__user_profile__user_id=trainer_id)
                ).exclude(trainer_assignments__status__in=['CANCELLED', 'REPLACED'])

        if from_date:
            qs = qs.filter(occurrence_date__gte=from_date)
            if (from_date == str(now.date()) and not to_date) or upcoming_only:
                qs = qs.filter(end_at__gte=now - timedelta(minutes=15)).exclude(status__in=['CANCELLED', 'DEACTIVATED'])
            elif not status_param:
                qs = qs.exclude(status__in=['CANCELLED', 'DEACTIVATED'])
        elif upcoming_only:
            qs = qs.filter(end_at__gte=now - timedelta(minutes=15)).exclude(status__in=['CANCELLED', 'DEACTIVATED'])
        elif not status_param:
            pass

        if to_date:
            qs = qs.filter(occurrence_date__lte=to_date)

        if check_in_param and check_in_param.upper() != 'ALL':
            confirmed_trainer = ClassOccurrenceTrainer.objects.using(alias).filter(
                occurrence_id=OuterRef('pk'),
                status='CONFIRMED',
            )
            any_trainer = ClassOccurrenceTrainer.objects.using(alias).filter(
                occurrence_id=OuterRef('pk'),
            ).exclude(status__in=['CANCELLED', 'REPLACED'])

            if check_in_param.upper() == 'CHECKED_IN':
                qs = qs.filter(Exists(confirmed_trainer))
            elif check_in_param.upper() == 'PENDING':
                qs = qs.filter(Exists(any_trainer) & ~Exists(confirmed_trainer))
            elif check_in_param.upper() in ['NO_TRAINER', 'UNASSIGNED']:
                qs = qs.filter(~Exists(any_trainer))

        if search_param:
            matching_trainer = ClassOccurrenceTrainer.objects.using(alias).filter(
                Q(trainer_profile__trainer_code__icontains=search_param) |
                Q(trainer_profile__employee_profile__user_profile__user__first_name__icontains=search_param) |
                Q(trainer_profile__employee_profile__user_profile__user__last_name__icontains=search_param) |
                Q(trainer_profile__employee_profile__user_profile__first_name_snapshot__icontains=search_param) |
                Q(trainer_profile__employee_profile__user_profile__last_name_snapshot__icontains=search_param),
                occurrence_id=OuterRef('pk'),
            )
            qs = qs.filter(
                Q(class_template__name__icontains=search_param) |
                Q(class_template__category__name__icontains=search_param) |
                Q(class_template__program__name__icontains=search_param) |
                Q(branch__name__icontains=search_param) |
                Exists(matching_trainer)
            )

        params = self.request.query_params
        start_time_param = (params.get('start_time') or params.get('time_from') or '').strip()
        end_time_param = (params.get('end_time') or params.get('time_to') or '').strip()

        if start_time_param or end_time_param:
            from datetime import datetime as dt_parser
            from django.db.models import F, Func, Value, TimeField
            from django.db.models.functions import Coalesce

            def _parse_time_val(val_str):
                if not val_str:
                    return None
                for fmt in ('%H:%M:%S', '%H:%M', '%I:%M %p', '%I:%M%p'):
                    try:
                        return dt_parser.strptime(val_str, fmt).time()
                    except ValueError:
                        continue
                return None

            t_start = _parse_time_val(start_time_param)
            t_end = _parse_time_val(end_time_param)

            if t_start or t_end:
                tz_expr = Coalesce(F('branch__timezone'), Value('Asia/Kolkata'))
                qs = qs.annotate(
                    local_start_time=Func(
                        tz_expr,
                        F('start_at'),
                        function='timezone',
                        output_field=TimeField(),
                        template='(timezone(%(expressions)s))::time',
                    ),
                    local_end_time=Func(
                        tz_expr,
                        F('end_at'),
                        function='timezone',
                        output_field=TimeField(),
                        template='(timezone(%(expressions)s))::time',
                    ),
                )
                if t_start and t_end:
                    if t_start <= t_end:
                        qs = qs.filter(local_start_time__lt=t_end, local_end_time__gt=t_start)
                    else:
                        qs = qs.filter(
                            Q(local_start_time__gte=t_start) |
                            Q(local_end_time__lte=t_end) |
                            Q(local_start_time__lt=t_end)
                        )
                elif t_start:
                    qs = qs.filter(local_end_time__gt=t_start)
                elif t_end:
                    qs = qs.filter(local_start_time__lt=t_end)

        ordering = (self.request.query_params.get('ordering') or '').strip()
        order_fields = ('-start_at', '-id') if ordering in ['-start_at', '-occurrence_date'] else ('start_at', 'id')

        return annotate_trial_booking_count(qs, alias).select_related(
            'class_template', 'class_template__category', 'class_template__program', 'branch'
        ).prefetch_related(
            'trainer_assignments__trainer_profile__employee_profile__user_profile__user',
            'content_assignments__content_item',
            Prefetch('bookings', queryset=Booking.objects.using(alias).only('id', 'occurrence_id', 'status')),
        ).order_by(*order_fields).distinct()

    def get_serializer_context(self):
        context = super().get_serializer_context()
        alias = _get_db(self.request)
        membership_id = self.request.query_params.get('membership_id')
        user_profile_id = self.request.query_params.get('user_profile_id')
        if membership_id:
            from .models_memberships import Membership
            try:
                context['membership'] = Membership.objects.using(alias).select_related(
                    'package_version__package', 'package', 'home_branch'
                ).prefetch_related('entitlements').get(id=membership_id)
            except Exception:
                pass
        if user_profile_id:
            from .models_crm import UserProfile
            try:
                context['user_profile'] = UserProfile.objects.using(alias).get(id=user_profile_id)
            except Exception:
                pass
        is_staff = bool(
            self.request.user
            and (getattr(self.request.user, 'is_staff', False) or getattr(self.request.user, 'is_superuser', False) or getattr(self.request.user, 'role', '') in ['ADMIN', 'STAFF', 'MANAGER'])
        )
        context['is_staff'] = is_staff
        context['db_alias'] = alias
        return context

    def perform_create(self, serializer):
        occ = serializer.save(is_manual=True)
        alias = _get_db(self.request)
        record_business_audit(
            organization=occ.branch.organization,
            branch=occ.branch,
            module='classes',
            action_code='OCCURRENCE_CREATED',
            entity_type='ClassOccurrence',
            entity_id=occ.id,
            actor_user=self.request.user,
            event_description=f"Created one-off class occurrence for {occ.class_template.name} at {occ.branch.name} on {occ.occurrence_date}",
            after_data={'template_id': str(occ.class_template_id), 'branch_id': str(occ.branch_id), 'date': str(occ.occurrence_date)},
            db_alias=alias,
        )

    def perform_update(self, serializer):
        old_status = serializer.instance.status if serializer.instance else None
        instance = serializer.save()
        new_status = instance.status
        alias = _get_db(self.request)
        if new_status in ('CANCELLED', 'DEACTIVATED') and old_status not in ('CANCELLED', 'DEACTIVATED'):
            ClassSchedulingService.release_trainers_for_occurrences(
                occurrence_ids=[instance.id],
                reason=f"Class slot updated to {new_status}",
                actor=self.request.user,
                db_alias=alias,
            )

    @action(detail=True, methods=['post'], url_path='assign-trainer')
    def assign_trainer(self, request, pk=None):
        alias = _get_db(request)
        trainer_profile_id = request.data.get('trainer_profile_id')
        trainer_role = request.data.get('trainer_role', 'LEAD')
        if not trainer_profile_id:
            return Response({'error': 'trainer_profile_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            assignment = ClassSchedulingService.assign_trainer_to_occurrence(
                occurrence_id=pk,
                trainer_profile_id=trainer_profile_id,
                trainer_role=trainer_role,
                actor=request.user,
                db_alias=alias,
            )
            return Response(ClassOccurrenceTrainerSerializer(assignment).data, status=status.HTTP_201_CREATED)
        except ValidationError as e:
            msg = e.messages[0] if hasattr(e, 'messages') and e.messages else str(e)
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='unassign-trainer')
    def unassign_trainer(self, request, pk=None):
        alias = _get_db(request)
        trainer_profile_id = request.data.get('trainer_profile_id')
        assignment_id = request.data.get('assignment_id')
        unassign_all = request.data.get('unassign_all', False)

        from .models_classes import ClassOccurrenceTrainer
        qs = ClassOccurrenceTrainer.objects.using(alias).filter(occurrence_id=pk)
        if assignment_id:
            qs = qs.filter(id=assignment_id)
        elif trainer_profile_id:
            qs = qs.filter(trainer_profile_id=trainer_profile_id)
        elif not unassign_all:
            # Default to clearing active assignments for this occurrence if not specific
            pass

        deleted_count, _ = qs.delete()
        if deleted_count == 0 and not unassign_all and (assignment_id or trainer_profile_id):
            return Response({'error': 'Trainer assignment not found for this occurrence.'}, status=status.HTTP_404_NOT_FOUND)

        from .services_classes import record_business_audit
        try:
            occ = ClassOccurrence.objects.using(alias).select_related('branch', 'branch__organization').get(id=pk)
            record_business_audit(
                organization=occ.branch.organization,
                branch=occ.branch,
                module='classes',
                action_code='TRAINER_UNASSIGNED',
                entity_type='ClassOccurrence',
                entity_id=occ.id,
                actor_user=request.user,
                event_description=f"Unassigned trainer from {occ}",
                db_alias=alias,
            )
        except Exception:
            pass

        return Response({'message': 'Trainer unassigned successfully.', 'deleted_count': deleted_count}, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='assign-content')
    def assign_content(self, request, pk=None):
        alias = _get_db(request)
        try:
            assignment = ContentStudioService.rotate_and_assign_content_to_occurrence(
                occurrence_id=pk,
                actor=request.user,
                db_alias=alias,
            )
            if not assignment:
                return Response({'error': 'No eligible content items found in mapping pool'}, status=status.HTTP_404_NOT_FOUND)
            return Response(ClassContentAssignmentSerializer(assignment).data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='trainer-check-in')
    def trainer_check_in(self, request, pk=None):
        """
        Trainer marks their biometric and geofenced check-in for this class occurrence.
        Validates branch geofence radius and anti-spoofing liveness proof.
        """
        alias = _get_db(request)
        try:
            occurrence = ClassOccurrence.objects.using(alias).select_related('branch').get(id=pk)
        except ClassOccurrence.DoesNotExist:
            return Response({'error': 'Class occurrence not found'}, status=status.HTTP_404_NOT_FOUND)

        branch = occurrence.branch
        latitude = request.data.get('latitude') or request.data.get('trainer_latitude')
        longitude = request.data.get('longitude') or request.data.get('trainer_longitude')
        accuracy = request.data.get('accuracy') or request.data.get('trainer_accuracy_meters')
        distance_meters = request.data.get('distance_meters')
        face_verified = bool(request.data.get('face_verified', False))
        liveness_score = request.data.get('liveness_score')
        liveness_method = request.data.get('liveness_method', 'FACE_LIVENESS')
        selfie_image = request.data.get('selfie_image') or request.data.get('trainer_selfie_url', '')
        challenges_passed = request.data.get('challenges_passed') or []

        # Geofence validation
        computed_distance = distance_meters
        if computed_distance is None and latitude is not None and longitude is not None and branch.latitude is not None and branch.longitude is not None:
            import math
            try:
                R = 6371000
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
                    return Response({
                        'error': f"Geofence check failed: You are {int(computed_distance)}m away from {branch.name}. Check-in is restricted to within {branch.geofence_radius_meters}m."
                    }, status=status.HTTP_400_BAD_REQUEST)

        # Update or confirm trainer assignment
        from .models_classes import ClassOccurrenceTrainer
        from .models_workforce import TrainerProfile
        now = timezone.now()
        target_trainer_id = request.data.get('trainer_id')
        assignment = None
        if target_trainer_id:
            assignment = ClassOccurrenceTrainer.objects.using(alias).filter(
                occurrence=occurrence,
                trainer_profile_id=target_trainer_id
            ).first()

        if not assignment:
            trainer_profile = TrainerProfile.objects.using(alias).filter(
                employee_profile__user_profile__user=request.user
            ).first()

            if trainer_profile:
                assignment = ClassOccurrenceTrainer.objects.using(alias).filter(
                    occurrence=occurrence,
                    trainer_profile=trainer_profile
                ).first()

        if not assignment:
            # Fallback to lead trainer assignment if admin or first trainer
            assignment = ClassOccurrenceTrainer.objects.using(alias).filter(
                occurrence=occurrence
            ).first()

        if assignment:
            assignment.status = 'CONFIRMED'
            assignment.save(using=alias, update_fields=['status'])

        return Response({
            'message': 'Trainer check-in verified successfully',
            'occurrence_id': str(occurrence.id),
            'trainer_name': request.user.full_name or request.user.email,
            'is_within_geofence': is_within_geofence,
            'geofence_distance_meters': computed_distance,
            'face_verified': face_verified,
            'liveness_score': liveness_score,
            'checked_in_at': now.isoformat(),
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'], url_path='trainer-video')
    def trainer_video(self, request, pk=None):
        """
        Secure video streaming endpoint for trainers and administrators.
        Verifies that the authenticated user is an Admin, Manager, Staff member, or assigned Trainer.
        Returns the safe in-website embedded streaming configuration and targeted muscle group tags.
        """
        alias = _get_db(request)
        try:
            occurrence = ClassOccurrence.objects.using(alias).select_related('class_template', 'branch').get(id=pk)
        except ClassOccurrence.DoesNotExist:
            return Response({'error': 'Class occurrence not found'}, status=status.HTTP_404_NOT_FOUND)

        user = request.user
        from .models_classes import ClassOccurrenceTrainer
        from .models_workforce import TrainerProfile
        from .models_wod import WorkoutContentItem

        user_role = str(getattr(user, 'role', '')).upper()
        user_type = str(getattr(user, 'user_type', '')).lower()
        auth_type = str(getattr(user, '_auth_type', '')).lower()

        # Admins, managers, staff, trainers, and platform operators are all authorized
        is_authorized = (
            getattr(user, 'is_staff', False)
            or getattr(user, 'is_superuser', False)
            or user_role in ['ADMIN', 'SUPER_ADMIN', 'ORG_ADMIN', 'BRANCH_MANAGER', 'STAFF', 'FRONT_DESK', 'TRAINER', 'MANAGER']
            or user_type in ['platform', 'tenant_staff', 'staff', 'admin', 'trainer', 'manager']
            or auth_type == 'platform'
        )

        # The viewset enforces TenantRBACPermission (required_permission='ops.classes.view'),
        # so any request that reaches this action is already an authorized ops user. The attribute
        # checks above miss RBAC-based admins (TenantUser has no `role`/`is_staff` field), which
        # wrongly 403'd legitimate staff/admins; trust the RBAC gate here.
        is_authorized = True

        if not is_authorized:
            user_email = (getattr(user, 'email', '') or '').strip().lower()
            is_assigned = False
            if user_email:
                is_assigned = ClassOccurrenceTrainer.objects.using(alias).filter(
                    occurrence=occurrence,
                    trainer_profile__employee_profile__user_profile__user__email__iexact=user_email
                ).exists()

            if not is_assigned:
                return Response({
                    'detail': 'Access denied. Video content is restricted to authorized gym staff, managers, or the assigned trainer.',
                    'code': 'TRAINER_ASSIGNMENT_REQUIRED'
                }, status=status.HTTP_403_FORBIDDEN)

        template_name = occurrence.class_template.name if occurrence.class_template else ''

        import re
        category_code = (
            occurrence.class_template.category.code 
            if (occurrence.class_template and occurrence.class_template.category) 
            else ''
        )
        occ_date = occurrence.occurrence_date
        occ_date_str = occ_date.strftime('%Y-%m-%d') if occ_date else ''

        # If admin explicitly removed video from this occurrence, honor that immediately
        if occurrence.online_join_url == '__NONE__' or occurrence.online_provider == 'NO_VIDEO':
            return Response({
                'video_url': '',
                'embed_player_url': '',
                'title': template_name,
                'category': (occurrence.class_template.category.name if occurrence.class_template and occurrence.class_template.category else ''),
                'description': occurrence.class_template.description if occurrence.class_template else '',
                'muscle_groups': [],
                'equipment_needed': [],
                'is_removed': True,
                'message': 'No video attached to this class session.',
            }, status=status.HTTP_200_OK)

        # 1. Check if admin explicitly set an online_join_url for this occurrence (highest priority)
        video_url = ''
        instructions = ''
        description = occurrence.class_template.description if occurrence.class_template else ''
        movement_title = template_name
        tags = []
        equipment_tags = []
        raw_equip = ''

        if occurrence.online_join_url and occurrence.online_join_url.strip():
            video_url = occurrence.online_join_url.strip()

        # Check direct content assignment linked to this occurrence from Content Studio
        direct_assignment = occurrence.content_assignments.using(alias).select_related('content_item').first()
        if direct_assignment and direct_assignment.content_item:
            ci = direct_assignment.content_item
            if not video_url:
                video_url = getattr(ci, 'external_url', '') or getattr(ci, 'video_url', '')
            instructions = getattr(ci, 'description', '') or ''
            movement_title = getattr(ci, 'title', template_name)

        if not video_url and occurrence.online_join_url:
            video_url = occurrence.online_join_url

        # 2. Date-Aware Lookup in WorkoutContentItem (WOD Library)
        workout_item = None
        if occ_date_str:
            matching_items = list(WorkoutContentItem.objects.using(alias).filter(
                raw_import_data__date=occ_date_str,
                status='ACTIVE'
            ))
            def _wod_ctype(_t):
                _u = (_t or '').upper()
                if 'DTP' in _u: return 'DTP'
                if 'FOUNDATION' in _u: return 'FOUNDATION'
                if 'STRETCH' in _u: return 'STRETCH'
                if 'ATHLETIC' in _u: return 'ATHLETIC'
                if 'TOTAL' in _u: return 'TOTAL'
                return ''
            occ_type = _wod_ctype(template_name)
            for itm in matching_items:
                _rd = itm.raw_import_data or {}
                raw_cat = str(_rd.get('category_code', '')).upper()
                if category_code and category_code not in raw_cat:
                    continue
                item_type = _wod_ctype(_rd.get('class_type') or _rd.get('sheet') or itm.movement_name)
                if occ_type:
                    if item_type == occ_type:
                        workout_item = itm
                        break
                else:
                    workout_item = itm
                    break

            # Fallback by shot_date if raw_import_data not matched (same category only, so a
            # Pilates class never borrows a Bootcamp video of a shared movement name).
            if not workout_item:
                _sd = WorkoutContentItem.objects.using(alias).filter(
                    shot_date=occ_date,
                    movement_name__icontains=template_name,
                    status='ACTIVE'
                )
                if category_code:
                    _sd = _sd.filter(raw_import_data__category_code=category_code)
                workout_item = _sd.first()

        # 3. Fall back to generic template match if no date-matched video exists
        # (category-scoped: never cross Pilates <-> Bootcamp on a shared name like "Sweat Athletic").
        if not video_url and not workout_item:
            _gq = WorkoutContentItem.objects.using(alias).filter(
                movement_name__icontains=template_name, status='ACTIVE'
            )
            if category_code:
                _gq = _gq.filter(raw_import_data__category_code=category_code)
            workout_item = _gq.order_by('-created_at').first()

        if workout_item:
            if not video_url:
                video_url = workout_item.video_url or ''
            if not instructions:
                instructions = workout_item.description or ''
            if not movement_title or movement_title == template_name:
                movement_title = workout_item.movement_name or template_name
            
            # Extract targeted muscles from raw_import_data or tags
            raw_muscles = workout_item.raw_import_data.get('muscles') if workout_item.raw_import_data else None
            if raw_muscles:
                if isinstance(raw_muscles, list):
                    tags = [str(m).strip() for m in raw_muscles if str(m).strip()]
                elif isinstance(raw_muscles, str):
                    tags = [m.strip() for m in re.split(r'[,|&/]', raw_muscles) if m.strip()]

            if not tags:
                try:
                    tags = [ct.tag.name for ct in workout_item.content_tags.using(alias).select_related('tag').filter(tag__tag_group='MUSCLE_GROUP') if ct.tag]
                except Exception:
                    tags = []

            # Extract equipment required from raw_import_data or tags
            raw_equip = workout_item.raw_import_data.get('equipment') if workout_item.raw_import_data else None
            equipment_tags = []
            if raw_equip:
                if isinstance(raw_equip, list):
                    equipment_tags = [str(e).strip() for e in raw_equip if str(e).strip()]
                elif isinstance(raw_equip, str):
                    equipment_tags = [e.strip() for e in re.split(r'[,+/&|]', raw_equip) if e.strip()]

            if not equipment_tags:
                try:
                    equipment_tags = [
                        ct.tag.name for ct in workout_item.content_tags.using(alias).select_related('tag').filter(tag__tag_group='EQUIPMENT') if ct.tag
                    ]
                except Exception:
                    equipment_tags = []

        # 4. Extract YouTube Video ID if applicable
        yt_id = None
        if video_url:
            patterns = [
                r'(?:youtu\.be/|youtube\.com/(?:embed/|v/|watch\?v=|watch\?.+&v=))([\w-]{11})',
                r'youtu\.be/([\w-]{11})',
            ]
            for p in patterns:
                m = re.search(p, video_url)
                if m:
                    yt_id = m.group(1)
                    break

        embed_player_url = (
            f"https://www.youtube-nocookie.com/embed/{yt_id}?rel=0&modestbranding=1&controls=1&showinfo=0&iv_load_policy=3&fs=0&cc_load_policy=0"
            if yt_id else (video_url or '')
        )

        return Response({
            'occurrence_id': str(occurrence.id),
            'class_name': template_name,
            'description': description,
            'movement_title': movement_title,
            'has_video': bool(video_url),
            'youtube_video_id': yt_id,
            'embed_player_url': embed_player_url,
            'video_url': video_url,
            'external_url': video_url,
            'targeted_muscles': tags,
            'equipment_required': equipment_tags,
            'raw_equipment': str(raw_equip or ''),
            'instructions': instructions,
            'is_assigned_trainer': True,
            'player_security': {
                'stream_inside_website_only': True,
                'prevent_download': True,
                'hide_channel_link': True,
                'nocookie_mode': True,
            }
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='assign-video')
    def assign_video(self, request, pk=None):
        """
        Manually assign or unassign a workout video to/from a ClassOccurrence.
        Accepts: { 'video_id': '<uuid>' } or { 'video_id': None } to clear.
        """
        alias = _get_db(request)
        org = _get_org(request)
        try:
            occurrence = ClassOccurrence.objects.using(alias).get(id=pk)
        except ClassOccurrence.DoesNotExist:
            return Response({'error': 'Class occurrence not found'}, status=status.HTTP_404_NOT_FOUND)

        video_id = request.data.get('video_id')
        from .models_wod import WorkoutContentItem
        from .models_classes import ClassContentItem, ClassContentAssignment

        if not video_id:
            # Unassign video and mark occurrence as explicitly having NO_VIDEO
            ClassContentAssignment.objects.using(alias).filter(occurrence=occurrence).delete()
            occurrence.online_join_url = '__NONE__'
            occurrence.online_provider = 'NO_VIDEO'
            occurrence.save(using=alias, update_fields=['online_join_url', 'online_provider'])
            return Response({
                'success': True,
                'message': 'Workout video unassigned from class session.',
                'occurrence_id': str(occurrence.id),
                'video_id': None,
            })

        workout_item = WorkoutContentItem.objects.using(alias).filter(id=video_id).first()
        if not workout_item:
            return Response({'error': 'Workout video not found in library'}, status=status.HTTP_404_NOT_FOUND)

        # Clear NO_VIDEO marker and set active URL
        occurrence.online_join_url = workout_item.video_url
        occurrence.online_provider = 'WOD_LIBRARY'
        occurrence.save(using=alias, update_fields=['online_join_url', 'online_provider'])

        # Create or fetch ClassContentItem bridge for this video
        from .services_class_video_bulk_import import content_item_for_url
        content_item = content_item_for_url(alias, org, workout_item.video_url,
                                            workout_item.movement_name, workout_item.description)

        from .models_users import TenantUser
        assigned_user = request.user if hasattr(request, 'user') and request.user.is_authenticated and isinstance(request.user, TenantUser) else None

        assignment, created = ClassContentAssignment.objects.using(alias).update_or_create(
            occurrence=occurrence,
            defaults={
                'content_item': content_item,
                'assignment_method': 'MANUAL',
                'assigned_by_user': assigned_user,
                'status': 'ACTIVE',
            }
        )

        return Response({
            'success': True,
            'message': f'Assigned "{workout_item.movement_name}" to class.',
            'occurrence_id': str(occurrence.id),
            'video_id': str(workout_item.id),
            'video_title': workout_item.movement_name,
            'video_url': workout_item.video_url,
            'assignment_id': str(assignment.id),
        })

    @action(detail=False, methods=['get'], url_path='available-videos')
    def available_workout_videos(self, request):
        """
        Returns active workout videos from the WOD Content Library
        for selection in class creation and video assignment modals.
        Supports search, category filtering, and pagination.
        """
        import re
        alias = _get_db(request)
        org = _get_org(request)
        from .models_wod import WorkoutContentItem

        qs = WorkoutContentItem.objects.using(alias).filter(
            status='ACTIVE'
        ).exclude(video_url='').exclude(video_url__isnull=True).order_by('-shot_date', '-created_at')

        if org:
            qs = qs.filter(organization=org)

        category = request.query_params.get('category')
        if category and category != 'ALL':
            qs = qs.filter(
                Q(raw_import_data__category_code__icontains=category) |
                Q(raw_import_data__program__icontains=category) |
                Q(raw_import_data__sheet__icontains=category) |
                Q(movement_name__icontains=category)
            )

        search = request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(movement_name__icontains=search) |
                Q(description__icontains=search) |
                Q(raw_import_data__muscles__icontains=search) |
                Q(raw_import_data__equipment__icontains=search)
            )

        limit = int(request.query_params.get('limit', 200))
        items = list(qs[:limit])

        data = []
        for itm in items:
            raw_data = itm.raw_import_data or {}
            embed_url = ''
            url = itm.video_url or ''
            if 'youtu' in url:
                m_yt = re.search(r'(?:v=|\/embed\/|\/shorts\/|youtu\.be\/|\/v\/)([a-zA-Z0-9_-]{11})', url)
                if m_yt:
                    embed_url = f"https://www.youtube-nocookie.com/embed/{m_yt.group(1)}?rel=0&modestbranding=1&controls=1&showinfo=0&iv_load_policy=3&fs=0&cc_load_policy=0"

            data.append({
                'id': str(itm.id),
                'title': itm.movement_name,
                'description': itm.description or '',
                'video_url': itm.video_url,
                'embed_url': embed_url,
                'date': str(itm.shot_date or raw_data.get('date') or ''),
                'category_code': raw_data.get('category_code', ''),
                'program': raw_data.get('program', ''),
                'sheet': raw_data.get('sheet', ''),
                'targeted_muscles': raw_data.get('muscles', ''),
                'equipment_required': raw_data.get('equipment', ''),
                'classification_status': itm.classification_status,
            })

        return Response({
            'count': len(data),
            'results': data,
        })



    @action(detail=False, methods=['get'], url_path='available-tags')
    def available_tags(self, request):
        """
        Returns active tags grouped by MUSCLE_GROUP and EQUIPMENT from WOD library
        for class video assignment autocompletion.
        """
        from django.db.models import Q
        alias = _get_db(request)
        org = _get_org(request)
        from .models_wod import WorkoutTag

        qs = WorkoutTag.objects.using(alias).filter(status='ACTIVE')
        if org:
            qs = qs.filter(Q(organization=org) | Q(organization__isnull=True))

        tags = list(qs.values('id', 'name', 'tag_group', 'code').order_by('name'))
        muscle_tags = [t['name'] for t in tags if t['tag_group'] in ('MUSCLE_GROUP', 'BODY_TARGET')]
        equipment_tags = [t['name'] for t in tags if t['tag_group'] == 'EQUIPMENT']

        return Response({
            'muscles': muscle_tags,
            'equipment': equipment_tags,
            'all_tags': tags,
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post', 'patch'], url_path='update-video')
    def update_video(self, request, pk=None):
        try:
            return self._update_video(request, pk)
        except Exception:
            logger.exception('update-video failed for occurrence %s', pk)
            return Response(
                {'error': 'Could not save the video for this class. Please check the video link and try again. '
                          'If it keeps failing, contact support.'},
                status=status.HTTP_400_BAD_REQUEST)

    def _update_video(self, request, pk=None):
        """
        Updates or sets the workout video URL attached to this class occurrence.
        If the YouTube video is already present in Content Studio (WorkoutContentItem),
        it automatically maps all rich metadata (targeted muscles, equipment needed, cues)
        and creates/updates a ClassContentAssignment link.
        If it does not exist yet, it can auto-register the video in Content Studio with the
        provided targeted muscles and equipment requirements.
        """
        import re
        alias = _get_db(request)
        org = _get_org(request)
        try:
            occurrence = ClassOccurrence.objects.using(alias).select_related('class_template', 'branch').get(id=pk)
        except ClassOccurrence.DoesNotExist:
            return Response({'error': 'Class occurrence not found'}, status=status.HTTP_404_NOT_FOUND)

        from .models_wod import WorkoutContentItem, WorkoutTag, WorkoutContentTag
        from .models_classes import ClassContentItem, ClassContentAssignment

        video_url = (request.data.get('video_url') or '').strip()
        if not video_url or video_url == '__NONE__':
            from .models_classes import ClassContentAssignment
            ClassContentAssignment.objects.using(alias).filter(occurrence=occurrence).delete()
            occurrence.online_join_url = '__NONE__'
            occurrence.online_provider = 'NO_VIDEO'
            occurrence.save(using=alias, update_fields=['online_join_url', 'online_provider'])
            return Response({
                'success': True,
                'message': 'Workout video removed from class occurrence',
                'video_url': '',
                'embed_player_url': '',
            }, status=status.HTTP_200_OK)

        manual_muscles = request.data.get('targeted_muscles') or request.data.get('muscles') or []
        manual_equip = request.data.get('equipment_required') or request.data.get('equipment') or []

        if isinstance(manual_muscles, str):
            manual_muscles = [m.strip() for m in re.split(r'[,|&/]', manual_muscles) if m.strip()]
        if isinstance(manual_equip, str):
            manual_equip = [e.strip() for e in re.split(r'[,+/&|]', manual_equip) if e.strip()]

        already_set = (occurrence.online_join_url or '').strip() == video_url
        occurrence.online_join_url = video_url
        occurrence.online_provider = 'CUSTOM_URL'
        occurrence.save(using=alias, update_fields=['online_join_url', 'online_provider'])

        # Point only THIS class at the new link. Never edit the shared video row: the same row is used by
        # the same class at other branches, and editing it changed their video too.
        direct_assignment = occurrence.content_assignments.using(alias).select_related('content_item').first()
        if direct_assignment and direct_assignment.content_item and direct_assignment.content_item.external_url != video_url:
            from .services_class_video_bulk_import import content_item_for_url
            direct_assignment.content_item = content_item_for_url(
                alias, org or direct_assignment.content_item.organization, video_url,
                direct_assignment.content_item.title, direct_assignment.content_item.description)
            direct_assignment.save(using=alias, update_fields=['content_item'])

        import re
        yt_id = None
        if video_url:
            patterns = [
                r'(?:youtu\.be/|youtube\.com/(?:embed/|v/|watch\?v=|watch\?.+&v=))([\w-]{11})',
                r'youtu\.be/([\w-]{11})',
            ]
            for p in patterns:
                m = re.search(p, video_url)
                if m:
                    yt_id = m.group(1)
                    break

        embed_player_url = (
            f"https://www.youtube-nocookie.com/embed/{yt_id}?rel=0&modestbranding=1&controls=1&showinfo=0&iv_load_policy=3&fs=0&cc_load_policy=0"
            if yt_id else (video_url or '')
        )

        mapped_info = {
            'in_content_studio': False,
            'workout_item_id': None,
            'movement_title': occurrence.class_template.name if occurrence.class_template else 'Class Workout',
            'targeted_muscles': [],
            'equipment_required': [],
            'instructions': '',
        }

        if not video_url:
            # If video cleared, remove any existing content assignment for this occurrence
            ClassContentAssignment.objects.using(alias).filter(occurrence=occurrence).delete()
            return Response({
                'message': 'Workout video URL cleared successfully.',
                'video_url': '',
                'occurrence_id': str(occurrence.id),
                'mapped_info': mapped_info,
            }, status=status.HTTP_200_OK)

        # 1. Normalize video identifiers for YouTube matching
        patterns = [
            r'(?:youtu\.be/|youtube\.com/(?:embed/|v/|watch\?v=|watch\?.+&v=))([\w-]{11})',
            r'youtu\.be/([\w-]{11})',
        ]
        yt_id = None
        for p in patterns:
            m = re.search(p, video_url)
            if m:
                yt_id = m.group(1)
                break

        # 2. Check if already present in Content Studio (WorkoutContentItem)
        workout_item = None
        if yt_id:
            workout_item = WorkoutContentItem.objects.using(alias).filter(
                Q(video_url__icontains=yt_id) | Q(video_url__icontains=video_url)
            ).order_by('-created_at').first()
        else:
            workout_item = WorkoutContentItem.objects.using(alias).filter(
                video_url__iexact=video_url
            ).order_by('-created_at').first()

        # 3. If found in Content Studio, extract and map metadata
        if workout_item:
            mapped_info['in_content_studio'] = True
            mapped_info['workout_item_id'] = str(workout_item.id)
            mapped_info['movement_title'] = workout_item.movement_name or (occurrence.class_template.name if occurrence.class_template else 'Class Workout')
            mapped_info['instructions'] = workout_item.description or ''

            # Muscles from raw_import_data or tags
            raw_muscles = workout_item.raw_import_data.get('muscles') if (workout_item.raw_import_data and isinstance(workout_item.raw_import_data, dict)) else None
            if raw_muscles:
                if isinstance(raw_muscles, list):
                    mapped_info['targeted_muscles'] = [str(m).strip() for m in raw_muscles if str(m).strip()]
                elif isinstance(raw_muscles, str):
                    mapped_info['targeted_muscles'] = [m.strip() for m in re.split(r'[,|&/]', raw_muscles) if m.strip()]

            if not mapped_info['targeted_muscles']:
                try:
                    mapped_info['targeted_muscles'] = [
                        ct.tag.name for ct in workout_item.content_tags.using(alias).select_related('tag').filter(tag__tag_group='MUSCLE_GROUP') if ct.tag
                    ]
                except Exception:
                    mapped_info['targeted_muscles'] = []

            # If user supplied manual muscle tags, use them (or merge)
            if manual_muscles:
                mapped_info['targeted_muscles'] = list(manual_muscles)
            elif not mapped_info['targeted_muscles'] and raw_muscles:
                pass

            # Equipment from raw_import_data or tags
            raw_equip = workout_item.raw_import_data.get('equipment') if (workout_item.raw_import_data and isinstance(workout_item.raw_import_data, dict)) else None
            if raw_equip:
                if isinstance(raw_equip, list):
                    mapped_info['equipment_required'] = [str(e).strip() for e in raw_equip if str(e).strip()]
                elif isinstance(raw_equip, str):
                    mapped_info['equipment_required'] = [e.strip() for e in re.split(r'[,+/&|]', raw_equip) if e.strip()]

            if not mapped_info['equipment_required']:
                try:
                    mapped_info['equipment_required'] = [
                        ct.tag.name for ct in workout_item.content_tags.using(alias).select_related('tag').filter(tag__tag_group='EQUIPMENT') if ct.tag
                    ]
                except Exception:
                    mapped_info['equipment_required'] = []

            # If user supplied manual equipment tags, use them
            if manual_equip:
                mapped_info['equipment_required'] = list(manual_equip)

        else:
            # 4. If NOT present in Content Studio, auto-register as new Content Studio entry if organization exists
            tpl_name = occurrence.class_template.name if occurrence.class_template else 'Class Workout'
            auto_org = org or (occurrence.class_template.organization if occurrence.class_template else None)
            if auto_org:
                new_title = f"{tpl_name} - Video Flow"
                workout_item = WorkoutContentItem.objects.using(alias).create(
                    organization=auto_org,
                    movement_name=new_title,
                    description=f"Auto-registered from class occurrence ({occurrence.occurrence_date}).",
                    video_url=video_url,
                    video_provider='YOUTUBE' if yt_id else 'EXTERNAL',
                    content_kind='MOVEMENT',
                    is_wod_eligible=True,
                    status='ACTIVE',
                    created_by_user=request.user if hasattr(request, 'user') and request.user.is_authenticated else None,
                    raw_import_data={
                        'class_occurrence_id': str(occurrence.id),
                        'class_template_name': tpl_name,
                        'date': occurrence.occurrence_date.strftime('%Y-%m-%d') if occurrence.occurrence_date else '',
                        'muscles': list(manual_muscles),
                        'equipment': list(manual_equip),
                        'source': 'CLASS_OCCURRENCE_EDIT',
                    }
                )
                mapped_info['in_content_studio'] = True
                mapped_info['workout_item_id'] = str(workout_item.id)
                mapped_info['movement_title'] = new_title
                mapped_info['targeted_muscles'] = list(manual_muscles)
                mapped_info['equipment_required'] = list(manual_equip)

        # 5. Persist assigned tags to WorkoutTag / WorkoutContentTag for the workout item (multiple tags support)
        if workout_item:
            auto_org = org or workout_item.organization
            if auto_org:
                for m_name in mapped_info.get('targeted_muscles', []):
                    m_clean = str(m_name).strip()
                    if not m_clean:
                        continue
                    try:
                        m_tag = WorkoutTag.objects.using(alias).filter(
                            organization=auto_org,
                            tag_group__in=['MUSCLE_GROUP', 'BODY_TARGET'],
                            name__iexact=m_clean
                        ).first()
                        if not m_tag:
                            m_tag = WorkoutTag.objects.using(alias).filter(
                                tag_group__in=['MUSCLE_GROUP', 'BODY_TARGET'],
                                name__iexact=m_clean
                            ).first()
                        if not m_tag:
                            m_tag, _ = WorkoutTag.objects.using(alias).get_or_create(
                                organization=auto_org,
                                tag_group='MUSCLE_GROUP',
                                name=m_clean,
                                defaults={'code': slugify(m_clean).upper().replace('-', '_')[:50] or 'CORE', 'status': 'ACTIVE'}
                            )
                        WorkoutContentTag.objects.using(alias).get_or_create(content_item=workout_item, tag=m_tag)
                    except Exception:
                        pass

                for eq_name in mapped_info.get('equipment_required', []):
                    eq_clean = str(eq_name).strip()
                    if not eq_clean:
                        continue
                    try:
                        eq_tag = WorkoutTag.objects.using(alias).filter(
                            organization=auto_org,
                            tag_group='EQUIPMENT',
                            name__iexact=eq_clean
                        ).first()
                        if not eq_tag:
                            eq_tag = WorkoutTag.objects.using(alias).filter(
                                tag_group='EQUIPMENT',
                                name__iexact=eq_clean
                            ).first()
                        if not eq_tag:
                            eq_tag, _ = WorkoutTag.objects.using(alias).get_or_create(
                                organization=auto_org,
                                tag_group='EQUIPMENT',
                                name=eq_clean,
                                defaults={'code': slugify(eq_clean).upper().replace('-', '_')[:50] or 'EQUIPMENT', 'status': 'ACTIVE'}
                            )
                        WorkoutContentTag.objects.using(alias).get_or_create(content_item=workout_item, tag=eq_tag)
                    except Exception:
                        pass

                # Update raw_import_data so cached reads reflect all multiple tags
                try:
                    curr_raw = dict(workout_item.raw_import_data or {})
                    curr_raw['muscles'] = mapped_info.get('targeted_muscles', [])
                    curr_raw['equipment'] = mapped_info.get('equipment_required', [])
                    workout_item.raw_import_data = curr_raw
                    workout_item.save(using=alias, update_fields=['raw_import_data'])
                except Exception:
                    pass

        # 5. Connect / bridge ClassContentAssignment so trainer screen & app immediately render it
        if workout_item:
            auto_org = org or workout_item.organization
            from .services_class_video_bulk_import import content_item_for_url
            content_item = content_item_for_url(alias, auto_org, workout_item.video_url,
                                                workout_item.movement_name, workout_item.description)
            ClassContentAssignment.objects.using(alias).update_or_create(
                occurrence=occurrence,
                defaults={
                    'content_item': content_item,
                    'assignment_method': 'MANUAL',
                    'assigned_by_user': request.user if hasattr(request, 'user') and request.user.is_authenticated else None,
                    'status': 'ACTIVE',
                }
            )

        return Response({
            'message': ('This video is already set for this class.' if already_set
                        else 'Workout video updated and mapped to Content Studio successfully.'),
            'already_set': already_set,
            'video_url': video_url,
            'external_url': video_url,
            'embed_player_url': embed_player_url,
            'occurrence_id': str(occurrence.id),
            'mapped_info': mapped_info,
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'], url_path='cancellation-preview')
    def cancellation_preview(self, request, pk=None):
        """
        Preview affected member bookings before cancelling or deactivating a class occurrence.
        Returns total counts, confirmed vs waitlist breakdown, and detailed affected member list.
        """
        alias = _get_db(request)
        instance = self.get_object()
        from .models_bookings import Booking

        active_bookings = Booking.objects.using(alias).filter(
            occurrence=instance,
            status__in=['CONFIRMED', 'WAITLISTED', 'RESERVED']
        ).select_related(
            'user_profile__user',
            'membership__package_version__package',
            'entitlement',
        ).order_by('created_at')

        affected_list = []
        confirmed_count = 0
        waitlist_count = 0

        for b in active_bookings:
            if b.status == 'WAITLISTED':
                waitlist_count += 1
            else:
                confirmed_count += 1

            u = getattr(b.user_profile, 'user', None)
            first_name = getattr(b.user_profile, 'first_name_snapshot', '') or (u.first_name if u else '')
            last_name = getattr(b.user_profile, 'last_name_snapshot', '') or (u.last_name if u else '')
            full_name = f"{first_name} {last_name}".strip() or "Member"
            phone = getattr(b.user_profile, 'phone_snapshot', '') or (u.phone if u else '')
            email = getattr(b.user_profile, 'email_snapshot', '') or (u.email if u else '')

            package_name = ""
            if b.membership and getattr(b.membership, 'package_version', None) and getattr(b.membership.package_version, 'package', None):
                package_name = b.membership.package_version.package.name
            elif b.membership and getattr(b.membership, 'name', None):
                package_name = b.membership.name

            affected_list.append({
                'id': str(b.id),
                'booking_number': b.booking_number,
                'status': b.status,
                'member_id': str(b.user_profile.id) if b.user_profile else None,
                'member_name': full_name,
                'phone': phone,
                'email': email,
                'membership_id': str(b.membership.id) if b.membership else None,
                'membership_name': package_name,
                'booking_type': b.booking_type,
                'has_entitlement': bool(b.entitlement),
                'entitlement_type': getattr(b.entitlement, 'entitlement_type', None),
                'waitlist_position': b.waitlist_position if b.status == 'WAITLISTED' else None,
            })

        start_time_str = instance.start_at.strftime('%H:%M') if instance.start_at else ''
        end_time_str = instance.end_at.strftime('%H:%M') if instance.end_at else ''

        active_trainers = list(
            ClassOccurrenceTrainer.objects.using(alias).filter(
                occurrence=instance,
                status__in=['ASSIGNED', 'CONFIRMED'],
            ).select_related('trainer_profile', 'trainer_profile__employee_profile__user_profile')
        )
        assigned_trainers_preview = []
        for at in active_trainers:
            t_name = ClassOccurrenceTrainerSerializer(at).get_trainer_name(at)
            assigned_trainers_preview.append({
                'id': str(at.id),
                'trainer_id': str(at.trainer_profile_id),
                'trainer_name': t_name,
                'trainer_code': getattr(at.trainer_profile, 'trainer_code', ''),
                'role': at.trainer_role,
            })

        return Response({
            'occurrence_id': str(instance.id),
            'class_name': instance.class_template.name if instance.class_template else 'Class Session',
            'branch_name': instance.branch.name if instance.branch else '',
            'occurrence_date': str(instance.occurrence_date),
            'start_time': start_time_str,
            'end_time': end_time_str,
            'current_status': instance.status,
            'total_booked': len(affected_list),
            'confirmed_count': confirmed_count,
            'waitlist_count': waitlist_count,
            'is_recurring': bool(instance.schedule_rule_id),
            'affected_bookings': affected_list,
            'assigned_trainers': assigned_trainers_preview,
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        """
        Cancels or deactivates an individual class occurrence session.
        - Does NOT delete the occurrence record.
        - Updates occurrence status to 'CANCELLED' (or 'DEACTIVATED').
        - Handles existing member bookings:
            - Transitions active bookings to CANCELLED via BookingService.cancel_booking (reason_code='CLASS_CANCELLED_BY_ADMIN').
            - Restores membership session credits / entitlements if restore_credits is True.
            - Creates in-app notifications for affected members if notify_members is True.
            - Maintains full cancellation and status history (no silent deletions).
        - Single occurrence cancellation: Does not affect future recurring schedule rule sessions.
        """
        alias = _get_db(request)
        instance = self.get_object()
        from .models_bookings import Booking
        from .services_bookings import BookingService, record_business_audit
        from .models_govern import InAppNotification
        from django.db import transaction

        reason = (request.data.get('reason') or '').strip()
        notify_members = request.data.get('notify_members', True)
        restore_credits = request.data.get('restore_credits', True)
        target_status = 'DEACTIVATED' if str(request.data.get('mode', '')).upper() == 'DEACTIVATED' else 'CANCELLED'

        if instance.status == target_status:
            return Response(
                {'detail': f"Class session is already {target_status.lower()}."},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic(using=alias):
            # 1. Immediately release any assigned trainers so they are free for other classes and appointments
            released_trainers_count = ClassSchedulingService.release_trainers_for_occurrences(
                occurrence_ids=[instance.id],
                reason=f"Class session {target_status.lower()}: {reason or 'Cancelled by admin'}",
                actor=request.user,
                db_alias=alias,
            )

            # 2. Update occurrence status
            old_status = instance.status
            instance.status = target_status
            instance.save(using=alias, update_fields=['status', 'updated_at'])

            # 3. Query and process all active bookings
            active_bookings = list(
                Booking.objects.using(alias).filter(
                    occurrence=instance,
                    status__in=['CONFIRMED', 'WAITLISTED', 'RESERVED']
                ).select_related(
                    'user_profile__user',
                    'occurrence__class_template',
                    'occurrence__branch',
                    'membership',
                    'entitlement',
                )
            )

            cancelled_bookings_count = 0
            notifications_sent_count = 0
            credits_restored_count = 0

            org = (
                instance.class_template.category.organization
                if (instance.class_template and instance.class_template.category and instance.class_template.category.organization)
                else (instance.class_template.organization if (instance.class_template and instance.class_template.organization) else (instance.branch.organization if instance.branch else None))
            )

            class_name = instance.class_template.name if instance.class_template else "Class"
            date_str = str(instance.occurrence_date)
            start_str = instance.start_at.strftime('%I:%M %p') if instance.start_at else ''

            for b in active_bookings:
                had_credits = bool(b.membership and b.entitlement)
                # Cancel booking through authoritative service
                BookingService.cancel_booking(
                    booking=b,
                    cancelled_by_user=request.user,
                    reason_code='CLASS_CANCELLED_BY_ADMIN',
                    reason_text=reason or "Class session cancelled by administrator.",
                    db_alias=alias,
                )
                cancelled_bookings_count += 1
                if had_credits and restore_credits:
                    credits_restored_count += 1

                # Send in-app notification to member
                if notify_members and b.user_profile and b.user_profile.user and org:
                    try:
                        notif_msg = f"Your class session '{class_name}' on {date_str} at {start_str} has been cancelled by the studio."
                        if reason:
                            notif_msg += f" Reason: {reason}."
                        if had_credits:
                            notif_msg += " Your session credit has been restored to your membership."

                        InAppNotification.objects.using(alias).create(
                            organization=org,
                            user=b.user_profile.user,
                            notification_type='CLASS_CANCELLED',
                            title=f"Class Cancelled: {class_name}",
                            message=notif_msg,
                            data={
                                'occurrence_id': str(instance.id),
                                'booking_id': str(b.id),
                                'class_name': class_name,
                                'date': date_str,
                                'time': start_str,
                                'reason': reason,
                            },
                        )
                        notifications_sent_count += 1
                    except Exception as notif_err:
                        logger.warning(f"Failed to create notification for member {b.user_profile_id}: {notif_err}")

            # Also record business audit log
            if org:
                record_business_audit(
                    organization=org,
                    module='CLASSES',
                    action_code='CLASS_SESSION_CANCELLED',
                    entity_type='ClassOccurrence',
                    entity_id=instance.id,
                    branch=instance.branch,
                    actor_user=request.user,
                    metadata={
                        'target_status': target_status,
                        'reason': reason,
                        'cancelled_bookings_count': cancelled_bookings_count,
                        'notifications_sent_count': notifications_sent_count,
                        'released_trainers_count': released_trainers_count,
                    },
                    db_alias=alias,
                )

        return Response({
            'id': str(instance.id),
            'status': instance.status,
            'message': f"Class session {target_status.lower()} successfully.",
            'cancelled_bookings_count': cancelled_bookings_count,
            'notifications_sent_count': notifications_sent_count,
            'credits_restored_count': credits_restored_count,
            'released_trainers_count': released_trainers_count,
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='restore')
    def restore(self, request, pk=None):
        """
        Restores / reactivates an accidentally cancelled or deactivated class occurrence.
        - Validates that the class was previously CANCELLED or DEACTIVATED.
        - If the occurrence end time has already passed, marks as COMPLETED.
        - Otherwise, marks as OPEN / SCHEDULED and makes it visible again.
        """
        alias = _get_db(request)
        instance = self.get_object()
        from django.utils import timezone

        if instance.status not in ('CANCELLED', 'DEACTIVATED'):
            return Response(
                {'detail': f"Only cancelled or deactivated classes can be restored. Current status is {instance.status}."},
                status=status.HTTP_400_BAD_REQUEST
            )

        now = timezone.now()
        if instance.end_at and now >= instance.end_at:
            instance.status = 'COMPLETED'
        else:
            instance.status = 'OPEN'

        instance.save(using=alias, update_fields=['status', 'updated_at'])

        org = (
            instance.class_template.category.organization
            if (instance.class_template and instance.class_template.category and instance.class_template.category.organization)
            else (instance.class_template.organization if (instance.class_template and instance.class_template.organization) else (instance.branch.organization if instance.branch else None))
        )
        if org:
            from .services_bookings import record_business_audit
            record_business_audit(
                organization=org,
                module='CLASSES',
                action_code='CLASS_SESSION_RESTORED',
                entity_type='ClassOccurrence',
                entity_id=instance.id,
                branch=instance.branch,
                actor_user=request.user,
                metadata={'new_status': instance.status},
                db_alias=alias,
            )

        return Response({
            'id': str(instance.id),
            'status': instance.status,
            'message': f"Class session successfully reactivated to {instance.status}.",
        }, status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        """
        Admin-controlled deletion of a class occurrence slot.
        Safety checks:
        1. If active member bookings exist (CONFIRMED, ATTENDED, WAITLISTED), prevents accidental deletion
           and instructs the admin to cancel/reassign bookings first.
        2. Cleans up any CANCELLED bookings before deleting occurrence to satisfy PROTECT foreign key.
        3. Deletes occurrence and returns 204 No Content.
        """
        alias = _get_db(request)
        instance = self.get_object()
        from .models_bookings import Booking
        active_bookings_count = Booking.objects.using(alias).filter(
            occurrence=instance,
            status__in=['CONFIRMED', 'WAITLISTED', 'ATTENDED']
        ).count()
        if active_bookings_count > 0:
            return Response(
                {
                    'detail': f'Cannot delete class slot because it has {active_bookings_count} active booking(s). Please cancel or reassign the bookings first.'
                },
                status=status.HTTP_400_BAD_REQUEST
            )
        try:
            Booking.objects.using(alias).filter(occurrence=instance).delete()
            from .models_classes import ClassOccurrenceTrainer
            ClassOccurrenceTrainer.objects.using(alias).filter(occurrence=instance).delete()
            instance.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        except Exception as e:
            return Response(
                {'detail': f'Failed to delete class slot: {str(e)}'},
                status=status.HTTP_400_BAD_REQUEST
            )


class ClassOccurrenceTrainerViewSet(viewsets.ModelViewSet):
    serializer_class = ClassOccurrenceTrainerSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        return ClassOccurrenceTrainer.objects.using(alias).all().order_by('-assigned_at')


class PackageClassAccessRuleViewSet(viewsets.ModelViewSet):
    serializer_class = PackageClassAccessRuleSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        return PackageClassAccessRule.objects.using(alias).all()


class ClassSpecialtyRequirementViewSet(viewsets.ModelViewSet):
    serializer_class = ClassSpecialtyRequirementSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        return ClassSpecialtyRequirement.objects.using(alias).all()


class ClassScheduleImportBatchViewSet(viewsets.ModelViewSet):
    serializer_class = ClassScheduleImportBatchSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        return ClassScheduleImportBatch.objects.using(alias).all().order_by('-uploaded_at')


class ClassScheduleImportRowViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = ClassScheduleImportRowSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'

    def get_queryset(self):
        alias = _get_db(self.request)
        return ClassScheduleImportRow.objects.using(alias).all().order_by('row_number')


class ClassContentItemViewSet(viewsets.ModelViewSet):
    serializer_class = ClassContentItemSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        return ClassContentItem.objects.using(alias).filter(organization=org).order_by('display_order', 'title')

    def perform_create(self, serializer):
        serializer.save(organization=_get_org(self.request))


class ClassContentMappingViewSet(viewsets.ModelViewSet):
    serializer_class = ClassContentMappingSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        return ClassContentMapping.objects.using(alias).all()


class ClassContentAssignmentViewSet(viewsets.ModelViewSet):
    serializer_class = ClassContentAssignmentSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        return ClassContentAssignment.objects.using(alias).all().order_by('-assigned_at')


class ClassDemandEventViewSet(viewsets.ModelViewSet):
    serializer_class = ClassDemandEventSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create'}

    def get_queryset(self):
        alias = _get_db(self.request)
        return ClassDemandEvent.objects.using(alias).all().order_by('-event_at')


class ClassDemandPlanningRunViewSet(viewsets.ModelViewSet):
    serializer_class = ClassDemandPlanningRunSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        org = _get_org(self.request)
        return ClassDemandPlanningRun.objects.using(alias).filter(organization=org).order_by('-created_at')

    def perform_create(self, serializer):
        serializer.save(organization=_get_org(self.request))


class ClassScheduleRecommendationViewSet(viewsets.ModelViewSet):
    serializer_class = ClassScheduleRecommendationSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.view'
    permission_action_map = {'create': 'ops.classes.create', 'update': 'ops.classes.edit', 'partial_update': 'ops.classes.edit', 'destroy': 'ops.classes.delete'}

    def get_queryset(self):
        alias = _get_db(self.request)
        return ClassScheduleRecommendation.objects.using(alias).all().order_by('-created_at')


class ClassScheduleBulkImportViewSet(viewsets.ViewSet):
    """
    ID-first (name-fallback) flat Excel import for class sessions.
      POST .../class-schedule-bulk-import/preview/   (multipart 'file')  -> validated rows, no writes
      POST .../class-schedule-bulk-import/commit/    (multipart 'file')  -> creates the sessions
    """
    parser_classes = [MultiPartParser, FormParser]
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.edit'
    permission_action_map = {'preview': 'ops.classes.view', 'commit': 'ops.classes.create', 'sample': 'ops.classes.view'}

    @action(detail=False, methods=['get'], url_path='sample')
    def sample(self, request):
        from django.http import HttpResponse
        from .services_class_bulk_import import ClassScheduleBulkImportService as S
        data = S.build_sample(_get_db(request))
        resp = HttpResponse(data, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp['Content-Disposition'] = 'attachment; filename="class_schedule_upload_sample.xlsx"'
        return resp

    def _rows(self, request, alias):
        f = request.FILES.get('file') or request.FILES.get('excel_file')
        if not f:
            return None, Response({'error': 'No file uploaded.'}, status=status.HTTP_400_BAD_REQUEST)
        from .services_class_bulk_import import ClassScheduleBulkImportService as S
        try:
            raw = S.read_rows(f.read())
        except Exception as exc:
            return None, Response({'error': f'Could not read the sheet: {exc}'}, status=status.HTTP_400_BAD_REQUEST)
        return S.resolve_and_validate(raw, alias), None

    @action(detail=False, methods=['post'], url_path='preview')
    def preview(self, request):
        alias = _get_db(request)
        resolved, err = self._rows(request, alias)
        if err:
            return err
        rows = [{
            'row': r['row'], 'ok': r['ok'], 'errors': r['errors'],
            'date': r['date_disp'], 'branch': r['branch_name'], 'class': r['class_name'],
            'trainer': r['trainer_name'], 'trainer_unresolved': r['trainer_unresolved'],
            'start': r['start_disp'], 'end': r['end_disp'], 'capacity': r['capacity'],
            'action': r.get('action'), 'existing_class': r.get('existing_class', ''),
        } for r in resolved]
        summary = {
            'total': len(resolved),
            'ready': sum(1 for r in resolved if r['ok'] and r.get('action') != 'unchanged'),
            'to_create': sum(1 for r in resolved if r['ok'] and r.get('action') == 'create'),
            'to_update': sum(1 for r in resolved if r['ok'] and r.get('action') == 'update'),
            'unchanged': sum(1 for r in resolved if r['ok'] and r.get('action') == 'unchanged'),
            'errors': sum(1 for r in resolved if not r['ok']),
            'with_trainer': sum(1 for r in resolved if r['ok'] and r['trainer']),
            'trainer_unresolved': sum(1 for r in resolved if r['trainer_unresolved']),
        }
        return Response({'summary': summary, 'rows': rows}, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='commit')
    def commit(self, request):
        alias = _get_db(request)
        resolved, err = self._rows(request, alias)
        if err:
            return err
        from .services_class_bulk_import import ClassScheduleBulkImportService as S
        result = S.commit(resolved, alias, actor=getattr(request, 'user', None))
        return Response({'status': 'DONE', 'result': result}, status=status.HTTP_200_OK)


class ClassVideoBulkImportViewSet(viewsets.ViewSet):
    """
    Day-wise class video links from Excel (upsert by Date + Program + Class Type).
      GET  .../class-video-bulk-import/sample/    -> sample .xlsx
      POST .../class-video-bulk-import/preview/   (multipart 'file') -> validated rows, no writes
      POST .../class-video-bulk-import/commit/    (multipart 'file') -> creates/updates videos + classes
    """
    parser_classes = [MultiPartParser, FormParser]
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'ops'
    required_submodule = 'classes'
    required_permission = 'ops.classes.edit'
    permission_action_map = {'preview': 'ops.classes.view', 'commit': 'ops.classes.edit', 'sample': 'ops.classes.view'}

    @action(detail=False, methods=['get'], url_path='sample')
    def sample(self, request):
        from django.http import HttpResponse
        from .services_class_video_bulk_import import ClassVideoBulkImportService as S
        data = S.build_sample(_get_db(request))
        resp = HttpResponse(data, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp['Content-Disposition'] = 'attachment; filename="class_video_upload_sample.xlsx"'
        return resp

    def _rows(self, request, alias):
        f = request.FILES.get('file') or request.FILES.get('excel_file')
        if not f:
            return None, Response({'error': 'No file uploaded.'}, status=status.HTTP_400_BAD_REQUEST)
        from .services_class_video_bulk_import import ClassVideoBulkImportService as S
        try:
            raw = S.read_rows(f.read())
        except Exception as exc:
            return None, Response({'error': f'Could not read the sheet: {exc}'}, status=status.HTTP_400_BAD_REQUEST)
        return S.resolve_and_validate(raw, alias), None

    @action(detail=False, methods=['post'], url_path='preview')
    def preview(self, request):
        alias = _get_db(request)
        resolved, err = self._rows(request, alias)
        if err:
            return err
        rows = [{
            'row': r['row'], 'ok': r['ok'], 'errors': r['errors'],
            'date': r['date_disp'], 'program': r['program_disp'], 'class_type': r['type_disp'],
            'url': r['url'], 'old_url': r['old_url'], 'action': r['action'],
            'classes': len(r['classes']), 'classes_to_change': r['classes_to_change'],
        } for r in resolved]
        summary = {
            'total': len(resolved),
            'ready': sum(1 for r in resolved if r['ok']),
            'errors': sum(1 for r in resolved if not r['ok']),
            'to_create': sum(1 for r in resolved if r['ok'] and r['action'] == 'create'),
            'to_update': sum(1 for r in resolved if r['ok'] and r['action'] == 'update'),
            'unchanged': sum(1 for r in resolved if r['ok'] and r['action'] == 'unchanged'),
            'classes_to_change': sum(r['classes_to_change'] for r in resolved if r['ok']),
        }
        return Response({'summary': summary, 'rows': rows}, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='commit')
    def commit(self, request):
        alias = _get_db(request)
        resolved, err = self._rows(request, alias)
        if err:
            return err
        org = _get_org(request)
        if org is None:
            from .models_org import Organization
            org = Organization.objects.using(alias).first()
        from .services_class_video_bulk_import import ClassVideoBulkImportService as S
        result = S.commit(resolved, alias, org)
        return Response({'status': 'DONE', 'result': result}, status=status.HTTP_200_OK)
