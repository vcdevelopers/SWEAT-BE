"""
PulseCube CRM API — list/filter captured member failures, summary counts for the sidebar badge
and analytics, and resolve/ignore actions. Admin-gated (core.users).
"""
from rest_framework import viewsets, serializers, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.pagination import PageNumberPagination
from django.db.models import Count

from .permissions import RequireActiveTenantAndOrg, TenantRBACPermission
from .models_govern import PulseCubeEvent
from .views_memberships import _get_db, _get_org


class PulseCubeEventSerializer(serializers.ModelSerializer):
    resolved_by_name = serializers.SerializerMethodField()

    class Meta:
        model = PulseCubeEvent
        fields = [
            'id', 'organization', 'user', 'user_profile_id', 'membership_id',
            'member_name', 'member_number', 'member_phone',
            'reason_code', 'category', 'action', 'source', 'message',
            'suggested_fix', 'context', 'status', 'occurrences_count',
            'first_seen_at', 'last_seen_at', 'resolved_by_user', 'resolved_by_name',
            'resolved_at', 'resolution_note', 'created_at', 'updated_at',
        ]
        read_only_fields = fields

    def get_resolved_by_name(self, obj):
        u = obj.resolved_by_user
        if not u:
            return None
        return (f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}").strip() or getattr(u, 'full_name', None) or getattr(u, 'email', None)


class PulseCubePagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = 'page_size'
    max_page_size = 200
    page_query_param = 'page'


class PulseCubeViewSet(viewsets.ReadOnlyModelViewSet):
    """Admin view of captured member failures. Read + resolve/ignore."""
    serializer_class = PulseCubeEventSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    pagination_class = PulseCubePagination
    required_module = 'core'
    required_submodule = 'users'
    required_permission = 'core.users.view'
    permission_action_map = {
        'resolve': 'core.users.edit',
        'ignore': 'core.users.edit',
        'mark_parq_complete': 'core.users.edit',
        'summary': 'core.users.view',
    }

    def get_queryset(self):
        db = _get_db(self.request)
        org = _get_org(self.request)
        qs = PulseCubeEvent.objects.using(db).all()
        if org:
            qs = qs.filter(organization=org)

        p = self.request.query_params
        status_param = (p.get('status') or 'OPEN').upper()
        if status_param not in ('ALL', '*'):
            qs = qs.filter(status=status_param)
        if p.get('reason_code'):
            qs = qs.filter(reason_code=p['reason_code'].upper())
        if p.get('category'):
            qs = qs.filter(category=p['category'].upper())
        search = (p.get('search') or '').strip()
        if search:
            from django.db.models import Q
            qs = qs.filter(
                Q(member_name__icontains=search)
                | Q(member_number__icontains=search)
                | Q(member_phone__icontains=search)
            )
        return qs.order_by('-last_seen_at')

    @action(detail=False, methods=['get'], url_path='summary')
    def summary(self, request):
        db = _get_db(request)
        org = _get_org(request)
        base = PulseCubeEvent.objects.using(db).all()
        if org:
            base = base.filter(organization=org)
        open_qs = base.filter(status='OPEN')
        by_category = list(open_qs.values('category').annotate(count=Count('id')).order_by('-count'))
        by_reason = list(open_qs.values('reason_code').annotate(count=Count('id')).order_by('-count'))
        return Response({
            'open_count': open_qs.count(),
            'resolved_count': base.filter(status='RESOLVED').count(),
            'ignored_count': base.filter(status='IGNORED').count(),
            'by_category': by_category,
            'by_reason': by_reason,
        })

    def _set_status(self, request, pk, new_status):
        from .services_pulsecube import PulseCubeService
        db = _get_db(request)
        event = self.get_queryset().model.objects.using(db).filter(id=pk).first()
        if not event:
            return Response({'detail': 'PulseCube event not found.'}, status=status.HTTP_404_NOT_FOUND)
        note = (request.data.get('note') or request.data.get('resolution_note') or '').strip()
        PulseCubeService.resolve(event, user=request.user, note=note, status=new_status, db_alias=db)
        return Response(PulseCubeEventSerializer(event).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='resolve')
    def resolve(self, request, pk=None):
        return self._set_status(request, pk, 'RESOLVED')

    @action(detail=True, methods=['post'], url_path='ignore')
    def ignore(self, request, pk=None):
        return self._set_status(request, pk, 'IGNORED')

    @action(detail=True, methods=['post'], url_path='mark-parq-complete')
    def mark_parq_complete(self, request, pk=None):
        """Staff unblock: mark the PAR-Q completed on the member's active package(s) so they can book.
        No form submission is attached (parq_submission stays empty) and an audit event records who did it."""
        from django.db import transaction
        from django.utils import timezone
        from .models_memberships import Membership
        from .services_pulsecube import PulseCubeService
        from .services_reliability import record_business_audit
        db = _get_db(request)
        event = PulseCubeEvent.objects.using(db).filter(id=pk).first()
        if not event:
            return Response({'detail': 'PulseCube event not found.'}, status=status.HTTP_404_NOT_FOUND)
        if not event.user_profile_id:
            return Response({'detail': 'This issue is not linked to a member.'}, status=status.HTTP_400_BAD_REQUEST)
        today = timezone.now().date()
        note = (request.data.get('note') or '').strip()
        actor = request.user if getattr(request.user, 'is_authenticated', False) else None
        actor_name = (f"{getattr(actor, 'first_name', '') or ''} {getattr(actor, 'last_name', '') or ''}".strip()
                      or getattr(actor, 'email', None) or 'staff')
        updated = []
        with transaction.atomic(using=db):
            qs = (Membership.objects.using(db).select_for_update()
                  .filter(user_profile_id=event.user_profile_id, status__in=['ACTIVE', 'PENDING', 'FROZEN'],
                          parq_form__isnull=False, end_date__gte=today)
                  .exclude(parq_status='COMPLETED'))
            for m in qs:
                prev = m.parq_status
                m.parq_status = 'COMPLETED'
                m.parq_completed_at = timezone.now()
                m.save(using=db, update_fields=['parq_status', 'parq_completed_at', 'updated_at'])
                updated.append(m.membership_number or str(m.id))
                try:
                    record_business_audit(
                        organization=m.organization, module='MEMBERS', action_code='PARQ_MARKED_COMPLETED_BY_STAFF',
                        entity_type='Membership', entity_id=m.id, branch=m.home_branch, actor_user=actor,
                        event_description=f"PAR-Q marked completed by {actor_name} from PulseCube (no form submitted).",
                        metadata={'previous_parq_status': prev, 'pulsecube_event_id': str(event.id), 'note': note},
                        db_alias=db,
                    )
                except Exception:
                    pass
            open_events = PulseCubeEvent.objects.using(db).filter(
                user_profile_id=event.user_profile_id, reason_code__in=['PARQ_REQUIRED'], status='OPEN')
            closed = 0
            for ev in open_events:
                PulseCubeService.resolve(ev, user=actor, note=note or f"PAR-Q marked completed by {actor_name}",
                                         status='RESOLVED', db_alias=db)
                closed += 1
        event.refresh_from_db(using=db)
        if not updated and event.status == 'OPEN' and event.reason_code == 'PARQ_REQUIRED':
            PulseCubeService.resolve(event, user=actor, note='PAR-Q already completed', status='RESOLVED', db_alias=db)
        return Response({
            'success': True,
            'memberships_updated': updated,
            'events_resolved': closed,
            'message': (f"PAR-Q marked completed for {len(updated)} package(s). The member can book now."
                        if updated else "No active package with a pending PAR-Q - nothing to change."),
        }, status=status.HTTP_200_OK)
