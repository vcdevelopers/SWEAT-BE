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
    title = serializers.SerializerMethodField()

    class Meta:
        model = PulseCubeEvent
        fields = [
            'id', 'organization', 'user', 'user_profile_id', 'membership_id',
            'member_name', 'member_number', 'member_phone',
            'reason_code', 'category', 'action', 'source', 'message',
            'suggested_fix', 'context', 'status', 'occurrences_count',
            'first_seen_at', 'last_seen_at', 'resolved_by_user', 'resolved_by_name',
            'resolved_at', 'resolution_note', 'created_at', 'updated_at', 'title',
        ]
        read_only_fields = fields

    def get_title(self, obj):
        ctx = obj.context if isinstance(obj.context, dict) else {}
        return obj.member_name or ctx.get('title') or 'Member'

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
        'connect_form': 'core.users.edit',
        'reassign_leads': 'core.users.edit',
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
                | Q(context__title__icontains=search)
                | Q(message__icontains=search)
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
        latest = base.filter(status__in=['OPEN', 'AUTO_FIXED']).order_by('-created_at')[:10]
        return Response({
            'open_count': open_qs.count(),
            'resolved_count': base.filter(status='RESOLVED').count(),
            'ignored_count': base.filter(status='IGNORED').count(),
            'auto_fixed_count': base.filter(status='AUTO_FIXED').count(),
            'by_category': by_category,
            'by_reason': by_reason,
            # Newest items (by creation) - the CRM uses these to alert admins (sound + browser notification).
            'latest': [{
                'id': str(e.id), 'title': PulseCubeEventSerializer().get_title(e), 'reason_code': e.reason_code,
                'category': e.category, 'status': e.status, 'message': e.message, 'created_at': e.created_at,
            } for e in latest],
        })

    @action(detail=True, methods=['post'], url_path='connect-form')
    def connect_form(self, request, pk=None):
        """Admin fix for an unconnected Meta form: create its mapping with the standard settings
        (optionally a fixed branch) and queue its waiting leads for import."""
        from .models_meta_leads import MetaLeadImport
        from .services_ops_automation import connect_meta_form, queue_waiting_imports, _form_field_names, _pick, PHONE_FIELDS, NAME_FIELDS, EMAIL_FIELDS
        from .services_pulsecube import PulseCubeService
        from .models import Branch
        db = _get_db(request)
        event = PulseCubeEvent.objects.using(db).filter(id=pk).first()
        ctx = (event.context or {}) if event else {}
        if not event or not ctx.get('form_id'):
            return Response({'detail': 'This item is not about a Meta form.'}, status=status.HTTP_400_BAD_REQUEST)
        imp = MetaLeadImport.objects.using(db).filter(form_id=ctx['form_id']).order_by('-received_at').first()
        names = _form_field_names(imp) if imp else []
        fm = {'phone': _pick(names, PHONE_FIELDS, contains='phone') or 'phone_number'}
        n = _pick(names, NAME_FIELDS, contains='name')
        e = _pick(names, EMAIL_FIELDS, contains='email')
        if n: fm['full_name'] = n
        if e: fm['email'] = e
        branch = None
        if request.data.get('branch_id'):
            branch = Branch.objects.using(db).filter(id=request.data['branch_id'], organization=event.organization).first()
        try:
            mapping = connect_meta_form(event.organization, page_id=ctx.get('page_id') or (imp.page_id if imp else ''),
                                        form_id=ctx['form_id'], name=ctx.get('form_name') or 'Meta form', alias=db,
                                        field_mappings=fm, branch=branch)
        except Exception as exc:
            return Response({'detail': f'Could not connect the form: {exc}'}, status=status.HTTP_400_BAD_REQUEST)
        queued = queue_waiting_imports(event.organization, ctx['form_id'], db)
        PulseCubeService.resolve(event, user=request.user, note=f'Form connected; {queued} waiting lead(s) queued for import.', db_alias=db)
        return Response({'success': True, 'mapping_id': str(mapping.id), 'queued': queued,
                         'message': f"Form connected. {queued} waiting lead(s) will appear in Leads within 2-3 minutes."})

    @action(detail=True, methods=['post'], url_path='reassign-leads')
    def reassign_leads(self, request, pk=None):
        """Admin fix: move the open leads of an inactive staff member (round-robin, or to user_id)."""
        from .models import TenantUser
        from .services_ops_automation import reassign_leads_of_owner
        from .services_pulsecube import PulseCubeService
        db = _get_db(request)
        event = PulseCubeEvent.objects.using(db).filter(id=pk).first()
        ctx = (event.context or {}) if event else {}
        owner = TenantUser.objects.using(db).filter(id=ctx.get('staff_user_id')).first() if ctx.get('staff_user_id') else None
        if not event or not owner:
            return Response({'detail': 'This item is not about a staff member\'s leads.'}, status=status.HTTP_400_BAD_REQUEST)
        to_user = None
        if request.data.get('user_id'):
            to_user = TenantUser.objects.using(db).filter(id=request.data['user_id'], status='ACTIVE').first()
            if not to_user:
                return Response({'detail': 'Selected staff member is not active.'}, status=status.HTTP_400_BAD_REQUEST)
        actor = request.user if getattr(request.user, 'is_authenticated', False) else None
        moved, not_moved, to = reassign_leads_of_owner(event.organization, owner, db, to_user=to_user, actor_user=actor, record=False)
        if not_moved == 0:
            PulseCubeService.resolve(event, user=actor, note=f'{moved} lead(s) reassigned.', db_alias=db)
        return Response({'success': not_moved == 0, 'moved': moved, 'not_moved': not_moved, 'moved_to': to,
                         'message': f"{moved} lead(s) moved" + (f", {not_moved} could not be moved (no active rep)." if not_moved else ".")})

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
