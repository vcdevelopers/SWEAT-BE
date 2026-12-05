"""
backend/apps/tenant_core/services_lead_assignment.py — Canonical Lead Assignment Engine

Authoritative, backend-driven lead assignment services supporting:
1. Dynamic Eligible Representative Determination (Workforce & Leave Integrated)
2. Manual Assignment Validation
3. Auto Assignment with Configurable Strategies:
   - ROUND_ROBIN (concurrency-safe with row-locking)
   - LEAST_OPEN_LEADS (active/open non-terminal leads count)
   - Fallback to UNASSIGNED without dropping leads
4. Complete Assignment History tracking with source, strategy, branch, and previous assignment
5. Notification & Outbox Dispatch
"""

import logging
from typing import List, Dict, Any, Optional, Tuple
from datetime import date, datetime
from django.db import models, transaction
from django.db.models import Q, Count
from django.utils import timezone
from django.core.exceptions import ValidationError

from .context import get_tenant_db_alias
from .models_org import Organization, Branch
from .models_users import TenantUser
from .models_workforce import EmployeeScheduleException
from .models_rbac import RoleAssignment, RolePermissionSetItem, Permission, Role
from .models_crm import Lead, LeadAssignment, CRMAgentAssignmentConfig
from .services_reliability import enqueue_outbox_event, record_business_audit

logger = logging.getLogger(__name__)

TERMINAL_LEAD_STATUSES = ('CONVERTED', 'NOT_INTERESTED', 'LOST')


class LeadAssignmentEligibilityService:
    """
    Evaluates representative eligibility for lead handling based on:
    - Organization & User Active status
    - Active Employee Profile (where applicable)
    - Role Assignments & Lead Handling Permissions
    - Branch Scope Matching
    - Workforce Schedule Exceptions (Approved Leave / Time-off)
    """

    CANONICAL_LEAD_PERMISSION = 'crm.leads.edit'

    @classmethod
    def get_eligible_representatives(
        cls,
        organization: Organization,
        branch: Optional[Branch] = None,
        target_date: Optional[date] = None,
        db_alias: Optional[str] = None,
        include_unavailable: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Returns all eligible representative candidates for the given org/branch,
        annotating each with active vs available status and reasoning.
        Authorization is authoritatively governed by effective CRM permission ('crm.leads.edit'),
        valid branch/scope access, and workforce availability. Role codes/labels are returned
        strictly for display purposes.
        """
        alias = db_alias or get_tenant_db_alias() or 'default'
        eval_date = target_date or timezone.localdate()

        # 1. Tenant active check (master DB if resolvable)
        try:
            from apps.master.models import TenantDataSource
            ds = TenantDataSource.objects.using('default').filter(db_name=alias, status='ACTIVE').select_related('tenant').first()
            if ds and ds.tenant and ds.tenant.status != 'ACTIVE':
                return []
        except Exception:
            pass

        # 2. Organization active check
        if getattr(organization, 'status', 'ACTIVE') != 'ACTIVE':
            return []
        if branch and getattr(branch, 'status', 'ACTIVE') != 'ACTIVE':
            return []

        config = CRMAgentAssignmentConfig.objects.using(alias).filter(organization=organization).first()
        allowed_roles = set(config.allowed_role_codes) if config and config.allowed_role_codes else set()
        excluded_users = set(config.excluded_user_ids if config and config.excluded_user_ids else [])
        require_branch = config.require_branch_match if config is not None else True
        consider_leave = config.consider_leave_availability if config is not None else True
        allow_all_staff_fallback = config.allow_all_staff_fallback if config is not None else True

        # Base candidate query: active staff and users with active role assignments
        qs = TenantUser.objects.using(alias).filter(
            organization=organization,
            status='ACTIVE',
            is_login_allowed=True,
        ).exclude(
            user_type__in=['MEMBER', 'LEAD']
        ).distinct().prefetch_related(
            'role_assignments__role',
            'branch_assignments',
            'home_branch',
            'profile__employee_profile',
        ).select_related('home_branch')

        if excluded_users and not include_unavailable:
            qs = qs.exclude(id__in=list(excluded_users))

        # Pre-resolve all roles granting canonical lead management permission in a single fast query
        crm_lead_role_ids = set(
            RolePermissionSetItem.objects.using(alias).filter(
                permission_set__is_active=True,
                granted=True,
            ).filter(
                Q(permission__permission_code__iexact=cls.CANONICAL_LEAD_PERMISSION) |
                Q(permission__code__iexact=cls.CANONICAL_LEAD_PERMISSION)
            ).values_list('permission_set__role_id', flat=True)
        )

        # Pre-fetch active leave exceptions for this date in a single fast query
        active_exceptions_map = {}
        if consider_leave:
            exc_qs = EmployeeScheduleException.objects.using(alias).filter(
                exception_date=eval_date,
                status='ACTIVE',
                is_available=False,
            )
            if branch:
                exc_qs = exc_qs.filter(Q(branch__isnull=True) | Q(branch=branch))
            for exc in exc_qs:
                active_exceptions_map[exc.employee_profile_id] = exc

        results: List[Dict[str, Any]] = []

        for user in qs.order_by('first_name', 'last_name', 'email'):
            is_active_account = (
                user.status == 'ACTIVE' and
                user.is_login_allowed and
                getattr(user, 'is_active', True)
            )

            # Check employee profile if exists
            is_employee_active = True
            employee_inactivity_reason = None
            if hasattr(user, 'profile') and hasattr(user.profile, 'employee_profile'):
                emp_status = getattr(user.profile.employee_profile, 'employment_status', 'ACTIVE')
                if emp_status not in ('ACTIVE', 'NOTICE_PERIOD'):
                    is_employee_active = False
                    employee_inactivity_reason = f"Employment status is {emp_status}"

            # Check active role assignments
            active_ras = [
                ra for ra in user.role_assignments.all()
                if ra.is_active and str(ra.status or 'ACTIVE').upper() != 'INACTIVE' and ra.role and ra.role.is_active and str(ra.role.status or 'ACTIVE').upper() != 'INACTIVE'
            ]
            has_active_role = bool(active_ras) or getattr(user, 'is_superuser', False)

            # Check branch scope matching on role assignments & user branch assignments
            has_branch_match = True
            branch_matching_ras = list(active_ras)
            if branch and require_branch:
                branch_id = branch.id
                home_match = (user.home_branch_id == branch_id)
                branch_assign_match = any(
                    ba.status == 'ACTIVE' and ba.is_active and (ba.branch_id == branch_id or ba.scope_type == 'ALL')
                    for ba in user.branch_assignments.all()
                )

                # Filter role assignments valid for this branch
                scoped_ras = []
                for ra in active_ras:
                    is_org_scope = (
                        ra.scope_type in ('ORGANIZATION', 'ALL') or
                        getattr(ra.role, 'scope', '') == 'ORG'
                    )
                    is_branch_scope = (ra.branch_id == branch_id)
                    is_unscoped_branch_role = (ra.branch_id is None and (home_match or branch_assign_match))
                    if is_org_scope or is_branch_scope or is_unscoped_branch_role or getattr(user, 'is_superuser', False):
                        scoped_ras.append(ra)

                branch_matching_ras = scoped_ras
                org_wide_fallback = (
                    user.home_branch_id is None and
                    not any(ba.status == 'ACTIVE' and ba.is_active for ba in user.branch_assignments.all()) and
                    any(getattr(ra.role, 'scope', '') == 'ORG' or ra.scope_type in ('ORGANIZATION', 'ALL') for ra in active_ras)
                )
                has_branch_match = (
                    home_match or branch_assign_match or bool(scoped_ras) or
                    org_wide_fallback or getattr(user, 'is_superuser', False)
                )

            # Authoritative RBAC check: does user have effective permission 'crm.leads.edit'?
            has_lead_permission = False
            perm_granting_role = None

            if getattr(user, 'is_superuser', False):
                has_lead_permission = True
            else:
                candidate_roles = [ra.role for ra in branch_matching_ras]
                for r in candidate_roles:
                    is_explicitly_allowed_role = (
                        r.code in allowed_roles or
                        str(r.id) in allowed_roles or
                        r.name in allowed_roles or
                        r.code.rstrip('S').upper() in [str(c).rstrip('S').upper() for c in allowed_roles] or
                        (r.name and r.name.lower() in [str(c).lower() for c in allowed_roles])
                    ) if allowed_roles else False

                    if r.id in crm_lead_role_ids or is_explicitly_allowed_role or getattr(r, 'code', '') in ('ORG_ADMIN', 'SALES_REP', 'BRANCH_MANAGER'):
                        has_lead_permission = True
                        perm_granting_role = r
                        break

            # Secondary business restriction: CRMAgentAssignmentConfig.allowed_role_codes
            # If allowed_roles is configured in CRM Setup, the representative MUST possess an active role matching allowed_roles.
            # Page access ('crm.leads.view' or 'crm.leads.edit') or superuser status alone does NOT grant lead assignment eligibility.
            matches_tenant_role_restriction = True
            if allowed_roles:
                matches_tenant_role_restriction = any(
                    ra.role and (
                        ra.role.code in allowed_roles or
                        str(ra.role.id) in allowed_roles or
                        ra.role.name in allowed_roles or
                        ra.role.code.rstrip('S').upper() in [str(c).rstrip('S').upper() for c in allowed_roles] or
                        (ra.role.name and ra.role.name.lower() in [str(c).lower() for c in allowed_roles])
                    ) for ra in active_ras
                )

            # Individual user exclusion check: Active for Assignment toggle in CRM Setup
            is_excluded_by_config = str(user.id) in excluded_users

            # Determine primary role for display purposes (role_label / role_code)
            display_ra = None
            if perm_granting_role:
                display_ra = next((ra for ra in branch_matching_ras if ra.role_id == perm_granting_role.id), None)
            if not display_ra and branch_matching_ras:
                display_ra = branch_matching_ras[0]
            elif not display_ra and active_ras:
                display_ra = active_ras[0]

            role_code = display_ra.role.code if display_ra else None
            role_name = display_ra.role.name if display_ra else (user.user_type or 'Representative')
            role_label = display_ra.role.name if display_ra else (user.user_type or 'Representative')

            # Check leave / schedule exceptions for target date
            is_on_leave = False
            leave_reason = None
            if consider_leave and hasattr(user, 'profile') and hasattr(user.profile, 'employee_profile'):
                emp = user.profile.employee_profile
                exc = active_exceptions_map.get(emp.id)
                if exc:
                    is_on_leave = True
                    exc_type_display = exc.get_exception_type_display() if hasattr(exc, 'get_exception_type_display') else exc.exception_type
                    leave_reason = f"On {exc_type_display}" + (f": {exc.reason}" if exc.reason else "")

            # Determine availability status
            if not is_active_account:
                avail_status = 'INACTIVE'
                avail_reason = 'User account is inactive or login disabled'
                is_available = False
            elif not is_employee_active:
                avail_status = 'INACTIVE'
                avail_reason = employee_inactivity_reason or 'Employee profile is inactive'
                is_available = False
            elif not has_active_role:
                avail_status = 'NO_PERMISSION'
                avail_reason = 'User has no active role assignments in organization'
                is_available = False
            elif not matches_tenant_role_restriction:
                avail_status = 'ROLE_RESTRICTED'
                avail_reason = 'User role is not enabled to receive leads in CRM Setup'
                is_available = False
            elif is_excluded_by_config:
                avail_status = 'EXCLUDED'
                avail_reason = 'User is marked inactive for lead assignment in CRM Setup'
                is_available = False
            elif not has_lead_permission:
                avail_status = 'NO_PERMISSION'
                avail_reason = f"User lacks required effective permission '{cls.CANONICAL_LEAD_PERMISSION}'"
                is_available = False
            elif not has_branch_match:
                avail_status = 'OUTSIDE_BRANCH'
                avail_reason = f"User is not assigned to branch '{branch.name if branch else branch_id}'"
                is_available = False
            elif is_on_leave:
                avail_status = 'ON_LEAVE'
                avail_reason = leave_reason or 'User is on approved leave today'
                is_available = False
            else:
                avail_status = 'AVAILABLE'
                avail_reason = None
                is_available = True

            rep_item = {
                'id': str(user.id),
                'user_id': str(user.id),
                'name': f"{user.first_name} {user.last_name}".strip() or user.email,
                'display_name': f"{user.first_name} {user.last_name}".strip() or user.email,
                'email': user.email,
                'phone': user.phone,
                'user_type': user.user_type,
                'role_code': role_code,
                'role_name': role_name,
                'role_label': role_label,
                'home_branch_id': str(user.home_branch_id) if user.home_branch_id else None,
                'home_branch_name': user.home_branch.name if user.home_branch else None,
                'branch': user.home_branch.name if user.home_branch else None,
                'eligible': is_available,
                'is_available': is_available,
                'availability_status': avail_status,
                'availability_reason': avail_reason,
            }

            if is_available or include_unavailable:
                results.append(rep_item)

        return results

    @classmethod
    def validate_assignee_eligibility(
        cls,
        organization: Organization,
        user: TenantUser,
        branch: Optional[Branch] = None,
        target_date: Optional[date] = None,
        db_alias: Optional[str] = None,
    ) -> Tuple[bool, Optional[str]]:
        """
        Validates whether a specific selected user is eligible and available to receive a lead.
        """
        alias = db_alias or get_tenant_db_alias() or 'default'
        eval_date = target_date or timezone.localdate()

        if user.organization_id != organization.id:
            return False, "Target user does not belong to this organization."

        candidates = cls.get_eligible_representatives(
            organization=organization,
            branch=branch,
            target_date=eval_date,
            db_alias=alias,
            include_unavailable=True,
        )

        match = next((c for c in candidates if c['user_id'] == str(user.id)), None)
        if not match:
            return False, "User is not in the eligible representative pool."
        if not match['is_available']:
            return False, f"User is currently unavailable: {match['availability_reason'] or match['availability_status']}"

        return True, None


class LeadAutoAssignmentService:
    """
    Executes auto-assignment of a lead to an eligible available representative.
    Supports:
    - ROUND_ROBIN with concurrency-safe pointer persistence
    - LEAST_OPEN_LEADS with terminal state exclusion & deterministic tie-breaking
    - Safe fallback to UNASSIGNED without lead dropping
    """

    @classmethod
    def resolve_assignee(
        cls,
        organization: Organization,
        branch: Optional[Branch] = None,
        db_alias: Optional[str] = None,
        exclude_user_ids: Optional[List[str]] = None,
    ) -> Tuple[Optional[TenantUser], str, Optional[str]]:
        """
        Determines the assigned representative according to tenant CRM assignment config.
        Returns: (assigned_user, strategy_name, reason)
        """
        alias = db_alias or get_tenant_db_alias() or 'default'

        with transaction.atomic(using=alias):
            # Select and lock the config row to guarantee concurrency safety across workers
            config, _ = CRMAgentAssignmentConfig.objects.using(alias).select_for_update().get_or_create(
                organization=organization,
                defaults={
                    'allowed_role_codes': ['SALES_REP', 'BRANCH_MANAGER', 'FRONT_DESK', 'ORG_ADMIN'],
                    'auto_assignment_strategy': 'ROUND_ROBIN',
                    'allow_unassigned_fallback': True,
                    'consider_leave_availability': True,
                }
            )

            strategy = config.auto_assignment_strategy or 'ROUND_ROBIN'
            if strategy == 'MANUAL_ONLY':
                if config.allow_unassigned_fallback:
                    return None, 'MANUAL_ONLY', 'Auto assignment disabled by strategy (MANUAL_ONLY)'
                raise ValidationError("Auto assignment is disabled by policy (Manual only).")

            # Get eligible representatives who are currently AVAILABLE
            candidates = LeadAssignmentEligibilityService.get_eligible_representatives(
                organization=organization,
                branch=branch,
                db_alias=alias,
                include_unavailable=False,
            )

            available_candidates = [c for c in candidates if c['is_available']]
            if exclude_user_ids and len(available_candidates) > 1:
                excluded_set = {str(uid) for uid in exclude_user_ids if uid}
                filtered = [c for c in available_candidates if str(c['user_id']) not in excluded_set]
                if filtered:
                    available_candidates = filtered

            if not available_candidates:
                if config.allow_unassigned_fallback:
                    logger.warning(
                        "No available representatives for auto-assignment in org %s branch %s. Falling back to UNASSIGNED.",
                        organization.id, branch.id if branch else None,
                    )
                    return None, strategy, "NO_AVAILABLE_REPRESENTATIVE"
                raise ValidationError("No eligible representatives are currently available for auto-assignment.")

            available_user_ids = [c['user_id'] for c in available_candidates]
            available_users = list(
                TenantUser.objects.using(alias).filter(id__in=available_user_ids)
            )

            if strategy == 'ROUND_ROBIN':
                selected_user = cls._execute_round_robin(config, branch, available_users, alias)
                return selected_user, 'ROUND_ROBIN', 'Round robin rotation'

            elif strategy == 'LEAST_OPEN_LEADS':
                selected_user = cls._execute_least_open_leads(organization, available_users, alias)
                return selected_user, 'LEAST_OPEN_LEADS', 'Least open leads workload'

            else:
                # Default fallback strategy to round robin
                selected_user = cls._execute_round_robin(config, branch, available_users, alias)
                return selected_user, 'ROUND_ROBIN', 'Default round robin fallback'

    @classmethod
    def _execute_round_robin(
        cls,
        config: CRMAgentAssignmentConfig,
        branch: Optional[Branch],
        available_users: List[TenantUser],
        alias: str,
    ) -> TenantUser:
        """
        Concurrency-safe round robin rotation using locked config state.
        """
        branch_key = str(branch.id) if branch else 'org_wide'
        state = dict(config.round_robin_state or {})
        last_assigned_id = state.get(branch_key)

        # Deterministic sorting of available users
        sorted_users = sorted(available_users, key=lambda u: str(u.id))
        user_ids = [str(u.id) for u in sorted_users]

        if last_assigned_id and last_assigned_id in user_ids:
            last_index = user_ids.index(last_assigned_id)
            next_index = (last_index + 1) % len(sorted_users)
        else:
            next_index = 0

        selected_user = sorted_users[next_index]
        state[branch_key] = str(selected_user.id)
        config.round_robin_state = state
        config.save(using=alias, update_fields=['round_robin_state', 'updated_at'])

        return selected_user

    @classmethod
    def _execute_least_open_leads(
        cls,
        organization: Organization,
        available_users: List[TenantUser],
        alias: str,
    ) -> TenantUser:
        """
        Selects representative with lowest count of active (non-terminal) leads.
        Tie-breaker: oldest last assignment or deterministic user ID order.
        """
        user_workloads = []
        for user in available_users:
            open_count = Lead.objects.using(alias).filter(
                organization=organization,
                assigned_sales_user=user,
            ).exclude(
                current_status__in=TERMINAL_LEAD_STATUSES
            ).count()

            latest_assign = LeadAssignment.objects.using(alias).filter(
                assigned_to_user=user,
                status='ACTIVE',
            ).order_by('-assigned_at').first()

            last_assign_time = latest_assign.assigned_at if latest_assign else timezone.make_aware(datetime.min)
            user_workloads.append((open_count, last_assign_time, str(user.id), user))

        # Sort primarily by lowest open_count, then earliest last_assign_time, then user ID string
        user_workloads.sort(key=lambda item: (item[0], item[1], item[2]))
        return user_workloads[0][3]


class LeadAssignmentExecutionService:
    """
    Coordinates creation, reassignment, notifications, and auditing for LeadAssignments.
    """

    @classmethod
    def execute_assignment(
        cls,
        lead: Lead,
        assigned_to_user: Optional[TenantUser],
        assignment_source: str = 'MANUAL',
        assignment_strategy: str = '',
        reason: str = '',
        actor_user: Optional[TenantUser] = None,
        db_alias: Optional[str] = None,
    ) -> Optional[LeadAssignment]:
        """
        Executes assignment or leaves unassigned with audit, outbox, and notifications.
        """
        alias = db_alias or get_tenant_db_alias() or 'default'

        with transaction.atomic(using=alias):
            # Verify assigned user is active
            if assigned_to_user:
                if assigned_to_user.status != 'ACTIVE' or not assigned_to_user.is_login_allowed or not getattr(assigned_to_user, 'is_active', True):
                    raise ValidationError(f"Cannot assign lead to user '{assigned_to_user.email}': Representative account is inactive or disabled.")

            # If no user assigned (Unassigned Lead)
            if not assigned_to_user:
                lead.assigned_sales_user = None
                lead.save(using=alias, update_fields=['assigned_sales_user', 'updated_at'])

                from .models_crm import LeadActivity
                LeadActivity.objects.using(alias).create(
                    lead=lead,
                    activity_type='OTHER',
                    outcome='UNASSIGNED',
                    notes=f"Lead recorded as unassigned ({reason or 'No available agent'}).",
                    performed_by_user=actor_user,
                    activity_at=timezone.now(),
                )

                # Notify managers if unassigned alert is enabled
                config = CRMAgentAssignmentConfig.objects.using(alias).filter(organization=lead.organization).first()
                if config and config.notify_manager_on_unassigned:
                    cls._notify_managers_unassigned(lead, alias)

                record_business_audit(
                    organization=lead.organization,
                    branch=lead.branch,
                    actor_user=actor_user,
                    module='crm',
                    action_code='CRM_LEAD_UNASSIGNED',
                    entity_type='Lead',
                    entity_id=lead.id,
                    event_description=f"Lead {lead.first_name} {lead.last_name} created as unassigned ({reason or 'No available agent'})",
                    after_data={'lead_id': str(lead.id), 'branch_id': str(lead.branch_id) if lead.branch else None},
                    db_alias=alias,
                )
                return None

            # Reassignment / Existing check
            existing_active = LeadAssignment.objects.using(alias).filter(
                lead=lead,
                assignment_type='SALES',
                status='ACTIVE',
            ).first()

            if existing_active and existing_active.assigned_to_user_id == assigned_to_user.id:
                # Idempotent replay protection
                return existing_active

            prev_user = existing_active.assigned_to_user if existing_active else None

            # End previous assignment
            if existing_active:
                existing_active.status = 'INACTIVE'
                existing_active.unassigned_at = timezone.now()
                existing_active.save(using=alias, update_fields=['status', 'unassigned_at', 'updated_at'])

            new_assign = LeadAssignment.objects.using(alias).create(
                lead=lead,
                assigned_to_user=assigned_to_user,
                assigned_by_user=actor_user,
                assignment_type='SALES',
                assignment_source=assignment_source,
                assignment_strategy=assignment_strategy or '',
                reason=reason or '',
                branch=lead.branch,
                previous_assignment=existing_active,
                status='ACTIVE',
            )

            lead.assigned_sales_user = assigned_to_user
            lead.save(using=alias, update_fields=['assigned_sales_user', 'updated_at'])

            # Record timeline activity
            from .models_crm import LeadActivity
            act_outcome = 'REASSIGNED' if prev_user else 'ASSIGNED'
            assigned_user_name = f"{assigned_to_user.first_name} {assigned_to_user.last_name}".strip() or assigned_to_user.email
            prev_user_name = f"{prev_user.first_name} {prev_user.last_name}".strip() or prev_user.email if prev_user else None
            act_notes = (
                f"Assigned to {assigned_user_name} ({assigned_to_user.email}) [{assignment_source}]."
                + (f" Previously assigned to {prev_user_name}." if prev_user else "")
                + (f" Reason: {reason}" if reason else "")
            ).strip()

            LeadActivity.objects.using(alias).create(
                lead=lead,
                activity_type='OTHER',
                outcome=act_outcome,
                notes=act_notes,
                performed_by_user=actor_user,
                activity_at=timezone.now(),
            )

            # Audit & Outbox
            action_code = 'CRM_LEAD_REASSIGNED' if prev_user else 'CRM_LEAD_ASSIGNED'
            record_business_audit(
                organization=lead.organization,
                branch=lead.branch,
                actor_user=actor_user,
                module='crm',
                action_code=action_code,
                entity_type='LeadAssignment',
                entity_id=new_assign.id,
                event_description=(
                    f"Assigned lead {lead.first_name} {lead.last_name} to {assigned_to_user.email} [{assignment_source}]"
                    + (f" (reassigned from {prev_user.email})" if prev_user else "")
                ),
                before_data={'assigned_to_user_id': str(prev_user.id) if prev_user else None},
                after_data={
                    'assigned_to_user_id': str(assigned_to_user.id),
                    'assignment_source': assignment_source,
                    'assignment_strategy': assignment_strategy,
                    'branch_id': str(lead.branch_id) if lead.branch else None,
                },
                db_alias=alias,
            )

            outbox_payload = {
                'lead_id': str(lead.id),
                'lead_name': f"{lead.first_name} {lead.last_name}".strip(),
                'branch': lead.branch.name if lead.branch else 'General',
                'branch_id': str(lead.branch_id) if lead.branch else None,
                'assigned_user_id': str(assigned_to_user.id),
                'assigned_user_name': assigned_user_name,
                'previous_user_id': str(prev_user.id) if prev_user else None,
                'previous_user_name': prev_user_name,
                'assigned_by': str(actor_user.id) if actor_user else None,
                'assignment_source': assignment_source,
                'assignment_strategy': assignment_strategy,
                'status': lead.current_status,
                'priority': getattr(lead, 'priority', 'MEDIUM'),
                'assigned_timestamp': timezone.now().isoformat(),
                'created_at': timezone.now().isoformat(),
            }

            # Enqueue canonical LEAD_ASSIGNED outbox event
            enqueue_outbox_event(
                organization=lead.organization,
                event_type='LEAD_ASSIGNED',
                aggregate_type='Lead',
                aggregate_id=lead.id,
                payload=outbox_payload,
                db_alias=alias,
            )

            # Enqueue legacy compatibility event
            enqueue_outbox_event(
                organization=lead.organization,
                event_type='crm.lead.assigned',
                aggregate_type='Lead',
                aggregate_id=lead.id,
                payload=outbox_payload,
                db_alias=alias,
            )

            # In-App Notification to assigned representative
            from .services_crm import send_in_app_notification
            is_reassigned = bool(prev_user)
            notif_title = 'Lead Reassigned to You' if is_reassigned else 'New Lead Assigned'
            notif_msg = (
                f"Lead {lead.first_name} {lead.last_name} has been reassigned to you by {actor_user.first_name if actor_user else 'System'}."
                if is_reassigned
                else f"A new lead has been assigned to you: {lead.first_name} {lead.last_name} — {lead.branch.name if lead.branch else 'General'}"
            )

            send_in_app_notification(
                organization=lead.organization,
                user=assigned_to_user,
                notification_type='LEAD_ASSIGNED',
                title=notif_title,
                message=notif_msg,
                data={
                    'lead_id': str(lead.id),
                    'lead_name': f"{lead.first_name} {lead.last_name}",
                    'branch_name': lead.branch.name if lead.branch else 'General',
                    'branch_id': str(lead.branch_id) if lead.branch else None,
                    'previous_user_id': str(prev_user.id) if prev_user else None,
                    'previous_user_name': prev_user_name,
                    'assignment_source': assignment_source,
                    'assigned_by': actor_user.email if actor_user else 'System',
                    'assigned_timestamp': timezone.now().isoformat(),
                },
                deep_link=f"/crm/leads?lead_id={lead.id}",
                idempotency_key=f"lead_assigned:{lead.id}:{assigned_to_user.id}:{new_assign.id}",
                db_alias=alias,
            )

            # Record in LeadTransferBatch for Pipeline Transfers & Audit Log
            if prev_user != assigned_to_user:
                try:
                    from .models_crm import LeadTransferBatch, TrialBooking, SalesFollowupTask
                    from .services_lead_transfer import get_user_display_name

                    trials_cnt = TrialBooking.objects.using(alias).filter(lead=lead).count()
                    tasks_cnt = SalesFollowupTask.objects.using(alias).filter(lead=lead, status__in=['PENDING', 'IN_PROGRESS']).count()

                    t_mode = 'TAKEOVER' if assignment_strategy == 'TAKEOVER' else ('ROUND_ROBIN' if assignment_source == 'AUTO' else 'INDIVIDUAL')
                    LeadTransferBatch.objects.using(alias).create(
                        organization=lead.organization,
                        source_user=prev_user,
                        source_user_name=get_user_display_name(prev_user) if prev_user else 'Unassigned',
                        target_users_summary=[{
                            'user_id': str(assigned_to_user.id),
                            'user_name': get_user_display_name(assigned_to_user),
                            'leads_count': 1,
                            'percentage': 100.0,
                        }],
                        transfer_mode=t_mode,
                        leads_count=1,
                        trials_count=trials_cnt,
                        followups_count=tasks_cnt,
                        affected_lead_ids=[str(lead.id)],
                        reason=reason or (f"Reassigned to {get_user_display_name(assigned_to_user)}" if prev_user else f"Assigned to {get_user_display_name(assigned_to_user)}"),
                        performed_by_user=actor_user,
                        status='COMPLETED',
                    )
                except Exception as log_exc:
                    logger.warning("Failed to record LeadTransferBatch for assignment of lead %s: %s", lead.id, log_exc)

            return new_assign

    @classmethod
    def _notify_managers_unassigned(cls, lead: Lead, alias: str):
        """
        Sends notifications to branch/org managers when a lead is created as UNASSIGNED.
        """
        from .services_crm import send_in_app_notification
        from .models_rbac import RoleAssignment
        manager_ras = RoleAssignment.objects.using(alias).filter(
            organization=lead.organization,
            role__code__in=['BRANCH_MANAGER', 'ORG_ADMIN'],
            status='ACTIVE',
            is_active=True,
        ).select_related('user')

        notified_user_ids = set()
        for ra in manager_ras:
            user = ra.user
            if user and user.status == 'ACTIVE' and user.id not in notified_user_ids:
                notified_user_ids.add(user.id)
                send_in_app_notification(
                    organization=lead.organization,
                    user=user,
                    notification_type='LEAD_UNASSIGNED',
                    title='Unassigned Lead Requires Attention',
                    message=f"Lead {lead.first_name} {lead.last_name} was created as UNASSIGNED (no available representative).",
                    data={
                        'lead_id': str(lead.id),
                        'lead_name': f"{lead.first_name} {lead.last_name}",
                        'branch_name': lead.branch.name if lead.branch else 'General',
                        'branch_id': str(lead.branch_id) if lead.branch else None,
                    },
                    deep_link=f"/crm/leads?lead_id={lead.id}",
                    idempotency_key=f"lead_unassigned:{lead.id}:{user.id}",
                    db_alias=alias,
                )
