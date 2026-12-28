"""
Tenant core views — Tenant-scoped API endpoints.
All endpoints require Tenant JWT authentication and route to the tenant's dedicated DB.
Enforces real-time database-driven RBAC authorization and branch/resource scoping.
"""

import logging
import uuid
from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError, RestrictedError
from django.utils import timezone
from rest_framework import viewsets, permissions, status
from rest_framework.views import APIView
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied, AuthenticationFailed

from config.routers import get_tenant_db_alias
from .models_org import Organization, CompanyEntity, Location, Branch
from .models_users import TenantUser, Department, UserBranch
from .models_rbac import (
    Role, RoleAssignment, ModuleCatalog, SubmoduleCatalog,
    Permission, RolePermissionSet, RolePermissionSetItem,
    RoleModuleAccess, RoleSubmoduleAccess, BranchModule,
)
from .models_govern import (
    OrganizationSettings, BranchSettings, NotificationTemplate,
    BranchWorkingHours, BranchOperatingException,
)
from .models_privacy import TenantAuditEvent
from .serializers import (
    OrganizationSerializer, CompanyEntitySerializer, LocationSerializer, BranchSerializer,
    TenantUserSerializer, TenantUserCreateSerializer, DepartmentSerializer, UserBranchSerializer,
    RoleSerializer, RoleAssignmentSerializer, ModuleCatalogSerializer, SubmoduleCatalogSerializer,
    PermissionSerializer, RolePermissionSetSerializer, RolePermissionSetItemSerializer,
    BranchModuleSerializer, OrganizationSettingsSerializer, BranchSettingsSerializer,
    NotificationTemplateSerializer, TenantAuditEventSerializer,
    BranchWorkingHoursSerializer, BranchOperatingExceptionSerializer,
)
from .permissions import TenantRBACPermission, RequireActiveTenantAndOrg
from .rbac_engine import RBACAuthorizationEngine
from .audit import emit_audit_event, snapshot_model_state

logger = logging.getLogger(__name__)


class TenantDBMixin:
    """
    Mixin that routes queryset to the active tenant's dedicated DB.

    Fail-closed: raises PermissionDenied (HTTP 403) if no tenant DB alias is
    active on the current request. This prevents any accidental fallback to
    the Master DB ('default').
    """

    def get_db(self) -> str:
        """Return the active tenant DB alias, or raise PermissionDenied."""
        alias = get_tenant_db_alias()
        if not alias:
            raise PermissionDenied(
                'Tenant context is not active for this request. '
                'A valid tenant JWT with a tenant_id (tid) claim is required '
                'to access tenant-scoped resources.'
            )
        return alias

    def get_tenant_id(self) -> str:
        """Resolve current tenant ID from auth context or active DB alias."""
        request = getattr(self, 'request', None)
        if request and hasattr(request, 'user'):
            tid = getattr(request.user, '_tenant_id', None)
            if tid:
                return str(tid)
            if hasattr(request, 'auth') and isinstance(request.auth, dict):
                tid = request.auth.get('tid')
                if tid:
                    return str(tid)

        db_alias = self.get_db()
        from apps.master.models_infra import TenantDataSource
        clean_alias = db_alias.replace('tenant_tenant_', 'tenant_').replace('tenant_', '')
        ds = TenantDataSource.objects.using('default').filter(
            db_name__icontains=clean_alias
        ).first()
        if ds and ds.tenant_id:
            return str(ds.tenant_id)
        raise PermissionDenied('Could not resolve authoritative tenant context.')

    def get_queryset(self):
        if hasattr(super(), 'get_queryset'):
            qs = super().get_queryset()
        else:
            qs = self.queryset
        return qs.using(self.get_db())

    def perform_create(self, serializer):
        db = self.get_db()
        action_name = getattr(self, 'audit_action_map', {}).get('create', 'CREATE')
        with transaction.atomic(using=db):
            instance = serializer.save()
            after_state = snapshot_model_state(instance)
            emit_audit_event(
                action=action_name,
                resource_type=instance.__class__.__name__,
                resource_id=str(instance.pk),
                request=self.request,
                instance=instance,
                before_state=None,
                after_state=after_state,
                db_alias=db,
            )

    def perform_update(self, serializer):
        instance = serializer.instance
        from .models_users import TenantUser
        # RoleAssignment, branch_access, and UserDepartment updates are strictly for TenantUser instances.
        # Roles and other non-user models must bypass user-specific assignment logic.
        if not (isinstance(instance, TenantUser) or hasattr(instance, 'user_type') or instance.__class__.__name__ == 'TenantUser'):
            return super().perform_update(serializer)

        with transaction.atomic(using=self.get_db()):
            db = self.get_db()
            data = self.request.data
            from .models_rbac import Role, RoleAssignment
            from .models_users import UserDepartment, Department, UserBranch
            from .models_org import Branch

            from rest_framework.exceptions import ValidationError
            role_id = data.get('role_id') or data.get('role')
            role_obj = None
            if role_id:
                try:
                    role_obj = Role.objects.using(db).filter(id=uuid.UUID(str(role_id))).first()
                except (ValueError, TypeError, AttributeError):
                    role_obj = Role.objects.using(db).filter(code=str(role_id)).first()
                if role_obj is None:
                    raise ValidationError({'role_id': 'Select a valid role.'})
            if not role_obj:
                curr_ra = RoleAssignment.objects.using(db).filter(user=instance, is_active=True).first()
                if curr_ra:
                    role_obj = curr_ra.role

            branch_access = data.get('branch_access')
            resolved_access = []
            if branch_access is not None:
                if not role_obj or role_obj.scope != 'BRANCH' or not role_obj.is_active or role_obj.organization_id != instance.organization_id:
                    raise ValidationError({'branch_access': 'Select an active branch-scoped role.'})
                if not isinstance(branch_access, list):
                    raise ValidationError({'branch_access': 'Expected a list of branch access entries.'})
                seen = set()
                for entry in branch_access:
                    if not isinstance(entry, dict) or type(entry.get('enabled')) is not bool:
                        raise ValidationError({'branch_access': 'Each entry requires branch_id and enabled (true/false).'})
                    try:
                        branch_pk = uuid.UUID(str(entry.get('branch_id')))
                    except (ValueError, TypeError, AttributeError):
                        raise ValidationError({'branch_access': 'Invalid branch ID.'})
                    branch_obj = Branch.objects.using(db).filter(pk=branch_pk, organization_id=instance.organization_id).first()
                    if not branch_obj or branch_pk in seen:
                        raise ValidationError({'branch_access': 'Branch is missing or repeated.'})
                    if entry['enabled'] and branch_obj.status != 'ACTIVE':
                        raise ValidationError({'branch_access': 'Cannot enable access to an inactive branch.'})
                    self.validate_branch_scope(branch_pk)
                    seen.add(branch_pk)
                    resolved_access.append((branch_obj, entry['enabled']))

            branch_id = data.get('primary_branch_id') or data.get('home_branch') or data.get('branch_id') or data.get('branch')
            br_obj = None
            if branch_id:
                try:
                    br_obj = Branch.objects.using(db).filter(id=uuid.UUID(str(branch_id))).first()
                except (ValueError, TypeError, AttributeError):
                    br_obj = Branch.objects.using(db).filter(name__iexact=str(branch_id)).first()
                if br_obj is None:
                    raise ValidationError({'branch_id': 'Select a valid branch.'})
                self.validate_branch_scope(br_obj.id)
            old_branch_id = instance.home_branch_id
            old_username = instance.username
            super().perform_update(serializer)

            instance.refresh_from_db(using=db)
            if instance.username != old_username:
                from .services_reliability import record_business_audit
                record_business_audit(
                    organization=instance.organization,
                    actor_user=self.request.user if hasattr(self.request, 'user') and self.request.user.is_authenticated else None,
                    module='core',
                    action_code='TENANT_USER_USERNAME_UPDATED',
                    entity_type='TenantUser',
                    entity_id=instance.id,
                    event_description=f"Username updated from '{old_username}' to '{instance.username}' for {instance.email}",
                    before_data={'username': old_username},
                    after_data={'username': instance.username},
                    db_alias=db,
                )

                try:
                    from apps.master.services_auth_directory import sync_tenant_user_identity
                    tenant_id = self.get_tenant_id()
                    sync_tenant_user_identity(instance, tenant_id=tenant_id, db=db)
                except Exception as sync_e:
                    logger.warning("Failed to sync updated username for %s: %s", instance.email, sync_e)

            if branch_access is not None:
                enabled_branches = [b for b, en in resolved_access if en]
                primary_branch_obj = None
                if br_obj and br_obj in enabled_branches:
                    primary_branch_obj = br_obj
                elif instance.home_branch and instance.home_branch in enabled_branches:
                    primary_branch_obj = instance.home_branch
                elif enabled_branches:
                    primary_branch_obj = enabled_branches[0]

                if primary_branch_obj and instance.home_branch != primary_branch_obj:
                    instance.home_branch = primary_branch_obj
                    instance.save(using=db, update_fields=['home_branch'])

                for branch_obj, enabled in resolved_access:
                    assignments = RoleAssignment.objects.using(db).filter(
                        user=instance, role=role_obj, branch=branch_obj,
                    )
                    assignment = assignments.order_by('-created_at').first()
                    assignments.exclude(pk=assignment.pk if assignment else None).update(is_active=False, status='INACTIVE')
                    if assignment is None:
                        assignment = RoleAssignment(organization=instance.organization,
                                                    user=instance, role=role_obj, branch=branch_obj)
                    assignment.is_active = enabled
                    assignment.status = 'ACTIVE' if enabled else 'INACTIVE'
                    assignment.scope_type = 'BRANCH'
                    assignment.save(using=db)

                    is_pri = (branch_obj == primary_branch_obj) if enabled else False
                    if enabled:
                        UserBranch.objects.using(db).update_or_create(
                            user=instance,
                            branch=branch_obj,
                            defaults={
                                'is_primary': is_pri,
                                'scope_type': 'HOME' if is_pri else 'ADDITIONAL',
                                'relationship_type': 'PRIMARY' if is_pri else 'SECONDARY',
                                'status': 'ACTIVE',
                                'is_active': True,
                            }
                        )
                    else:
                        UserBranch.objects.using(db).filter(user=instance, branch=branch_obj).update(
                            status='INACTIVE', is_active=False, is_primary=False
                        )
            else:
                clear_home = (
                    data.get('clear_home_branch') is True
                    or ('home_branch' in data and not data.get('home_branch'))
                    or ('primary_branch_id' in data and not data.get('primary_branch_id'))
                    or (str(branch_id).lower() in ('all', 'none', 'null', ''))
                )
                if br_obj:
                    instance.home_branch = br_obj
                    instance.save(using=db, update_fields=['home_branch'])
                    UserBranch.objects.using(db).filter(user=instance, scope_type='HOME').exclude(branch=br_obj).update(status='INACTIVE', is_active=False, is_primary=False)
                    UserBranch.objects.using(db).update_or_create(
                        user=instance, branch=br_obj, scope_type='HOME',
                        defaults={'is_primary': True, 'relationship_type': 'PRIMARY', 'status': 'ACTIVE', 'is_active': True}
                    )
                    if not role_obj:
                        RoleAssignment.objects.using(db).filter(
                            user=instance, is_active=True, role__scope='BRANCH', branch_id=old_branch_id,
                        ).update(branch=br_obj, scope_type='BRANCH')
                elif clear_home and ('home_branch' in data or 'primary_branch_id' in data or 'clear_home_branch' in data):
                    instance.home_branch = None
                    instance.save(using=db, update_fields=['home_branch'])
                    UserBranch.objects.using(db).filter(user=instance).update(status='INACTIVE', is_active=False, is_primary=False)

                existing_role = role_obj and RoleAssignment.objects.using(db).filter(user=instance, role=role_obj, is_active=True).exists()
                if role_obj and (br_obj or not existing_role or clear_home):
                    RoleAssignment.objects.using(db).filter(user=instance, is_active=True).update(is_active=False, status='INACTIVE')
                    assigned_branch = instance.home_branch if role_obj.scope == 'BRANCH' else None
                    RoleAssignment.objects.using(db).create(
                        organization=instance.organization, user=instance, role=role_obj,
                        branch=assigned_branch,
                        scope_type='BRANCH' if assigned_branch else 'ORGANIZATION',
                        status='ACTIVE', is_active=True,
                    )

            # Update department if provided
            dept_id = data.get('department_id') or data.get('department')
            if dept_id:
                dept_obj = None
                try:
                    dept_obj = Department.objects.using(db).filter(id=dept_id).first()
                except Exception:
                    dept_obj = Department.objects.using(db).filter(code=dept_id).first()
                if dept_obj:
                    UserDepartment.objects.using(db).filter(user=instance).exclude(department=dept_obj).update(status='INACTIVE', is_primary=False)
                    UserDepartment.objects.using(db).update_or_create(
                        user=instance,
                        department=dept_obj,
                        defaults={'is_primary': True, 'status': 'ACTIVE'}
                    )
    def perform_destroy(self, instance):
        db = self.get_db()
        action_name = getattr(self, 'audit_action_map', {}).get('destroy', 'DELETE')
        with transaction.atomic(using=db):
            before_state = snapshot_model_state(instance)
            resource_type = instance.__class__.__name__
            resource_id = str(instance.pk)
            emit_audit_event(
                action=action_name,
                resource_type=resource_type,
                resource_id=resource_id,
                request=self.request,
                instance=instance,
                before_state=before_state,
                after_state=None,
                db_alias=db,
            )
            instance.delete(using=db)

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx['db_alias'] = self.get_db()
        return ctx


class TenantScopeMixin:
    """
    Enforces branch and resource scope boundaries on querysets and mutations.
    Queries live RoleAssignment records from the tenant database.

    Scope rules:
      - ORG scope: unrestricted access across the tenant organization.
      - BRANCH scope: restricted strictly to the user's assigned branch(es).
      - Cross-branch access is strictly blocked (fails closed).
    """

    def get_user_branch_scope(self):
        """
        Returns (is_org_wide: bool, allowed_branch_ids: list).
        Evaluates active assignments in real time from the tenant DB.
        """
        db = self.get_db()
        user = self.request.user
        if not user or not user.is_authenticated:
            return False, []

        active_assignments = list(
            RoleAssignment.objects.using(db)
            .filter(user_id=user.id, is_active=True)
            .select_related('role')
        )

        if not active_assignments:
            return False, []

        # If any active role has ORG or ORGANIZATION scope, user has full organization visibility
        for ra in active_assignments:
            if ra.role.is_active and ra.role.scope in ('ORG', 'ORGANIZATION'):
                return True, []

        # Otherwise, collect assigned branch IDs
        branch_ids = [
            ra.branch_id for ra in active_assignments
            if ra.branch_id and ra.role.is_active
        ]
        return False, branch_ids

    def filter_queryset_by_scope(self, qs):
        is_org_wide, branch_ids = self.get_user_branch_scope()
        if is_org_wide:
            return qs

        # If user has no active branch assignments, return empty queryset
        if not branch_ids:
            return qs.none()

        model = qs.model
        if hasattr(model, 'home_branch'):
            return qs.filter(home_branch_id__in=branch_ids)
        elif hasattr(model, 'branch'):
            return qs.filter(branch_id__in=branch_ids)
        elif model == Branch:
            return qs.filter(id__in=branch_ids)

        return qs

    def get_queryset(self):
        qs = super().get_queryset()
        return self.filter_queryset_by_scope(qs)

    def validate_branch_scope(self, branch_id):
        """Raise PermissionDenied if target branch_id violates user's branch scope."""
        is_org_wide, branch_ids = self.get_user_branch_scope()
        if is_org_wide:
            return
        if not branch_ids or str(branch_id) not in [str(b) for b in branch_ids]:
            logger.warning(
                'Cross-branch violation blocked: user=%s target_branch=%s allowed=%s',
                self.request.user.email, branch_id, branch_ids,
            )
            raise PermissionDenied(
                "Branch scope violation: you cannot access or modify records for another branch."
            )

    def perform_create(self, serializer):
        data = self.request.data
        branch_id = data.get('branch_id') or data.get('home_branch') or data.get('branch')
        if branch_id:
            self.validate_branch_scope(branch_id)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        instance = serializer.instance
        branch_id = (
            getattr(instance, 'home_branch_id', None) or
            getattr(instance, 'branch_id', None) or
            (instance.id if isinstance(instance, Branch) else None)
        )
        if branch_id:
            self.validate_branch_scope(branch_id)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        branch_id = (
            getattr(instance, 'home_branch_id', None) or
            getattr(instance, 'branch_id', None) or
            (instance.id if isinstance(instance, Branch) else None)
        )
        if branch_id:
            self.validate_branch_scope(branch_id)
        super().perform_destroy(instance)


# ---------------------------------------------------------------------------
# ViewSets
# ---------------------------------------------------------------------------

class OrganizationViewSet(TenantDBMixin, viewsets.ReadOnlyModelViewSet):
    """Read-only — org structure is managed by platform team."""
    permission_classes = [RequireActiveTenantAndOrg]
    serializer_class = OrganizationSerializer
    queryset = Organization.objects.all()


class LocationViewSet(TenantDBMixin, viewsets.ReadOnlyModelViewSet):
    """Read-only — locations managed by platform team."""
    permission_classes = [RequireActiveTenantAndOrg]
    serializer_class = LocationSerializer
    queryset = Location.objects.all()


def _get_request_org(request, db: str):
    """
    Resolves the canonical Organization for the requesting user/request within the tenant DB.
    """
    org = getattr(request, 'organization', None)
    if org:
        return org
    user = getattr(request, 'user', None)
    if user and hasattr(user, 'organization') and user.organization:
        return user.organization
    if user and getattr(user, 'organization_id', None):
        from .models_org import Organization
        return Organization.objects.using(db).filter(id=user.organization_id).first()
    from .models_org import Organization
    return Organization.objects.using(db).filter(status='ACTIVE').first()


class BranchViewSet(TenantScopeMixin, TenantDBMixin, viewsets.ModelViewSet):
    """
    Branches managed by tenant org admin.
    Authorized via centralized RBAC against core.settings.*.
    Audited on all mutations with before/after state snapshots.
    """
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'settings'
    action_permission_map = {
        'list': 'core.settings.view',
        'retrieve': 'core.settings.view',
        'create': 'core.settings.edit',
        'update': 'core.settings.edit',
        'partial_update': 'core.settings.edit',
        'destroy': 'core.settings.edit',
        'deactivate': 'core.settings.edit',
        'reactivate': 'core.settings.edit',
    }
    serializer_class = BranchSerializer
    queryset = Branch.objects.all()

    def get_queryset(self):
        db = self.get_db()
        org = _get_request_org(self.request, db)
        qs = Branch.objects.using(db).select_related('location', 'company_entity').all()
        if org:
            qs = qs.filter(organization=org)

        # For detail actions (retrieve, update, reactivate, deactivate), do not filter by status
        if self.action in ('retrieve', 'update', 'partial_update', 'destroy', 'deactivate', 'reactivate'):
            return self.filter_queryset_by_scope(qs)

        status_param = self.request.query_params.get('status')
        if status_param:
            if status_param.upper() != 'ALL':
                qs = qs.filter(status=status_param.upper())
        else:
            is_active_param = self.request.query_params.get('is_active')
            if is_active_param is not None:
                if str(is_active_param).lower() in ('true', '1'):
                    qs = qs.filter(status='ACTIVE')
                elif str(is_active_param).lower() in ('false', '0'):
                    qs = qs.exclude(status='ACTIVE')
            else:
                # By default, general list endpoints return only operational/active branches
                qs = qs.filter(status='ACTIVE')

        return self.filter_queryset_by_scope(qs)

    def perform_create(self, serializer):
        db = self.get_db()
        org = _get_request_org(self.request, db)
        if not org:
            raise PermissionDenied("Active organization context is required to create a branch.")

        code = serializer.validated_data.get('code')
        if Branch.objects.using(db).filter(organization=org, code=code).exists():
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'code': f"A branch with code '{code}' already exists in this organization."})

        # Resolve or create Location
        location = serializer.validated_data.get('location')
        if not location:
            city_name = str(serializer.validated_data.pop('city', None) or self.request.data.get('city') or 'Main').strip()
            loc_code = f"LOC-{city_name.upper().replace(' ', '-')[:20]}"
            from .models_org import Location
            location = Location.objects.using(db).filter(organization=org, city__iexact=city_name).first()
            if not location:
                location = Location.objects.using(db).create(
                    organization=org,
                    name=city_name,
                    city=city_name,
                    code=loc_code,
                    status='ACTIVE',
                )

        with transaction.atomic(using=db):
            branch = serializer.save(organization=org, location=location)

            # Auto-seed default 7-day working hours for the new branch if none exist
            from .models_govern import BranchWorkingHours
            for dow in range(1, 8):
                BranchWorkingHours.objects.using(db).get_or_create(
                    branch=branch,
                    day_of_week=dow,
                    defaults={
                        'open_time': branch.business_open_time or '06:00',
                        'close_time': branch.business_close_time or '22:00',
                        'is_open': True,
                    }
                )

            emit_audit_event(
                action='CREATE',
                resource_type='Branch',
                resource_id=str(branch.pk),
                request=self.request,
                instance=branch,
                before_state=None,
                after_state=snapshot_model_state(branch),
                db_alias=db,
            )

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        db = self.get_db()
        fresh = Branch.objects.using(db).select_related('location', 'company_entity').get(pk=instance.pk)
        return Response(self.get_serializer(fresh).data)

    def perform_update(self, serializer):
        db = self.get_db()
        instance = serializer.instance
        self.validate_branch_scope(instance.id)

        code = serializer.validated_data.get('code')
        if code and Branch.objects.using(db).filter(organization=instance.organization, code=code).exclude(pk=instance.pk).exists():
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'code': f"A branch with code '{code}' already exists in this organization."})

        city_name = serializer.validated_data.pop('city', None)
        if not city_name:
            city_name = self.request.data.get('city')

        extra_kwargs = {}
        if city_name:
            city_name = str(city_name).strip()
            from .models_org import Location
            if instance.location:
                is_exclusive = Branch.objects.using(db).filter(location=instance.location).exclude(pk=instance.pk).count() == 0
                if is_exclusive:
                    instance.location.city = city_name
                    instance.location.name = city_name
                    instance.location.save(using=db)
                    extra_kwargs['location'] = instance.location
                else:
                    loc = Location.objects.using(db).filter(organization=instance.organization, city__iexact=city_name).first()
                    if not loc:
                        loc_code = f"LOC-{city_name.upper().replace(' ', '-')[:20]}"
                        loc = Location.objects.using(db).create(
                            organization=instance.organization,
                            name=city_name,
                            city=city_name,
                            code=loc_code,
                            status='ACTIVE',
                        )
                    extra_kwargs['location'] = loc
            else:
                loc = Location.objects.using(db).filter(organization=instance.organization, city__iexact=city_name).first()
                if not loc:
                    loc_code = f"LOC-{city_name.upper().replace(' ', '-')[:20]}"
                    loc = Location.objects.using(db).create(
                        organization=instance.organization,
                        name=city_name,
                        city=city_name,
                        code=loc_code,
                        status='ACTIVE',
                    )
                extra_kwargs['location'] = loc

        with transaction.atomic(using=db):
            before_state = snapshot_model_state(instance)
            updated_branch = serializer.save(**extra_kwargs)
            after_state = snapshot_model_state(updated_branch)
            emit_audit_event(
                action='UPDATE',
                resource_type='Branch',
                resource_id=str(updated_branch.pk),
                request=self.request,
                instance=updated_branch,
                before_state=before_state,
                after_state=after_state,
                db_alias=db,
            )

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except (ProtectedError, RestrictedError):
            return Response(
                {
                    "code": "BRANCH_HAS_HISTORY",
                    "detail": "This branch has operational history and cannot be deleted. Deactivate it instead.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as e:
            detail_msg = getattr(e, 'detail', str(e))
            if isinstance(detail_msg, dict):
                detail_msg = detail_msg.get('detail', str(detail_msg))
            elif isinstance(detail_msg, list):
                detail_msg = detail_msg[0]
            return Response(
                {
                    "code": "BRANCH_HAS_HISTORY",
                    "detail": str(detail_msg),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    def perform_destroy(self, instance):
        db = self.get_db()
        self.validate_branch_scope(instance.id)

        # Protect historical business records from destructive deletion
        from .models_classes import ClassOccurrence
        from .models_bookings import Booking
        from .models_memberships import Membership
        from .models_crm import Lead
        from .models_users import UserBranch

        has_classes = ClassOccurrence.objects.using(db).filter(branch=instance).exists()
        has_bookings = Booking.objects.using(db).filter(occurrence__branch=instance).exists()
        has_memberships = Membership.objects.using(db).filter(Q(home_branch=instance) | Q(purchase_branch=instance)).exists()
        has_leads = Lead.objects.using(db).filter(branch=instance).exists()
        has_staff = UserBranch.objects.using(db).filter(branch=instance).exists()

        if has_classes or has_bookings or has_memberships or has_leads or has_staff:
            from rest_framework.exceptions import ValidationError
            raise ValidationError(
                "This branch has operational history (classes, bookings, leads, staff, or memberships) and cannot be deleted. "
                "Deactivate it instead."
            )

        with transaction.atomic(using=db):
            # Clean up branch's owned configuration child records before deleting the branch itself
            from .models_govern import BranchWorkingHours, BranchOperatingException
            BranchWorkingHours.objects.using(db).filter(branch=instance).delete()
            BranchOperatingException.objects.using(db).filter(branch=instance).delete()

            before_state = snapshot_model_state(instance)
            emit_audit_event(
                action='DELETE',
                resource_type='Branch',
                resource_id=str(instance.pk),
                request=self.request,
                instance=instance,
                before_state=before_state,
                after_state=None,
                db_alias=db,
            )
            instance.delete(using=db)

    @action(detail=True, methods=['post'], url_path='deactivate')
    def deactivate(self, request, pk=None):
        branch = self.get_object()
        self.validate_branch_scope(branch.id)
        db = self.get_db()
        reason = request.data.get('reason', 'Deactivated by administrator.')
        with transaction.atomic(using=db):
            before_state = snapshot_model_state(branch)
            branch.status = 'INACTIVE'
            branch.deactivated_at = timezone.now()
            branch.deactivation_reason = reason
            branch.save(using=db)
            after_state = snapshot_model_state(branch)
            emit_audit_event(
                action='DEACTIVATE',
                resource_type='Branch',
                resource_id=str(branch.pk),
                request=request,
                instance=branch,
                before_state=before_state,
                after_state=after_state,
                db_alias=db,
            )
        return Response(self.get_serializer(branch).data)

    @action(detail=True, methods=['post'], url_path='reactivate')
    def reactivate(self, request, pk=None):
        branch = self.get_object()
        self.validate_branch_scope(branch.id)
        db = self.get_db()
        with transaction.atomic(using=db):
            before_state = snapshot_model_state(branch)
            branch.status = 'ACTIVE'
            branch.activated_at = timezone.now()
            branch.deactivated_at = None
            branch.deactivation_reason = ''
            branch.save(using=db)
            after_state = snapshot_model_state(branch)
            emit_audit_event(
                action='REACTIVATE',
                resource_type='Branch',
                resource_id=str(branch.pk),
                request=request,
                instance=branch,
                before_state=before_state,
                after_state=after_state,
                db_alias=db,
            )
        return Response(self.get_serializer(branch).data)


class DepartmentViewSet(TenantDBMixin, viewsets.ModelViewSet):
    """Tenant departments management."""
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'departments'
    permission_prefix = 'core.departments'
    serializer_class = DepartmentSerializer
    queryset = Department.objects.all()

    def get_queryset(self):
        db = self.get_db()
        org = _get_request_org(self.request, db)
        qs = Department.objects.using(db).all()
        if org:
            qs = qs.filter(organization=org)
        return qs


from rest_framework.pagination import PageNumberPagination as _BasePageNumberPagination


class StaffUserPagination(_BasePageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 500

    def get_paginated_response(self, data):
        summary = getattr(self, '_staff_summary', None) or {}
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


class TenantUserViewSet(TenantScopeMixin, TenantDBMixin, viewsets.ModelViewSet):
    """
    Tenant user management.
    Requires active tenant, active org, and live active role assignment.
    Branch-scoped staff can only view and manage users within their assigned branch.
    """
    permission_classes = [TenantRBACPermission]
    pagination_class = StaffUserPagination
    required_module = 'core'
    required_submodule = 'users'
    permission_prefix = 'core.users'
    action_permission_map = {
        'reactivate': 'core.users.edit',
        'deactivate': 'core.users.delete',
        'toggle_active': 'core.users.edit',
        'reset_password': 'core.users.edit',
        'resend_invite': 'core.users.edit',
        'resend_invite_dash': 'core.users.edit',
    }
    queryset = TenantUser.objects.all()

    def get_queryset(self):
        db = self.get_db()
        qs = TenantUser.objects.using(db).select_related(
            'organization',
            'home_branch__location',
            'profile__employee_profile__reporting_manager__user_profile__user',
        ).prefetch_related(
            'role_assignments__role',
            'role_assignments__branch',
            'department_memberships__department',
        ).all()
        qs = self.filter_queryset_by_scope(qs)

        # Strictly exclude customer members from Administration -> Users (Staff & User Management).
        # Customer members must only be managed within the Members Module.
        from django.db.models import Q, Exists, OuterRef, Count, Case, When, Value, IntegerField
        from .models_rbac import RoleAssignment
        from .models_workforce import EmployeeProfile
        from .models_memberships import Membership

        # Fast direct staff filter: include staff and trainers while strictly excluding customer members and leads
        qs = qs.exclude(user_type__in=['MEMBER', 'LEAD']).select_related(
            'organization', 'home_branch', 'home_branch__location', 'profile'
        )

        branch_param = self.request.query_params.get('branch') or self.request.query_params.get('location')
        if branch_param and branch_param != 'all':
            from .models_users import UserBranch
            try:
                import uuid
                branch_uuid = uuid.UUID(str(branch_param))
                has_branch_role = RoleAssignment.objects.using(db).filter(
                    user=OuterRef('pk'), branch_id=branch_uuid, is_active=True
                )
                has_user_branch = UserBranch.objects.using(db).filter(
                    user=OuterRef('pk'), branch_id=branch_uuid, is_active=True
                )
                qs = qs.filter(Q(home_branch_id=branch_uuid) | Exists(has_branch_role) | Exists(has_user_branch))
            except (ValueError, TypeError, AttributeError):
                has_branch_role = RoleAssignment.objects.using(db).filter(
                    user=OuterRef('pk'), branch__name__iexact=str(branch_param), is_active=True
                )
                has_user_branch = UserBranch.objects.using(db).filter(
                    user=OuterRef('pk'), branch__name__iexact=str(branch_param), is_active=True
                )
                qs = qs.filter(Q(home_branch__name__iexact=str(branch_param)) | Exists(has_branch_role) | Exists(has_user_branch))

        # Compute KPI summary on the branch-scoped staff queryset before search/role/status filters
        if self.action == 'list' and getattr(self, 'paginator', None) is not None:
            agg = qs.aggregate(
                total_count=Count('id'),
                active_count=Count('id', filter=Q(status__iexact='ACTIVE')),
                invited_count=Count('id', filter=Q(status__iexact='INVITED')),
                inactive_count=Count('id', filter=~Q(status__iexact='ACTIVE') & ~Q(status__iexact='INVITED')),
            )
            self.paginator._staff_summary = agg

        role_param = self.request.query_params.get('role')
        if role_param and role_param != 'all':
            role_str = str(role_param).strip()
            if role_str.upper() in ('STAFF', 'STAFF MEMBER', 'GENERAL STAFF', 'UNASSIGNED'):
                from .models_rbac import RoleAssignment
                has_specialized_role = RoleAssignment.objects.using(db).filter(
                    user=OuterRef('pk'),
                    is_active=True,
                ).exclude(role__code__iexact='STAFF').exclude(role__name__iexact='STAFF')
                has_staff_role = RoleAssignment.objects.using(db).filter(
                    Q(role__name__iexact='STAFF') | Q(role__code__iexact='STAFF'),
                    user=OuterRef('pk'),
                    is_active=True,
                )
                qs = qs.filter(Exists(has_staff_role) | ~Exists(has_specialized_role))
            else:
                has_matching_role = RoleAssignment.objects.using(db).filter(
                    Q(role__name__iexact=role_str) | Q(role__code__iexact=role_str) | Q(role__id__iexact=role_str),
                    user=OuterRef('pk'),
                    is_active=True,
                )
                qs = qs.filter(Exists(has_matching_role))

        dept_param = self.request.query_params.get('department')
        if dept_param and dept_param != 'all':
            from .models_users import UserDepartment
            dept_str = str(dept_param).strip()
            has_matching_dept = UserDepartment.objects.using(db).filter(
                Q(department__name__iexact=dept_str) | Q(department__code__iexact=dept_str) | Q(department__id__iexact=dept_str),
                user=OuterRef('pk'),
                status='ACTIVE',
            )
            qs = qs.filter(Exists(has_matching_dept))

        status_param = self.request.query_params.get('status')
        if status_param and status_param.lower() != 'all':
            st_upper = status_param.strip().upper()
            if st_upper in ('DEACTIVATED', 'INACTIVE'):
                qs = qs.filter(Q(status__iexact='DEACTIVATED') | Q(status__iexact='INACTIVE') | Q(is_login_allowed=False))
            else:
                qs = qs.filter(status__iexact=st_upper)

        search_param = (self.request.query_params.get('search') or '').strip()
        if search_param:
            import re
            from django.db.models.functions import Concat
            from .models_rbac import RoleAssignment

            qs = qs.annotate(
                full_name_lookup=Concat('first_name', Value(' '), 'last_name')
            )

            has_role_match = RoleAssignment.objects.using(db).filter(
                Q(role__name__icontains=search_param) | Q(role__code__icontains=search_param),
                user=OuterRef('pk'),
                is_active=True,
            )

            is_staff_search = 'staff' in search_param.lower()
            if is_staff_search:
                has_specialized_role = RoleAssignment.objects.using(db).filter(
                    user=OuterRef('pk'),
                    is_active=True,
                ).exclude(role__code__iexact='STAFF').exclude(role__name__iexact='STAFF')
                staff_fallback_q = ~Exists(has_specialized_role)
            else:
                staff_fallback_q = Q()

            cleaned_digits = re.sub(r'\D', '', search_param)
            if len(cleaned_digits) >= 4:
                phone_raw_q = Q(phone__icontains=cleaned_digits)
                if cleaned_digits.startswith('91') and len(cleaned_digits) >= 5:
                    phone_raw_q |= Q(phone__icontains=cleaned_digits[2:])
                qs = qs.filter(
                    phone_raw_q |
                    Q(first_name__icontains=search_param) |
                    Q(last_name__icontains=search_param) |
                    Q(full_name_lookup__icontains=search_param) |
                    Q(email__icontains=search_param) |
                    Q(username__icontains=search_param) |
                    Exists(has_role_match) |
                    staff_fallback_q
                )
            else:
                for token in search_param.split():
                    token_clean = token.strip()
                    if not token_clean:
                        continue
                    qs = qs.filter(
                        Q(first_name__icontains=token_clean) |
                        Q(last_name__icontains=token_clean) |
                        Q(full_name_lookup__icontains=token_clean) |
                        Q(email__icontains=token_clean) |
                        Q(username__icontains=token_clean) |
                        Q(phone__icontains=token_clean) |
                        Exists(has_role_match) |
                        staff_fallback_q
                    )

        qs = qs.annotate(
            status_priority=Case(
                When(status__iexact='ACTIVE', then=Value(0)),
                When(status__iexact='INVITED', then=Value(1)),
                default=Value(2),
                output_field=IntegerField(),
            )
        ).order_by('status_priority', 'first_name', 'last_name', '-created_at')

        return qs

    def get_serializer_class(self):
        if self.action == 'create':
            return TenantUserCreateSerializer
        return TenantUserSerializer

    def perform_update(self, serializer):
        with transaction.atomic(using=self.get_db()):
            instance = serializer.instance
            db = self.get_db()
            data = self.request.data
            from .models_rbac import Role, RoleAssignment
            from .models_users import UserDepartment, Department, UserBranch
            from .models_org import Branch

            from rest_framework.exceptions import ValidationError
            role_id = data.get('role_id') or data.get('role')
            role_obj = None
            if role_id:
                try:
                    role_obj = Role.objects.using(db).filter(id=uuid.UUID(str(role_id))).first()
                except (ValueError, TypeError, AttributeError):
                    role_obj = Role.objects.using(db).filter(code=str(role_id)).first()
                if role_obj is None:
                    raise ValidationError({'role_id': 'Select a valid role.'})

            if role_obj and role_obj.organization_id and instance.organization_id != role_obj.organization_id:
                instance.organization = role_obj.organization
                instance.save(using=db, update_fields=['organization'])

            branch_access = data.get('branch_access')
            resolved_access = []
            if branch_access is not None:
                if not role_obj or role_obj.scope != 'BRANCH' or not role_obj.is_active:
                    raise ValidationError({'branch_access': 'Select an active branch-scoped role.'})
                if not isinstance(branch_access, list):
                    raise ValidationError({'branch_access': 'Expected a list of branch access entries.'})
                seen = set()
                for entry in branch_access:
                    if not isinstance(entry, dict) or type(entry.get('enabled')) is not bool:
                        raise ValidationError({'branch_access': 'Each entry requires branch_id and enabled (true/false).'})
                    try:
                        branch_pk = uuid.UUID(str(entry.get('branch_id')))
                    except (ValueError, TypeError, AttributeError):
                        raise ValidationError({'branch_access': 'Invalid branch ID.'})
                    branch_obj = Branch.objects.using(db).filter(pk=branch_pk).first()
                    if not branch_obj or branch_pk in seen:
                        raise ValidationError({'branch_access': 'Branch is missing or repeated.'})
                    if entry['enabled'] and branch_obj.status != 'ACTIVE':
                        raise ValidationError({'branch_access': 'Cannot enable access to an inactive branch.'})
                    self.validate_branch_scope(branch_pk)
                    seen.add(branch_pk)
                    resolved_access.append((branch_obj, entry['enabled']))

            branch_id = data.get('home_branch') or data.get('primary_branch_id') or data.get('branch_id') or data.get('branch')
            br_obj = None
            if branch_id and str(branch_id).lower() not in ('all', 'none', 'null', ''):
                try:
                    br_obj = Branch.objects.using(db).filter(id=uuid.UUID(str(branch_id))).first()
                except (ValueError, TypeError, AttributeError):
                    br_obj = Branch.objects.using(db).filter(name__iexact=str(branch_id)).first()
                if br_obj is None:
                    raise ValidationError({'branch_id': 'Select a valid branch.'})
                self.validate_branch_scope(br_obj.id)
            old_branch_id = instance.home_branch_id
            old_username = instance.username
            super().perform_update(serializer)

            instance.refresh_from_db(using=db)
            if instance.username != old_username:
                from .services_reliability import record_business_audit
                record_business_audit(
                    organization=instance.organization,
                    actor_user=self.request.user if hasattr(self.request, 'user') and self.request.user.is_authenticated else None,
                    module='core',
                    action_code='TENANT_USER_USERNAME_UPDATED',
                    entity_type='TenantUser',
                    entity_id=instance.id,
                    event_description=f"Username updated from '{old_username}' to '{instance.username}' for {instance.email}",
                    before_data={'username': old_username},
                    after_data={'username': instance.username},
                    db_alias=db,
                )

                try:
                    from apps.master.services_auth_directory import sync_tenant_user_identity
                    tenant_id = self.get_tenant_id()
                    sync_tenant_user_identity(instance, tenant_id=tenant_id, db=db)
                except Exception as sync_e:
                    logger.warning("Failed to sync updated username for %s: %s", instance.email, sync_e)

            clear_home = (
                data.get('clear_home_branch') is True
                or ('home_branch' in data and not data.get('home_branch'))
                or ('primary_branch_id' in data and not data.get('primary_branch_id'))
                or (str(branch_id).lower() in ('all', 'none', 'null', ''))
            )
            if br_obj:
                instance.home_branch = br_obj
                instance.save(using=db, update_fields=['home_branch'])
                UserBranch.objects.using(db).filter(user=instance, scope_type='HOME').exclude(branch=br_obj).update(status='INACTIVE', is_active=False, is_primary=False)
                UserBranch.objects.using(db).update_or_create(
                    user=instance, branch=br_obj, scope_type='HOME',
                    defaults={'is_primary': True, 'relationship_type': 'PRIMARY', 'status': 'ACTIVE', 'is_active': True}
                )
                if not role_obj:
                    # Move home-branch access; retain separately assigned additional branches.
                    RoleAssignment.objects.using(db).filter(
                        user=instance, is_active=True, role__scope='BRANCH', branch_id=old_branch_id,
                    ).update(branch=br_obj, scope_type='BRANCH')
            elif clear_home and ('home_branch' in data or 'primary_branch_id' in data or 'clear_home_branch' in data):
                instance.home_branch = None
                instance.save(using=db, update_fields=['home_branch'])
                UserBranch.objects.using(db).filter(user=instance, scope_type='HOME').update(status='INACTIVE', is_active=False, is_primary=False)

            existing_role = role_obj and RoleAssignment.objects.using(db).filter(user=instance, role=role_obj, is_active=True).exists()
            if role_obj and branch_access is None and (br_obj or not existing_role or clear_home):
                RoleAssignment.objects.using(db).filter(user=instance, is_active=True).update(is_active=False, status='INACTIVE')
                assigned_branch = instance.home_branch if role_obj.scope == 'BRANCH' else None
                ra = RoleAssignment.objects.using(db).filter(
                    organization=instance.organization, user=instance, role=role_obj, branch=assigned_branch,
                ).first()
                if ra:
                    ra.status = 'ACTIVE'
                    ra.is_active = True
                    ra.scope_type = 'BRANCH' if assigned_branch else 'ORGANIZATION'
                    ra.save(using=db, update_fields=['status', 'is_active', 'scope_type', 'updated_at'])
                else:
                    RoleAssignment.objects.using(db).create(
                        organization=instance.organization, user=instance, role=role_obj,
                        branch=assigned_branch,
                        scope_type='BRANCH' if assigned_branch else 'ORGANIZATION',
                        status='ACTIVE', is_active=True,
                    )

            if branch_access is not None:
                for branch_obj, enabled in resolved_access:
                    assignments = RoleAssignment.objects.using(db).filter(
                        user=instance, role=role_obj, branch=branch_obj,
                    )
                    assignment = assignments.order_by('-created_at').first()
                    assignments.update(is_active=False, status='INACTIVE')
                    if assignment is None:
                        assignment = RoleAssignment(organization=instance.organization,
                                                    user=instance, role=role_obj, branch=branch_obj)
                    assignment.is_active = enabled
                    assignment.status = 'ACTIVE' if enabled else 'INACTIVE'
                    assignment.scope_type = 'BRANCH'
                    assignment.save(using=db)

                    is_pri = (branch_obj == br_obj or branch_obj.id == instance.home_branch_id) if enabled else False
                    if enabled:
                        UserBranch.objects.using(db).update_or_create(
                            user=instance,
                            branch=branch_obj,
                            defaults={
                                'is_primary': is_pri,
                                'scope_type': 'HOME' if is_pri else 'ADDITIONAL',
                                'relationship_type': 'PRIMARY' if is_pri else 'SECONDARY',
                                'status': 'ACTIVE',
                                'is_active': True,
                            }
                        )
                    else:
                        UserBranch.objects.using(db).filter(user=instance, branch=branch_obj).update(
                            status='INACTIVE', is_active=False, is_primary=False
                        )

            # Update department if provided
            dept_id = data.get('department_id') or data.get('department')
            if dept_id:
                dept_obj = None
                try:
                    dept_obj = Department.objects.using(db).filter(id=dept_id).first()
                except Exception:
                    dept_obj = Department.objects.using(db).filter(code=dept_id).first()
                if dept_obj:
                    UserDepartment.objects.using(db).filter(user=instance).exclude(department=dept_obj).update(status='INACTIVE', is_primary=False)
                    UserDepartment.objects.using(db).update_or_create(
                        user=instance,
                        department=dept_obj,
                        defaults={
                            'is_primary': True,
                            'status': 'ACTIVE'
                        }
                    )


    def perform_destroy(self, instance):
        """
        Lifecycle Deactivation instead of Physical Hard Delete.
        Preserves user row, UUID, historical audit logs, role assignments, bookings, and ledger entries.
        Revokes active sessions immediately.
        """
        db = self.get_db()
        from django.utils import timezone
        from apps.authentication.security import revoke_all_user_sessions
        from .audit import emit_audit_event, snapshot_model_state

        actor = self.request.user if hasattr(self.request, 'user') else None
        before_state = snapshot_model_state(instance)

        with transaction.atomic(using=db):
            instance.status = 'DEACTIVATED'
            instance.is_login_allowed = False
            instance.deactivated_at = timezone.now()
            if actor and hasattr(actor, 'id') and getattr(actor, '_auth_type', None) == 'tenant':
                try:
                    actor_obj = TenantUser.objects.using(db).filter(id=actor.id).first()
                    instance.deactivated_by = actor_obj
                except Exception:
                    pass
            instance.deactivation_reason = self.request.data.get('reason') or 'Deactivated via user management'
            instance.save(using=db, update_fields=[
                'status', 'is_login_allowed', 'deactivated_at', 'deactivated_by', 'deactivation_reason', 'updated_at'
            ])

            # Deactivate workforce trainer profiles and future work schedules
            try:
                from .models_workforce import TrainerProfile, EmployeeProfile, EmployeeWorkSchedule
                TrainerProfile.objects.using(db).filter(
                    employee_profile__user_profile__user=instance
                ).update(trainer_status='INACTIVE')
                EmployeeProfile.objects.using(db).filter(
                    user_profile__user=instance
                ).update(employment_status='TERMINATED')
                EmployeeWorkSchedule.objects.using(db).filter(
                    employee_profile__user_profile__user=instance
                ).update(status='INACTIVE')
            except Exception as w_err:
                logger.warning("Failed to deactivate trainer profile for user %s: %s", instance.id, w_err)

            # Revoke all active sessions and blacklist tokens
            try:
                revoke_all_user_sessions(
                    user_id=str(instance.id),
                    user_type='tenant',
                    actor_email=actor.email if (actor and hasattr(actor, 'email')) else None,
                    client_ip=self.request.META.get('REMOTE_ADDR'),
                    db_alias=db,
                )
            except Exception as e:
                logger.warning("Failed to revoke sessions for deactivated user %s: %s", instance.id, e)

            after_state = snapshot_model_state(instance)
            emit_audit_event(
                action='DEACTIVATE',
                resource_type='TenantUser',
                resource_id=str(instance.pk),
                request=self.request,
                instance=instance,
                before_state=before_state,
                after_state=after_state,
                db_alias=db,
                description=f"User {instance.email} deactivated (lifecycle preserved)."
            )

    @action(detail=True, methods=['post'], url_path='deactivate')
    def deactivate(self, request, pk=None):
        """Explicit POST action for lifecycle user deactivation."""
        user = self.get_object()
        self.perform_destroy(user)
        serializer = self.get_serializer(user)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='bulk-deactivate')
    def bulk_deactivate(self, request):
        """
        Bulk lifecycle deactivation for multiple staff accounts.
        Preserves user rows, marks status='DEACTIVATED', sets is_login_allowed=False,
        and revokes active sessions and tokens immediately.
        """
        db = self.get_db()
        from django.utils import timezone
        from apps.authentication.security import revoke_all_user_sessions
        from .audit import emit_audit_event, snapshot_model_state

        select_all = bool(request.data.get('select_all'))
        user_ids = request.data.get('user_ids') or request.data.get('ids') or []
        if not select_all and (not user_ids or not isinstance(user_ids, list)):
            return Response(
                {'error': 'A list of user_ids or select_all=true is required.', 'detail': 'A list of user_ids or select_all=true is required.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        reason = request.data.get('reason') or 'Bulk deactivated via staff management'
        actor = request.user if hasattr(request, 'user') else None
        actor_obj = None
        if actor and hasattr(actor, 'id') and getattr(actor, '_auth_type', None) == 'tenant':
            try:
                actor_obj = TenantUser.objects.using(db).filter(id=actor.id).first()
            except Exception:
                pass

        now = timezone.now()
        client_ip = request.META.get('REMOTE_ADDR')
        actor_email = actor.email if (actor and hasattr(actor, 'email')) else None

        deactivated_count = 0
        skipped_root = 0
        processed_ids = []

        # Filter users within organization and scope
        exclude_ids = {'USR-ADMIN'}
        if actor_obj and hasattr(actor_obj, 'id'):
            exclude_ids.add(str(actor_obj.id))

        if select_all:
            users_to_deactivate = list(
                TenantUser.objects.using(db).filter(user_type='STAFF').exclude(
                    id__in=exclude_ids
                ).exclude(status='DEACTIVATED')
            )
        else:
            users_to_deactivate = list(
                TenantUser.objects.using(db).filter(id__in=user_ids)
            )

        with transaction.atomic(using=db):
            for u in users_to_deactivate:
                # Protect root system account and the active authenticated administrator from self-deactivation
                if str(u.id) in exclude_ids:
                    skipped_root += 1
                    continue

                before_state = snapshot_model_state(u)
                u.status = 'DEACTIVATED'
                u.is_login_allowed = False
                u.deactivated_at = now
                if actor_obj:
                    u.deactivated_by = actor_obj
                u.deactivation_reason = reason
                u.save(using=db, update_fields=[
                    'status', 'is_login_allowed', 'deactivated_at', 'deactivated_by', 'deactivation_reason', 'updated_at'
                ])

                # Deactivate workforce trainer profiles and future work schedules
                try:
                    from .models_workforce import TrainerProfile, EmployeeProfile, EmployeeWorkSchedule
                    TrainerProfile.objects.using(db).filter(
                        employee_profile__user_profile__user=u
                    ).update(trainer_status='INACTIVE')
                    EmployeeProfile.objects.using(db).filter(
                        user_profile__user=u
                    ).update(employment_status='TERMINATED')
                    EmployeeWorkSchedule.objects.using(db).filter(
                        employee_profile__user_profile__user=u
                    ).update(status='INACTIVE')
                except Exception as w_err:
                    logger.warning("Failed to deactivate trainer profile for user %s: %s", u.id, w_err)

                # Revoke active sessions immediately
                try:
                    revoke_all_user_sessions(
                        user_id=str(u.id),
                        user_type='tenant',
                        actor_email=actor_email,
                        client_ip=client_ip,
                        db_alias=db,
                    )
                except Exception as rev_err:
                    logger.warning("Failed to revoke session for user %s during bulk deactivation: %s", u.id, rev_err)

                after_state = snapshot_model_state(u)
                emit_audit_event(
                    action='DEACTIVATE',
                    resource_type='TenantUser',
                    resource_id=str(u.pk),
                    request=request,
                    instance=u,
                    before_state=before_state,
                    after_state=after_state,
                    db_alias=db,
                    description=f"User {u.email} bulk deactivated (lifecycle preserved)."
                )

                deactivated_count += 1
                processed_ids.append(str(u.id))

        return Response({
            'success': True,
            'deactivated_count': deactivated_count,
            'skipped_count': skipped_root,
            'processed_ids': processed_ids,
            'message': f"Successfully deactivated {deactivated_count} staff account(s)."
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='reactivate')
    def reactivate(self, request, pk=None):
        """Lifecycle user reactivation reusing the SAME TenantUser UUID."""
        user = self.get_object()
        db = self.get_db()
        from django.utils import timezone
        from apps.master.quota import QuotaChecker, QuotaExceededError
        from .audit import emit_audit_event, snapshot_model_state

        tenant_id = self.get_tenant_id()
        # Assert user quota before reactivating
        try:
            QuotaChecker.assert_quota_available(
                tenant_id=tenant_id,
                metric_code='ACTIVE_USERS',
                db_alias=db,
                requested_increment=1,
            )
        except QuotaExceededError as qe:
            return Response(
                {
                    'detail': f"Active user quota exceeded ({qe.current_usage}/{qe.limit_value}). Upgrade your plan to add more staff.",
                    'code': 'QUOTA_EXCEEDED',
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        before_state = snapshot_model_state(user)
        with transaction.atomic(using=db):
            user.status = 'ACTIVE'
            user.is_login_allowed = True
            user.activated_at = timezone.now()
            user.deactivated_at = None
            user.deactivated_by = None
            user.deactivation_reason = None
            user.save(using=db, update_fields=[
                'status', 'is_login_allowed', 'activated_at', 'deactivated_at', 'deactivated_by', 'deactivation_reason', 'updated_at'
            ])

            try:
                from .models_workforce import TrainerProfile, EmployeeProfile
                TrainerProfile.objects.using(db).filter(
                    employee_profile__user_profile__user=user
                ).update(trainer_status='ACTIVE')
                EmployeeProfile.objects.using(db).filter(
                    user_profile__user=user
                ).update(employment_status='ACTIVE')
            except Exception:
                pass

            after_state = snapshot_model_state(user)
            emit_audit_event(
                action='REACTIVATE',
                resource_type='TenantUser',
                resource_id=str(user.pk),
                request=request,
                instance=user,
                before_state=before_state,
                after_state=after_state,
                db_alias=db,
                description=f"User {user.email} reactivated."
            )

        serializer = self.get_serializer(user)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='toggle-active')
    def toggle_active(self, request, pk=None):
        """Toggle user active / deactivated status."""
        user = self.get_object()
        if user.status == 'ACTIVE' or user.is_login_allowed:
            return self.deactivate(request, pk)
        else:
            return self.reactivate(request, pk)

    @action(detail=True, methods=['post'], url_path='reset-password')
    def reset_password(self, request, pk=None):
        """Administrative password reset for a tenant user."""
        user = self.get_object()
        db = self.get_db()

        # Admin-account protection: a non-admin staff user (e.g. HR) must not be able to
        # reset the password of an account that holds an administrator role.
        from .security_utils import get_user_role_codes
        from .models_rbac import RoleAssignment
        _ADMIN_CODES = {'ORG_ADMIN', 'SUPER_ADMIN', 'TENANT_ADMIN'}
        _actor_roles = {str(r).upper() for r in get_user_role_codes(request)}
        _target_roles = {
            str(c).upper() for c in RoleAssignment.objects.using(db)
            .filter(user=user, is_active=True).values_list('role__code', flat=True)
        }
        if (_target_roles & _ADMIN_CODES) and not (_actor_roles & _ADMIN_CODES) and not getattr(request.user, 'is_superuser', False):
            return Response(
                {'error': "You do not have permission to reset an administrator's password.",
                 'detail': "You do not have permission to reset an administrator's password."},
                status=status.HTTP_403_FORBIDDEN,
            )

        new_password = request.data.get('password') or request.data.get('new_password')
        if not new_password:
            return Response({'error': 'Password is required.', 'detail': 'Password is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if len(new_password) < 8:
            return Response({'error': 'Password must be at least 8 characters long.', 'detail': 'Password must be at least 8 characters long.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic(using=db):
            user.set_password(new_password)
            user.save(using=db, update_fields=['password_hash', 'updated_at'])

            from apps.master.services_auth_directory import sync_tenant_user_identity
            tenant_id = self.get_tenant_id()
            sync_tenant_user_identity(user, tenant_id=tenant_id, db=db)

            from apps.authentication.security import reset_login_lockout
            reset_login_lockout(request, user.email, tenant_id=str(tenant_id) if tenant_id else None)

            from .audit import emit_audit_event
            emit_audit_event(
                action='UPDATE',
                resource_type='TenantUser',
                resource_id=str(user.pk),
                request=request,
                instance=user,
                db_alias=db,
                description=f"Administrative password reset for {user.email}."
            )

        return Response({'message': f'Password for {user.email} has been successfully reset.'}, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='resend-invite')
    def resend_invite_dash(self, request, pk=None):
        return self.resend_invite(request, pk)

    @action(detail=True, methods=['post'], url_path='resend_invite')
    def resend_invite(self, request, pk=None):
        """Generate and dispatch an activation invite link for a tenant user."""
        from django.conf import settings
        import os
        from urllib.parse import urlparse
        from apps.master.models_tenant import Tenant
        from django.core.signing import TimestampSigner

        user = self.get_object()
        db = self.get_db()

        default_frontend = (getattr(settings, 'FRONTEND_URL', None) or os.getenv('FRONTEND_URL', '') or ('http://localhost:5173' if settings.DEBUG else 'https://crm.sweatfitwellness.com')).rstrip('/')
        origin = (request.META.get('HTTP_ORIGIN') or request.META.get('HTTP_REFERER') or default_frontend).rstrip('/')
        parsed_origin = urlparse(origin)
        clean_origin = f"{parsed_origin.scheme}://{parsed_origin.netloc}" if parsed_origin.netloc else default_frontend

        # Authoritatively resolve tenant object: first by user._tenant_id, then request.auth tid, then slug
        tenant_obj = None
        tenant_id = getattr(request.user, '_tenant_id', None)
        if not tenant_id and hasattr(request, 'auth') and hasattr(request.auth, 'get'):
            tenant_id = request.auth.get('tid')
        if tenant_id:
            tenant_obj = Tenant.objects.using('default').filter(id=tenant_id).first()

        tenant_slug = getattr(request, 'tenant_slug', None)
        if not tenant_obj and tenant_slug:
            tenant_obj = Tenant.objects.using('default').filter(slug=tenant_slug).first()

        if not tenant_obj:
            tenant_obj = Tenant.objects.using('default').filter(slug='sweat', status='ACTIVE').first()
            if not tenant_obj and 'test' in sys.argv:
                tenant_obj = Tenant.objects.using('default').filter(status='ACTIVE').first()

        if not tenant_obj:
            return Response({'error': 'Tenant not found.'}, status=status.HTTP_404_NOT_FOUND)

        tenant_slug = tenant_obj.slug

        # Build a signed token: TENANT:<tenant_id>:<user_id>, expires in 72 hours
        signer = TimestampSigner(salt='staff-invite-salt')
        token = signer.sign(f"TENANT:{tenant_obj.id}:{user.pk}")

        # Point to /activate — NOT /login
        import urllib.parse
        invite_link = f"{clean_origin}/activate?token={urllib.parse.quote(token, safe='')}&tenant={tenant_slug}"

        from .audit import emit_audit_event
        emit_audit_event(
            action='UPDATE',
            resource_type='TenantUser',
            resource_id=str(user.pk),
            request=request,
            instance=user,
            db_alias=db,
            description=f"Invitation and activation link dispatched for {user.email}."
        )

        return Response({
            'message': f"Invitation link successfully generated for {user.email}",
            'invite_link': invite_link,
            'email': user.email,
            'status': user.status
        }, status=status.HTTP_200_OK)



class RoleViewSet(TenantDBMixin, viewsets.ModelViewSet):
    """
    Role management. System roles (e.g. ORG_ADMIN) are strictly protected against
    deletion or immutable field modification.
    Authorized via centralized RBAC engine against 'core.roles.*'.
    """
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'roles'
    permission_prefix = 'core.roles'
    action_permission_map = {
        'update_permissions': 'core.roles.edit',
        'matrix': 'core.roles.view',
    }
    serializer_class = RoleSerializer
    queryset = Role.objects.all()

    def get_queryset(self):
        db = self.get_db()
        org = _get_request_org(self.request, db)
        from .models_rbac import Role
        qs = Role.objects.using(db).all()
        if org:
            qs = qs.filter(organization=org)
        include_inactive = self.request.query_params.get('include_inactive')
        if include_inactive in ('true', '1'):
            return qs
        return qs.filter(is_active=True)

    def perform_create(self, serializer):
        db = self.get_db()
        from .models_org import Organization
        from .models_rbac import RolePermissionSet
        org = Organization.objects.using(db).first()
        serializer.validated_data['organization'] = org
        super().perform_create(serializer)
        role = serializer.instance
        # Ensure default RolePermissionSet exists for the role
        RolePermissionSet.objects.using(db).get_or_create(
            role=role,
            defaults={
                'name': f"{role.name} Permissions",
                'organization': org,
                'status': 'ACTIVE',
            }
        )

    def perform_update(self, serializer):
        instance = serializer.instance
        old_scope = instance.scope
        if instance.is_system:
            data = self.request.data
            if 'code' in data and data['code'] != instance.code:
                raise PermissionDenied('System role code is immutable.')
            # Safeguard root Organization Administrator from being downgraded to branch scope
            if instance.code == 'ORG_ADMIN' and data.get('scope') and data.get('scope') not in ('ORG', 'ORGANIZATION'):
                raise PermissionDenied('Organization Administrator role must retain organization-wide scope.')
            if 'is_system' in data and not data['is_system']:
                raise PermissionDenied('System role flag is immutable.')
            if 'is_active' in data and not data['is_active']:
                raise PermissionDenied('System roles cannot be deactivated.')
        super().perform_update(serializer)

        # Sync active RoleAssignments if scope changed
        new_scope = serializer.instance.scope
        if old_scope != new_scope:
            db = self.get_db()
            from .models_rbac import RoleAssignment
            new_scope_type = 'ORGANIZATION' if new_scope in ('ORG', 'ORGANIZATION') else 'BRANCH'
            RoleAssignment.objects.using(db).filter(role=serializer.instance, is_active=True).update(scope_type=new_scope_type)

    def perform_destroy(self, instance):
        if instance.is_system:
            raise PermissionDenied('System roles cannot be deleted.')
        db = self.get_db()
        from .models_rbac import RoleAssignment
        if RoleAssignment.objects.using(db).filter(role=instance, is_active=True).exists():
            raise PermissionDenied('Cannot delete role with active user assignments. Deactivate the role instead.')
        # Perform soft-delete by deactivating to preserve audit history
        instance.is_active = False
        instance.save(using=db)

    @action(detail=True, methods=['post', 'put'], url_path='update-permissions')
    def update_permissions(self, request, pk=None):
        """
        Atomic update of role's permissions and module/submodule access.
        Enforces core.roles.edit or core.permissions.manage.
        """
        role = self.get_object()
        db = self.get_db()
        # System roles (e.g. FRONT_DESK, TRAINER, MEMBER) can have their permissions customized by Org Admin.

        from .models_rbac import (
            RolePermissionSet, RolePermissionSetItem, Permission,
            RoleModuleAccess, RoleSubmoduleAccess, ModuleCatalog, SubmoduleCatalog
        )
        from .models_org import Organization
        from django.db import transaction

        org = role.organization or Organization.objects.using(db).first()
        permission_set, _ = RolePermissionSet.objects.using(db).get_or_create(
            role=role,
            defaults={
                'name': f"{role.name} Permissions",
                'organization': org,
                'status': 'ACTIVE',
            }
        )

        permissions_data = request.data.get('permissions', [])
        module_access_data = request.data.get('module_access', [])
        submodule_access_data = request.data.get('submodule_access', [])

        tenant_id = self.get_tenant_id()
        from apps.master.models_saas import TenantModule
        entitled_module_codes = set(
            TenantModule.objects.using('default').filter(
                tenant_id=tenant_id,
                is_enabled=True,
                status='ENABLED'
            ).values_list('module__code', flat=True)
        )
        # Always allow core module
        entitled_module_codes.add('core')
        # Supplement from tenant's own ModuleCatalog so catalog grants match tenant capabilities
        tenant_mods = set(
            ModuleCatalog.objects.using(db).filter(is_enabled=True).values_list('module_code', flat=True)
        )
        entitled_module_codes.update(tenant_mods)
        entitled_module_codes = {c.lower() for c in entitled_module_codes if c}

        try:
            with transaction.atomic(using=db):
                # 1. Update module access if provided
                for item in module_access_data:
                    m_code = item.get('module_code')
                    if not m_code or m_code.lower() not in entitled_module_codes:
                        raise ValueError(f"Module code '{m_code}' is not entitled for this tenant subscription.")
                    can_access = bool(item.get('is_allowed', item.get('can_access', True)))
                    mod_obj = ModuleCatalog.objects.using(db).filter(module_code=m_code, is_enabled=True).first()
                    if not mod_obj:
                        raise ValueError(f"Module code '{m_code}' not found or not enabled in catalog.")
                    RoleModuleAccess.objects.using(db).update_or_create(
                        role=role,
                        module=mod_obj,
                        defaults={'permission_set': permission_set, 'can_access': can_access, 'is_visible': can_access}
                    )

                # 2. Update submodule access if provided
                for item in submodule_access_data:
                    sm_code = item.get('submodule_code')
                    m_code = item.get('module_code')
                    if m_code and m_code.lower() not in entitled_module_codes:
                        raise ValueError(f"Module code '{m_code}' for submodule '{sm_code}' is not entitled for this tenant subscription.")
                    can_access = bool(item.get('is_allowed', item.get('can_access', True)))
                    sm_filter = {'submodule_code': sm_code, 'module__is_enabled': True}
                    if m_code:
                        sm_filter['module__module_code'] = m_code
                    sm_obj = SubmoduleCatalog.objects.using(db).filter(**sm_filter).first()
                    if not sm_obj:
                        raise ValueError(f"Submodule code '{sm_code}' not found or module not enabled.")
                    if sm_obj.module.module_code.lower() not in entitled_module_codes:
                        raise ValueError(f"Module code '{sm_obj.module.module_code}' for submodule '{sm_code}' is not entitled for this tenant subscription.")
                    RoleSubmoduleAccess.objects.using(db).update_or_create(
                        role=role,
                        submodule=sm_obj,
                        defaults={'permission_set': permission_set, 'can_access': can_access, 'is_visible': can_access}
                    )

                # 3. Update permissions
                for item in permissions_data:
                    if isinstance(item, (str, uuid.UUID)):
                        p_id = str(item)
                        p_code = None
                        granted = True
                    elif isinstance(item, dict):
                        p_id = item.get('permission_id') or item.get('id')
                        p_code = item.get('permission_code') or item.get('code')
                        granted = bool(item.get('granted', item.get('is_granted', True)))
                    else:
                        continue
                    perm_obj = None
                    if p_id:
                        perm_obj = Permission.objects.using(db).filter(id=p_id, module__is_enabled=True).first()
                    elif p_code:
                        perm_obj = Permission.objects.using(db).filter(permission_code=p_code, module__is_enabled=True).first()
                    
                    if not perm_obj:
                        raise ValueError(f"Permission '{p_id or p_code}' not found or module not enabled.")

                    # Authoritative Master TenantModule check
                    perm_mod_code = perm_obj.module.module_code if perm_obj.module else ''
                    if perm_mod_code.lower() not in entitled_module_codes:
                        raise ValueError(f"Permission '{p_id or p_code}' belongs to unentitled module '{perm_mod_code}' (module is not entitled for this tenant subscription).")

                    # Also ensure the corresponding module and submodule are enabled for this role
                    if granted:
                        RoleModuleAccess.objects.using(db).update_or_create(
                            role=role,
                            module=perm_obj.module,
                            defaults={'permission_set': permission_set, 'can_access': True, 'is_visible': True}
                        )
                        if perm_obj.submodule:
                            RoleSubmoduleAccess.objects.using(db).update_or_create(
                                role=role,
                                submodule=perm_obj.submodule,
                                defaults={'permission_set': permission_set, 'can_access': True, 'is_visible': True}
                            )

                    RolePermissionSetItem.objects.using(db).update_or_create(
                        permission_set=permission_set,
                        permission=perm_obj,
                        defaults={'granted': granted}
                    )

            # Audit logging for permissions matrix update
            try:
                from .audit_engine import UnifiedAuditEngine
                actor_user = getattr(request, 'user', None)
                UnifiedAuditEngine.record_activity(
                    action_code='ACCESS_CONTROL.PERMISSIONS_UPDATED',
                    action_category='ACCESS_CONTROL',
                    action_verb='UPDATED',
                    module='ACCESS_CONTROL',
                    submodule='ROLES',
                    entity_type='Role',
                    entity_id=str(role.id),
                    entity_name=role.name,
                    actor_user=actor_user if isinstance(actor_user, TenantUser) else None,
                    actor_type='ADMIN',
                    request=request,
                    organization=org,
                    reason='Admin updated role permission matrix',
                    event_description=f"Role permission matrix updated for '{role.name}'. Updated {len(permissions_data)} permissions, {len(module_access_data)} modules, {len(submodule_access_data)} submodules.",
                    metadata={
                        'permissions_count': len(permissions_data),
                        'modules_count': len(module_access_data),
                        'submodules_count': len(submodule_access_data),
                    },
                    db_alias=db,
                )
            except Exception as log_err:
                logger.warning(f"Failed to record role permissions audit: {log_err}")

            # Return refreshed role data
            serializer = self.get_serializer(role)
            return Response(serializer.data, status=status.HTTP_200_OK)
        except ValueError as ve:
            return Response({'error': str(ve)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class RoleAssignmentViewSet(TenantDBMixin, viewsets.ModelViewSet):
    """
    Assign/revoke roles to users.
    Authorized via centralized RBAC engine against 'core.roles.assign' and 'core.roles.view'.
    """
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'roles'
    action_permission_map = {
        'list': 'core.roles.view',
        'retrieve': 'core.roles.view',
        'create': 'core.roles.assign',
        'update': 'core.roles.assign',
        'partial_update': 'core.roles.assign',
        'destroy': 'core.roles.assign',
    }
    audit_action_map = {
        'create': 'ASSIGN',
        'destroy': 'UNASSIGN',
        'update': 'UPDATE',
        'partial_update': 'UPDATE',
    }
    serializer_class = RoleAssignmentSerializer
    queryset = RoleAssignment.objects.all()

    def get_queryset(self):
        return super().get_queryset().filter(is_active=True)


class ModuleCatalogViewSet(TenantDBMixin, viewsets.ReadOnlyModelViewSet):
    """Tenant's enabled module catalog filtered by Master TenantModule entitlements."""
    permission_classes = [RequireActiveTenantAndOrg]
    serializer_class = ModuleCatalogSerializer
    queryset = ModuleCatalog.objects.all()

    def get_queryset(self):
        qs = super().get_queryset().filter(is_enabled=True)
        try:
            tenant_id = self.get_tenant_id()
            from apps.master.models_saas import TenantModule
            entitled_codes = set(
                TenantModule.objects.using('default').filter(
                    tenant_id=tenant_id,
                    is_enabled=True,
                    status='ENABLED'
                ).values_list('module__code', flat=True)
            )
            entitled_codes.add('core')
            codes_lower = [c.lower() for c in entitled_codes if c]
            qs = qs.filter(module_code__in=codes_lower)
        except Exception as e:
            logger.warning("Failed to filter ModuleCatalog by Master TenantModule: %s", e)
        return qs


class BranchModuleViewSet(TenantDBMixin, viewsets.ReadOnlyModelViewSet):
    """Read-only for tenants — branch-module mappings are controlled exclusively by platform team."""
    permission_classes = [RequireActiveTenantAndOrg]
    serializer_class = BranchModuleSerializer
    queryset = BranchModule.objects.all()


class RolePermissionSetViewSet(TenantDBMixin, viewsets.ModelViewSet):
    """Role permission sets management."""
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'permissions'
    action_permission_map = {
        'list': 'core.permissions.view',
        'retrieve': 'core.permissions.view',
        'matrix': 'core.permissions.manage',
        'create': 'core.permissions.manage',
        'update': 'core.permissions.manage',
        'partial_update': 'core.permissions.manage',
        'destroy': 'core.permissions.manage',
    }
    audit_action_map = {
        'create': 'CREATE',
        'update': 'UPDATE',
        'partial_update': 'UPDATE',
        'destroy': 'DELETE',
    }
    serializer_class = RolePermissionSetSerializer
    queryset = RolePermissionSet.objects.all()

    def get_queryset(self):
        return super().get_queryset().filter(is_active=True)

    @action(detail=True, methods=['post', 'put'], url_path='matrix')
    def matrix(self, request, pk=None):
        """
        Atomic update of role permission set matrix:
        - role_module_access
        - role_submodule_access
        - role_permission_set_items
        Executed inside transaction.atomic(using=db).
        Enforces core.permissions.manage.
        Fails closed on invalid codes and protects system roles.
        """
        permission_set = self.get_object()
        db = self.get_db()
        role = permission_set.role

        if role.is_system:
            return Response(
                {'error': 'System roles cannot be modified.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        module_access_data = request.data.get('module_access', [])
        submodule_access_data = request.data.get('submodule_access', [])
        permissions_data = request.data.get('permissions', [])

        tenant_id = self.get_tenant_id()
        from apps.master.models_saas import TenantModule
        entitled_module_codes = set(
            TenantModule.objects.using('default').filter(
                tenant_id=tenant_id,
                is_enabled=True,
                status='ENABLED'
            ).values_list('module__code', flat=True)
        )
        entitled_module_codes.add('core')
        entitled_module_codes = {c.lower() for c in entitled_module_codes if c}

        try:
            with transaction.atomic(using=db):
                # Capture before state snapshot
                current_modules = list(RoleModuleAccess.objects.using(db).filter(role=role).values('module__module_code', 'can_access'))
                current_submodules = list(RoleSubmoduleAccess.objects.using(db).filter(role=role).values('submodule__submodule_code', 'can_access'))
                current_perms = list(RolePermissionSetItem.objects.using(db).filter(permission_set=permission_set).values('permission__permission_code', 'granted'))
                before_state = {
                    'role_code': role.code,
                    'permission_set_id': str(permission_set.id),
                    'module_access': current_modules,
                    'submodule_access': current_submodules,
                    'permissions': current_perms,
                }

                # 1. Update module access
                for item in module_access_data:
                    m_code = item.get('module_code')
                    if not m_code or m_code.lower() not in entitled_module_codes:
                        raise ValueError(f"Module code '{m_code}' is not entitled for this tenant subscription.")
                    can_access = bool(item.get('is_allowed', item.get('can_access', True)))
                    mod_obj = ModuleCatalog.objects.using(db).filter(module_code=m_code, is_enabled=True).first()
                    if not mod_obj:
                        raise ValueError(f"Module code '{m_code}' not found or not enabled in catalog.")
                    RoleModuleAccess.objects.using(db).update_or_create(
                        role=role,
                        module=mod_obj,
                        defaults={'permission_set': permission_set, 'can_access': can_access, 'is_visible': can_access}
                    )

                # 2. Update submodule access
                for item in submodule_access_data:
                    sm_code = item.get('submodule_code')
                    m_code = item.get('module_code')
                    if m_code and m_code.lower() not in entitled_module_codes:
                        raise ValueError(f"Module code '{m_code}' for submodule '{sm_code}' is not entitled for this tenant subscription.")
                    can_access = bool(item.get('is_allowed', item.get('can_access', True)))
                    sm_filter = {'submodule_code': sm_code, 'module__is_enabled': True}
                    if m_code:
                        sm_filter['module__module_code'] = m_code
                    sm_obj = SubmoduleCatalog.objects.using(db).filter(**sm_filter).first()
                    if not sm_obj:
                        raise ValueError(f"Submodule code '{sm_code}' not found or module not enabled.")
                    if sm_obj.module.module_code.lower() not in entitled_module_codes:
                        raise ValueError(f"Module code '{sm_obj.module.module_code}' for submodule '{sm_code}' is not entitled for this tenant subscription.")
                    RoleSubmoduleAccess.objects.using(db).update_or_create(
                        role=role,
                        submodule=sm_obj,
                        defaults={'permission_set': permission_set, 'can_access': can_access, 'is_visible': can_access}
                    )

                # 3. Update permission items
                for item in permissions_data:
                    p_code = item.get('permission_code')
                    granted = bool(item.get('is_granted', item.get('granted', True)))
                    perm_obj = Permission.objects.using(db).filter(permission_code=p_code, module__is_enabled=True).first()
                    if not perm_obj:
                        raise ValueError(f"Permission code '{p_code}' not found or module not enabled.")
                    if perm_obj.module.module_code.lower() not in entitled_module_codes:
                        raise ValueError(f"Permission code '{p_code}' belongs to unentitled module '{perm_obj.module.module_code}'.")
                    RolePermissionSetItem.objects.using(db).update_or_create(
                        permission_set=permission_set,
                        permission=perm_obj,
                        defaults={'granted': granted}
                    )

                # Capture after state snapshot
                after_modules = list(RoleModuleAccess.objects.using(db).filter(role=role).values('module__module_code', 'can_access'))
                after_submodules = list(RoleSubmoduleAccess.objects.using(db).filter(role=role).values('submodule__submodule_code', 'can_access'))
                after_perms = list(RolePermissionSetItem.objects.using(db).filter(permission_set=permission_set).values('permission__permission_code', 'granted'))
                after_state = {
                    'role_code': role.code,
                    'permission_set_id': str(permission_set.id),
                    'module_access': after_modules,
                    'submodule_access': after_submodules,
                    'permissions': after_perms,
                }

                # Emit single MATRIX_UPDATE audit event inside the same transaction
                emit_audit_event(
                    action='MATRIX_UPDATE',
                    resource_type='RolePermissionSet',
                    resource_id=str(permission_set.id),
                    request=request,
                    instance=permission_set,
                    before_state=before_state,
                    after_state=after_state,
                    description=f"Matrix permissions updated for role '{role.code}'",
                    db_alias=db,
                )
        except ValueError as err:
            return Response({'error': str(err)}, status=status.HTTP_400_BAD_REQUEST)

        mod_access = list(RoleModuleAccess.objects.using(db).filter(role=role).values('module__module_code', 'can_access'))
        sub_access = list(RoleSubmoduleAccess.objects.using(db).filter(role=role).values('submodule__submodule_code', 'submodule__module__module_code', 'can_access'))
        perm_items = list(RolePermissionSetItem.objects.using(db).filter(permission_set=permission_set).values('permission__permission_code', 'granted'))

        return Response({
            'success': True,
            'permission_set_id': str(permission_set.id),
            'role_id': str(role.id),
            'role_code': role.code,
            'module_access': [{'module_code': m['module__module_code'], 'is_allowed': m['can_access']} for m in mod_access],
            'submodule_access': [{'module_code': s['submodule__module__module_code'], 'submodule_code': s['submodule__submodule_code'], 'is_allowed': s['can_access']} for s in sub_access],
            'permissions': [{'permission_code': p['permission__permission_code'], 'is_granted': p['granted']} for p in perm_items],
        }, status=status.HTTP_200_OK)


class SubmoduleCatalogViewSet(TenantDBMixin, viewsets.ReadOnlyModelViewSet):
    """Tenant's enabled submodule catalog (read-only) filtered by Master TenantModule."""
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'permissions'
    permission_prefix = 'core.permissions'
    serializer_class = SubmoduleCatalogSerializer
    queryset = SubmoduleCatalog.objects.all().select_related('module')

    def get_queryset(self):
        qs = super().get_queryset().filter(is_enabled=True, module__is_enabled=True)
        try:
            tenant_id = self.get_tenant_id()
            from apps.master.models_saas import TenantModule
            entitled_codes = set(
                TenantModule.objects.using('default').filter(
                    tenant_id=tenant_id,
                    is_enabled=True,
                    status='ENABLED'
                ).values_list('module__code', flat=True)
            )
            entitled_codes.add('core')
            # Supplement from tenant's own ModuleCatalog if Master TenantModule is incomplete
            db = self.get_db()
            from apps.tenant_core.models_rbac import ModuleCatalog
            tenant_mods = set(
                ModuleCatalog.objects.using(db).filter(is_enabled=True)
                .values_list('module_code', flat=True)
            )
            entitled_codes.update(tenant_mods)
            codes_lower = [c.lower() for c in entitled_codes if c]
            qs = qs.filter(module__module_code__in=codes_lower)
        except Exception as e:
            logger.warning("Failed to filter SubmoduleCatalog by Master TenantModule: %s", e)

        mod_code = self.request.query_params.get('module') or self.request.query_params.get('module_code')
        if mod_code:
            qs = qs.filter(module__module_code=mod_code)
        return qs


class PermissionViewSet(TenantDBMixin, viewsets.ReadOnlyModelViewSet):
    """Tenant's canonical action permission catalog (read-only) filtered by Master TenantModule."""
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'permissions'
    permission_prefix = 'core.permissions'
    serializer_class = PermissionSerializer
    pagination_class = None
    queryset = Permission.objects.all().select_related('module', 'submodule')

    def get_queryset(self):
        # Expose all active permissions in the catalog across all platform modules for complete matrix configuration
        from django.db.models import Q
        db = self.get_db()
        try:
            from .models_rbac import Permission
            from .security_utils import SENSITIVE_PERMISSION_CODES
            # Auto-seed canonical permissions if missing so all modules & privacy controls appear on UI
            existing_sensitive = Permission.objects.using(db).filter(
                permission_code__in=list(SENSITIVE_PERMISSION_CODES),
                is_active=True,
            ).count()
            if (
                Permission.objects.using(db).filter(is_active=True).count() < 100
                or existing_sensitive < len(SENSITIVE_PERMISSION_CODES)
            ):
                from .rbac_defaults import sync_default_role_permissions
                sync_default_role_permissions(db_alias=db, overwrite_custom=False)
        except Exception as e:
            logger.warning("Auto-sync permissions catalog warning: %s", e)

        qs = super().get_queryset().filter(is_active=True)

        mod_code = self.request.query_params.get('module') or self.request.query_params.get('module_code')
        if mod_code and mod_code.lower() != 'all':
            qs = qs.filter(Q(module__module_code__iexact=mod_code) | Q(permission_code__istartswith=f"{mod_code}."))
        sub_code = self.request.query_params.get('submodule') or self.request.query_params.get('submodule_code')
        if sub_code and sub_code.lower() != 'all':
            qs = qs.filter(Q(submodule__submodule_code__iexact=sub_code) | Q(permission_code__icontains=f".{sub_code}."))
        return qs

    @action(detail=False, methods=['get', 'post'], url_path='sync-catalog')
    def sync_catalog(self, request):
        """Explicitly re-sync canonical permissions across all platform modules."""
        db = self.get_db()
        from .rbac_defaults import sync_default_role_permissions
        results = sync_default_role_permissions(db_alias=db, overwrite_custom=False)
        return Response({
            'status': 'SUCCESS',
            'message': 'Successfully synchronized all module permissions into the catalog.',
            'results': results,
        }, status=status.HTTP_200_OK)


class CompanyEntityViewSet(TenantDBMixin, viewsets.ReadOnlyModelViewSet):
    """Read-only on tenant API — legal entities managed by platform team."""
    permission_classes = [RequireActiveTenantAndOrg]
    serializer_class = CompanyEntitySerializer
    queryset = CompanyEntity.objects.all()

    def get_queryset(self):
        db = self.get_db()
        org = _get_request_org(self.request, db)
        qs = CompanyEntity.objects.using(db).all()
        if org:
            qs = qs.filter(organization=org)
        return qs


class UserBranchViewSet(TenantScopeMixin, TenantDBMixin, viewsets.ModelViewSet):
    """User branch association and passport scoping."""
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'users'
    action_permission_map = {
        'list': 'core.users.view',
        'retrieve': 'core.users.view',
        'create': 'core.users.edit',
        'update': 'core.users.edit',
        'partial_update': 'core.users.edit',
        'destroy': 'core.users.edit',
    }
    audit_action_map = {
        'create': 'ASSIGN',
        'destroy': 'UNASSIGN',
        'update': 'UPDATE',
        'partial_update': 'UPDATE',
    }
    serializer_class = UserBranchSerializer
    queryset = UserBranch.objects.all().select_related('user', 'branch')


class OrganizationSettingsViewSet(TenantDBMixin, viewsets.ModelViewSet):
    """
    Tenant organization business defaults (tax, currency, cancellation, grace periods).
    Authorized via centralized RBAC against core.settings.*.
    """
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'settings'
    action_permission_map = {
        'list': 'core.settings.view',
        'retrieve': 'core.settings.view',
        'current': 'core.settings.view',
        'payment_policy': 'core.settings.view',
        'fallback_otp': 'core.settings.edit',
        'create': 'core.settings.edit',
        'update': 'core.settings.edit',
        'partial_update': 'core.settings.edit',
        'destroy': 'core.settings.edit',
    }
    serializer_class = OrganizationSettingsSerializer
    queryset = OrganizationSettings.objects.all().select_related('organization')

    @action(detail=False, methods=['get', 'put', 'patch'], url_path='current')
    def current(self, request):
        """Get or update current organization settings without needing the settings UUID."""
        org = Organization.objects.using(self.get_db()).first()
        if not org:
            return Response({'error': 'Organization not found.'}, status=status.HTTP_404_NOT_FOUND)

        settings_obj, _ = OrganizationSettings.objects.using(self.get_db()).get_or_create(
            organization=org,
            defaults={'currency': org.currency or 'INR'}
        )

        if request.method in ['PUT', 'PATCH']:
            db = self.get_db()
            with transaction.atomic(using=db):
                before_state = snapshot_model_state(settings_obj)
                serializer = OrganizationSettingsSerializer(
                    settings_obj,
                    data=request.data,
                    partial=(request.method == 'PATCH'),
                    context=self.get_serializer_context(),
                )
                serializer.is_valid(raise_exception=True)
                updated_instance = serializer.save()
                after_state = snapshot_model_state(updated_instance)
                emit_audit_event(
                    action='UPDATE',
                    resource_type='OrganizationSettings',
                    resource_id=str(updated_instance.pk),
                    request=request,
                    instance=updated_instance,
                    before_state=before_state,
                    after_state=after_state,
                    db_alias=db,
                )
            return Response(serializer.data)

        return Response(OrganizationSettingsSerializer(settings_obj).data)

    @action(detail=False, methods=['get', 'put', 'patch'], url_path='payment-policy')
    def payment_policy(self, request):
        """Get or update tenant payment policies and methods configuration."""
        db = self.get_db()
        org = _get_request_org(request, db) or Organization.objects.using(db).first()
        if not org:
            return Response({'error': 'Organization not found.'}, status=status.HTTP_404_NOT_FOUND)

        from .services_payment_policy import PaymentPolicyService

        if request.method in ['PUT', 'PATCH']:
            updated = PaymentPolicyService.update_organization_policy(
                organization=org,
                policy_data=request.data,
                actor=getattr(request, 'user', None),
                db_alias=db,
            )
            return Response(updated, status=status.HTTP_200_OK)

        policy = PaymentPolicyService.get_effective_policy(org, db_alias=db)
        return Response(policy, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get', 'post'], url_path='fallback-otp')
    def fallback_otp(self, request):
        """
        Manage dynamic fallback verification code (toggle ON/OFF, set/rotate code, auto-expiry).
        Allows administrators to temporarily enable a master verification code to troubleshoot
        member app issues without compromising permanent security.
        """
        from datetime import datetime, timedelta
        import secrets

        db = self.get_db()
        org = Organization.objects.using(db).first()
        if not org:
            return Response({'error': 'Organization not found.'}, status=status.HTTP_404_NOT_FOUND)

        settings_obj, _ = OrganizationSettings.objects.using(db).get_or_create(
            organization=org,
            defaults={'currency': org.currency or 'INR'}
        )

        now = timezone.now()
        cfg = settings_obj.membership_config or {}
        fb_cfg = cfg.get('fallback_otp', {})

        if request.method == 'POST':
            data = request.data or {}
            is_enabled = bool(data.get('is_enabled', False))

            if is_enabled:
                custom_code = str(data.get('fallback_code') or '').strip()
                if not custom_code:
                    custom_code = str(secrets.randbelow(900000) + 100000)

                duration_hours = int(data.get('duration_hours') or 2)
                duration_hours = max(1, min(duration_hours, 72))  # between 1 and 72 hours
                expires_at = now + timedelta(hours=duration_hours)

                target_phone = str(data.get('target_phone') or '').strip() or None

                fb_cfg = {
                    'is_enabled': True,
                    'fallback_code': custom_code,
                    'expires_at': expires_at.isoformat(),
                    'target_phone': target_phone,
                    'updated_at': now.isoformat(),
                    'updated_by': getattr(request.user, 'email', str(getattr(request.user, 'id', 'system'))),
                }
            else:
                fb_cfg = {
                    'is_enabled': False,
                    'fallback_code': None,
                    'expires_at': None,
                    'target_phone': None,
                    'updated_at': now.isoformat(),
                    'updated_by': getattr(request.user, 'email', str(getattr(request.user, 'id', 'system'))),
                }

            cfg['fallback_otp'] = fb_cfg
            settings_obj.membership_config = cfg
            settings_obj.save(using=db, update_fields=['membership_config', 'updated_at'])

        # Compute current status
        is_active = fb_cfg.get('is_enabled', False)
        exp_str = fb_cfg.get('expires_at')
        is_expired = False
        remaining_seconds = 0
        if is_active and exp_str:
            try:
                exp_dt = datetime.fromisoformat(str(exp_str))
                if timezone.is_naive(exp_dt):
                    exp_dt = timezone.make_aware(exp_dt)
                if now > exp_dt:
                    is_expired = True
                    is_active = False
                else:
                    remaining_seconds = int((exp_dt - now).total_seconds())
            except Exception:
                pass

        return Response({
            'is_enabled': is_active and not is_expired,
            'fallback_code': fb_cfg.get('fallback_code') if is_active and not is_expired else None,
            'expires_at': exp_str if is_active and not is_expired else None,
            'remaining_seconds': remaining_seconds,
            'target_phone': fb_cfg.get('target_phone'),
            'updated_at': fb_cfg.get('updated_at'),
            'updated_by': fb_cfg.get('updated_by'),
        }, status=status.HTTP_200_OK)


class BranchSettingsViewSet(TenantScopeMixin, TenantDBMixin, viewsets.ModelViewSet):
    """
    Branch-specific business overrides (operating hours, capacity, local contacts).
    Authorized via centralized RBAC against core.settings.*.
    """
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'settings'
    action_permission_map = {
        'list': 'core.settings.view',
        'retrieve': 'core.settings.view',
        'create': 'core.settings.edit',
        'update': 'core.settings.edit',
        'partial_update': 'core.settings.edit',
        'destroy': 'core.settings.edit',
    }
    serializer_class = BranchSettingsSerializer
    queryset = BranchSettings.objects.all().select_related('branch')


class NotificationTemplateViewSet(TenantDBMixin, viewsets.ModelViewSet):
    """
    Tenant communication templates (SMS, WhatsApp, Email).
    Authorized via centralized RBAC against core.notifications.*.
    """
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'notifications'
    action_permission_map = {
        'list': 'core.notifications.view',
        'retrieve': 'core.notifications.view',
        'create': 'core.notifications.manage',
        'update': 'core.notifications.manage',
        'partial_update': 'core.notifications.manage',
        'destroy': 'core.notifications.manage',
    }
    serializer_class = NotificationTemplateSerializer
    queryset = NotificationTemplate.objects.all()


class TenantAuditEventViewSet(TenantScopeMixin, TenantDBMixin, viewsets.ReadOnlyModelViewSet):
    """
    Append-only tenant administrative audit ledger (strictly read-only from API).
    Authorized via centralized RBAC against core.audit.view.
    """
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'audit'
    permission_prefix = 'core.audit'
    action_permission_map = {
        'list': 'core.audit.view',
        'retrieve': 'core.audit.view',
    }
    serializer_class = TenantAuditEventSerializer
    queryset = TenantAuditEvent.objects.all().select_related('actor')


class VerifyAccessView(APIView):
    """
    Authorization testing & verification endpoint.
    Invokes the centralized 10-check RBACAuthorizationEngine.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        required_module = request.data.get('module')
        required_submodule = request.data.get('submodule')
        required_permission = request.data.get('permission')
        branch_id = request.data.get('branch_id')

        allowed, reason, check_code = RBACAuthorizationEngine.evaluate(
            user=user,
            required_module=required_module,
            required_submodule=required_submodule,
            required_permission=required_permission,
            branch_id=branch_id,
            request=request,
        )

        status_code = status.HTTP_200_OK if allowed else status.HTTP_403_FORBIDDEN
        return Response({
            'allowed': allowed,
            'reason': reason,
            'check_code': check_code,
            'user': user.email,
        }, status=status_code)


class TenantDatabaseHealthView(APIView):
    """
    Live connection test & latency measurement for the active tenant database.
    Zero secrets exposed.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return self._measure(request)

    def post(self, request):
        return self._measure(request)

    def _measure(self, request):
        import time
        from django.db import connections
        from django.utils import timezone
        from config.routers import get_tenant_db_alias

        db_alias = get_tenant_db_alias() or 'default'
        t0 = time.time()
        status_val = 'HEALTHY'
        err = ''
        try:
            conn = connections[db_alias]
            with conn.cursor() as cursor:
                cursor.execute("SELECT 1;")
                cursor.fetchone()
            latency_ms = max(1, int((time.time() - t0) * 1000))
            if latency_ms > 500:
                status_val = 'DEGRADED'
        except Exception as exc:
            latency_ms = max(1, int((time.time() - t0) * 1000))
            status_val = 'UNREACHABLE'
            err = str(exc)[:200]

        return Response({
            'tenant_db_alias': db_alias,
            'status': status_val,
            'latency_ms': latency_ms,
            'checked_at': timezone.now().isoformat(),
            'error': err,
        })


class BranchWorkingHoursViewSet(TenantScopeMixin, TenantDBMixin, viewsets.ModelViewSet):
    """
    Branch recurring weekly working hours (Mon-Sun).
    Authorized via centralized RBAC against core.settings.*.
    """
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'settings'
    action_permission_map = {
        'list': 'core.settings.view',
        'retrieve': 'core.settings.view',
        'create': 'core.settings.edit',
        'update': 'core.settings.edit',
        'partial_update': 'core.settings.edit',
        'destroy': 'core.settings.edit',
        'bulk_sync': 'core.settings.edit',
    }
    serializer_class = BranchWorkingHoursSerializer
    queryset = BranchWorkingHours.objects.all().select_related('branch')

    def get_queryset(self):
        qs = super().get_queryset()
        branch_id = self.request.query_params.get('branch') or self.request.query_params.get('branch_id')
        if branch_id:
            qs = qs.filter(branch_id=branch_id)
        return qs.order_by('day_of_week')

    @action(detail=False, methods=['post'], url_path='bulk-sync')
    def bulk_sync(self, request):
        """
        Synchronize 7-day weekly schedule for a branch in a single atomic transaction.
        """
        db = self.get_db()
        branch_id = request.data.get('branch_id') or request.data.get('branch')
        schedule = request.data.get('schedule', [])

        if not branch_id:
            return Response({'error': 'branch_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(schedule, list):
            return Response({'error': 'schedule must be a list of daily schedules.'}, status=status.HTTP_400_BAD_REQUEST)

        branch = Branch.objects.using(db).filter(id=branch_id).first()
        if not branch:
            return Response({'error': 'Branch not found.'}, status=status.HTTP_404_NOT_FOUND)

        user = request.user if hasattr(request, 'user') and request.user.is_authenticated else None
        tenant_user = user if isinstance(user, TenantUser) else None
        if not tenant_user and user and hasattr(user, 'email'):
            tenant_user = TenantUser.objects.using(db).filter(email=user.email).first()

        saved_items = []
        with transaction.atomic(using=db):
            for day_item in schedule:
                day_num = day_item.get('day_of_week')
                if not day_num or not (1 <= int(day_num) <= 7):
                    continue
                is_open = bool(day_item.get('is_open', True))
                is_24_hours = bool(day_item.get('is_24_hours', False))
                has_split_shift = bool(day_item.get('has_split_shift', False)) and is_open and not is_24_hours
                open_time = day_item.get('open_time') if is_open and not is_24_hours else None
                close_time = day_item.get('close_time') if is_open and not is_24_hours else None
                open_time_2 = day_item.get('open_time_2') if has_split_shift else None
                close_time_2 = day_item.get('close_time_2') if has_split_shift else None

                obj, created = BranchWorkingHours.objects.using(db).update_or_create(
                    branch=branch,
                    day_of_week=int(day_num),
                    defaults={
                        'is_open': is_open,
                        'is_24_hours': is_24_hours,
                        'has_split_shift': has_split_shift,
                        'open_time': open_time,
                        'close_time': close_time,
                        'open_time_2': open_time_2,
                        'close_time_2': close_time_2,
                        'updated_by': tenant_user,
                    }
                )
                if created and tenant_user:
                    obj.created_by = tenant_user
                    obj.save(using=db, update_fields=['created_by'])
                saved_items.append(obj)

        serializer = self.get_serializer(saved_items, many=True)
        return Response({'success': True, 'branch_id': str(branch.id), 'schedule': serializer.data})

    def perform_create(self, serializer):
        user = self.request.user if hasattr(self.request, 'user') and self.request.user.is_authenticated else None
        db = self.get_db()
        tenant_user = user if isinstance(user, TenantUser) else None
        if not tenant_user and user and hasattr(user, 'email'):
            tenant_user = TenantUser.objects.using(db).filter(email=user.email).first()
        before_state = None
        instance = serializer.save(created_by=tenant_user, updated_by=tenant_user)
        after_state = snapshot_model_state(instance)
        emit_audit_event(
            action='CREATE',
            resource_type='BranchWorkingHours',
            resource_id=str(instance.pk),
            request=self.request,
            instance=instance,
            before_state=before_state,
            after_state=after_state,
            db_alias=db,
        )

    def perform_update(self, serializer):
        user = self.request.user if hasattr(self.request, 'user') and self.request.user.is_authenticated else None
        db = self.get_db()
        tenant_user = user if isinstance(user, TenantUser) else None
        if not tenant_user and user and hasattr(user, 'email'):
            tenant_user = TenantUser.objects.using(db).filter(email=user.email).first()
        before_state = snapshot_model_state(serializer.instance)
        instance = serializer.save(updated_by=tenant_user)
        after_state = snapshot_model_state(instance)
        emit_audit_event(
            action='UPDATE',
            resource_type='BranchWorkingHours',
            resource_id=str(instance.pk),
            request=self.request,
            instance=instance,
            before_state=before_state,
            after_state=after_state,
            db_alias=db,
        )

    def perform_destroy(self, instance):
        db = self.get_db()
        before_state = snapshot_model_state(instance)
        resource_id = str(instance.pk)
        instance.delete()
        emit_audit_event(
            action='DELETE',
            resource_type='BranchWorkingHours',
            resource_id=resource_id,
            request=self.request,
            instance=instance,
            before_state=before_state,
            after_state=None,
            db_alias=db,
        )


class BranchOperatingExceptionViewSet(TenantScopeMixin, TenantDBMixin, viewsets.ModelViewSet):
    """
    Branch operating exceptions / date-specific overrides.
    Authorized via centralized RBAC against core.settings.*.
    """
    permission_classes = [TenantRBACPermission]
    required_module = 'core'
    required_submodule = 'settings'
    action_permission_map = {
        'list': 'core.settings.view',
        'retrieve': 'core.settings.view',
        'create': 'core.settings.edit',
        'update': 'core.settings.edit',
        'partial_update': 'core.settings.edit',
        'destroy': 'core.settings.edit',
    }
    serializer_class = BranchOperatingExceptionSerializer
    queryset = BranchOperatingException.objects.all().select_related('branch')

    def get_queryset(self):
        qs = super().get_queryset()
        branch_id = self.request.query_params.get('branch') or self.request.query_params.get('branch_id')
        if branch_id:
            qs = qs.filter(branch_id=branch_id)
        return qs.order_by('exception_date')

    def perform_create(self, serializer):
        user = self.request.user if hasattr(self.request, 'user') and self.request.user.is_authenticated else None
        db = self.get_db()
        tenant_user = user if isinstance(user, TenantUser) else None
        if not tenant_user and user and hasattr(user, 'email'):
            tenant_user = TenantUser.objects.using(db).filter(email=user.email).first()
        before_state = None
        instance = serializer.save(created_by=tenant_user, updated_by=tenant_user)
        after_state = snapshot_model_state(instance)
        emit_audit_event(
            action='CREATE',
            resource_type='BranchOperatingException',
            resource_id=str(instance.pk),
            request=self.request,
            instance=instance,
            before_state=before_state,
            after_state=after_state,
            db_alias=db,
        )

    def perform_update(self, serializer):
        user = self.request.user if hasattr(self.request, 'user') and self.request.user.is_authenticated else None
        db = self.get_db()
        tenant_user = user if isinstance(user, TenantUser) else None
        if not tenant_user and user and hasattr(user, 'email'):
            tenant_user = TenantUser.objects.using(db).filter(email=user.email).first()
        before_state = snapshot_model_state(serializer.instance)
        instance = serializer.save(updated_by=tenant_user)
        after_state = snapshot_model_state(instance)
        emit_audit_event(
            action='UPDATE',
            resource_type='BranchOperatingException',
            resource_id=str(instance.pk),
            request=self.request,
            instance=instance,
            before_state=before_state,
            after_state=after_state,
            db_alias=db,
        )

    def perform_destroy(self, instance):
        db = self.get_db()
        before_state = snapshot_model_state(instance)
        resource_id = str(instance.pk)
        instance.delete()
        emit_audit_event(
            action='DELETE',
            resource_type='BranchOperatingException',
            resource_id=resource_id,
            request=self.request,
            instance=instance,
            before_state=before_state,
            after_state=None,
            db_alias=db,
        )


