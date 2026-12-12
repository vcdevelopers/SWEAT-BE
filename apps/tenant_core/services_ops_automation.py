"""
Ops automation shown in PulseCube:

1. Meta lead forms - a lead from a form that has no CRM mapping is auto-connected with the
   organisation's standard mapping settings (cloned from its latest active mapping), and the
   form's waiting leads are queued. Job-application (hiring) forms and forms without a usable
   phone/name field are NOT connected; they raise an OPEN PulseCube item with a "Connect form"
   action instead.

2. Staff leaving - open leads still owned by an inactive/deactivated staff account are moved
   round-robin to active reps (lead branch first, then the whole team). Runs right after a staff
   account is deactivated and hourly as a safety sweep. If no rep can take them, an OPEN
   PulseCube item with a "Reassign leads" action is raised.

Every automatic action is recorded in PulseCube as an AUTO_FIXED item so admins see what the
system did.
"""
import logging
import uuid

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

# Field-name fragments that mark a Meta form as a job application rather than a customer lead.
HIRING_FIELD_HINTS = (
    'working_experience', 'experience_as', 'years_of_experience', 'certified', 'certification',
    'availability_to_join', 'join_immediately', 'sales_target', 'resume', 'curriculum', 'salary',
    'current_ctc', 'expected_ctc', 'notice_period', 'apply_for', 'job_role', 'position_applied',
)
PHONE_FIELDS = ('phone_number', 'phone', 'mobile_number', 'mobile', 'contact_number', 'whatsapp_number')
NAME_FIELDS = ('full_name', 'name', 'your_name')
EMAIL_FIELDS = ('email', 'email_address', 'work_email')

CLOSED_LEAD_STATUSES = ['CONVERTED', 'DEAL_DONE', 'SUBSCRIBED', 'LOST', 'NOT_INTERESTED', 'ARCHIVED', 'DEAL_FAILED']
# Only leads that enquired recently are moved; older open leads of past staff are legacy data.
RECENT_LEAD_DAYS = 30


def open_recent_leads(alias):
    from django.db.models.functions import Coalesce
    from .models_crm import Lead
    since = timezone.now() - timezone.timedelta(days=RECENT_LEAD_DAYS)
    return (Lead.objects.using(alias).exclude(current_status__in=CLOSED_LEAD_STATUSES)
            .annotate(_seen=Coalesce('last_inquiry_at', 'created_at')).filter(_seen__gte=since))


def tenant_id_from_alias(alias):
    try:
        if alias and str(alias).startswith('tenant_'):
            return str(uuid.UUID(str(alias)[len('tenant_'):]))
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Meta forms
# ---------------------------------------------------------------------------

def _form_field_names(event):
    names = []
    for f in (event.field_data or []):
        n = (f.get('name') or '').strip().lower() if isinstance(f, dict) else ''
        if n:
            names.append(n)
    return names


def _pick(names, candidates, contains=None):
    for c in candidates:
        if c in names:
            return c
    if contains:
        for n in names:
            if contains in n:
                return n
    return None


def _form_display_name(event):
    snap = event.mapping_snapshot if isinstance(event.mapping_snapshot, dict) else {}
    return (snap.get('meta_form_name') or event.campaign_name or f'Form {event.form_id}')[:200]


def _page_name(event, alias):
    try:
        from .models_meta_leads import MetaPageConnection
        pc = MetaPageConnection.objects.using(alias).filter(page_id=event.page_id).first()
        return (pc.page_name or '').strip() if pc else ''
    except Exception:
        return ''


def _template_mapping(organization, alias):
    from .models_meta_leads import MetaLeadMapping
    return (MetaLeadMapping.objects.using(alias)
            .filter(organization=organization, is_active=True)
            .order_by('-updated_at', '-created_at').first())


def queue_waiting_imports(organization, form_id, alias):
    """Mark the form's waiting (NEEDS_MAPPING) imports PENDING; the 2-minute Meta recovery job
    dispatches them through the normal import path."""
    from .models_meta_leads import MetaLeadImport
    return MetaLeadImport.objects.using(alias).filter(
        organization=organization, form_id=form_id, status='NEEDS_MAPPING',
    ).update(status='PENDING', error_code='', error_message='', updated_at=timezone.now())


def connect_meta_form(organization, *, page_id, form_id, name, alias, field_mappings=None, branch=None):
    """Create an active mapping for a form using the organisation's standard settings."""
    from .models_meta_leads import MetaLeadMapping
    existing = MetaLeadMapping.objects.using(alias).filter(
        organization=organization, page_id=page_id, form_id=form_id).first()
    if existing:
        if not existing.is_active:
            existing.is_active = True
            existing.save(using=alias, update_fields=['is_active', 'updated_at'])
        return existing
    tpl = _template_mapping(organization, alias)
    if tpl is None:
        raise ValueError('No active Meta form mapping exists to copy standard settings from.')
    m = MetaLeadMapping.objects.using(alias).get(pk=tpl.pk)
    m.pk = None
    m.id = uuid.uuid4()
    m.page_id = page_id
    m.form_id = form_id
    m.name = name[:200]
    m.version = 1
    m.is_active = True
    if field_mappings:
        m.field_mappings = field_mappings
    if branch is not None:
        m.branch_mode = 'FIXED'
        m.branch = branch
    m.save(using=alias)
    return m


def auto_connect_meta_form(organization, event, alias):
    """Try to connect the unmapped form of `event`. Returns (mapping, None) on success or
    (None, reason_code) when it must be left for an admin."""
    from .services_pulsecube import PulseCubeService
    names = _form_field_names(event)
    form_name = _form_display_name(event)
    ctx = {
        'dedupe_key': f'meta_form:{event.form_id}',
        'form_id': event.form_id, 'page_id': event.page_id, 'form_name': form_name,
        'page_name': _page_name(event, alias), 'campaign_name': event.campaign_name or '',
        'fields': names[:12],
    }
    title = f"Meta form '{form_name}'"
    hiring = [n for n in names if any(h in n for h in HIRING_FIELD_HINTS)]
    phone = _pick(names, PHONE_FIELDS, contains='phone')
    full_name = _pick(names, NAME_FIELDS, contains='name')
    email = _pick(names, EMAIL_FIELDS, contains='email')

    def _open(reason, message):
        PulseCubeService.record_system_event(
            organization=organization, reason_code=reason, category='LEADS', status='OPEN',
            title=title, message=message, suggested_fix='CONNECT_META_FORM', context=ctx,
            source='META', action='META_LEAD_IMPORT', db_alias=alias,
        )

    if hiring:
        _open('META_FORM_HIRING_SKIPPED',
              'Looks like a job application form (asks about experience / joining / certification), '
              'so its leads were not added to sales. Connect it only if you want them as leads.')
        return None, 'META_FORM_HIRING_SKIPPED'
    if not phone:
        _open('META_FORM_NOT_CONNECTED',
              'New form has no phone number question, so it could not be connected automatically. '
              'Connect it manually to import its leads.')
        return None, 'META_FORM_NOT_CONNECTED'
    fm = {'phone': phone}
    if full_name:
        fm['full_name'] = full_name
    if email:
        fm['email'] = email
    try:
        with transaction.atomic(using=alias):
            mapping = connect_meta_form(organization, page_id=event.page_id, form_id=event.form_id,
                                        name=form_name, alias=alias, field_mappings=fm)
            waiting = queue_waiting_imports(organization, event.form_id, alias)
    except Exception as exc:
        logger.warning('Meta form auto-connect failed form=%s: %s', event.form_id, exc)
        _open('META_FORM_NOT_CONNECTED', f'New form could not be connected automatically ({str(exc)[:150]}). '
                                         'Connect it manually to import its leads.')
        return None, 'META_FORM_NOT_CONNECTED'
    ctx.update({'mapping_id': str(mapping.id), 'field_mappings': fm, 'waiting_leads_queued': waiting})
    PulseCubeService.record_system_event(
        organization=organization, reason_code='META_FORM_AUTO_CONNECTED', category='LEADS',
        status='AUTO_FIXED', title=title,
        message='New Meta lead form was connected automatically with the standard settings '
                '(all branches, auto-assign). Its leads now come into CRM.',
        context=ctx, source='META', action='META_LEAD_IMPORT', db_alias=alias,
    )
    return mapping, None


# ---------------------------------------------------------------------------
# Leads of staff who left
# ---------------------------------------------------------------------------

def _is_inactive_staff(user):
    return bool(user) and (getattr(user, 'status', 'ACTIVE') != 'ACTIVE' or '.deact' in (getattr(user, 'email', '') or ''))


def _staff_name(user):
    return (f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}".strip()
            or getattr(user, 'email', '') or 'Staff')


def reassign_leads_of_owner(organization, owner, alias, to_user=None, actor_user=None, record=True):
    """Move the open leads of `owner` to active reps (or to `to_user`). Returns (moved, not_moved, to_counts)."""
    from collections import Counter
    from .models_crm import Lead
    from .services_lead_assignment import LeadAutoAssignmentService, LeadAssignmentExecutionService
    from .services_pulsecube import PulseCubeService

    leads = list(open_recent_leads(alias).filter(organization=organization, assigned_sales_user=owner)
                 .select_related('branch'))
    to_counts, not_moved = Counter(), 0
    reason = 'Lead moved: previous owner is no longer active'
    for lead in leads:
        target, strat = to_user, 'MANUAL'
        if target is None:
            for br in ([lead.branch, None] if lead.branch_id else [None]):
                try:
                    target, strat, _ = LeadAutoAssignmentService.resolve_assignee(
                        organization=organization, branch=br, db_alias=alias, exclude_user_ids=[str(owner.id)])
                except Exception:
                    target = None
                if target:
                    break
        if not target or str(target.id) == str(owner.id):
            not_moved += 1
            continue
        try:
            LeadAssignmentExecutionService.execute_assignment(
                lead=lead, assigned_to_user=target, assignment_source='MANUAL' if to_user else 'AUTO',
                assignment_strategy=strat or 'ROUND_ROBIN', reason=reason, actor_user=actor_user, db_alias=alias)
            to_counts[_staff_name(target)] += 1
        except Exception as exc:
            logger.warning('Lead %s reassignment failed: %s', lead.id, exc)
            not_moved += 1

    moved = sum(to_counts.values())
    if record and (moved or not_moved):
        ctx = {'dedupe_key': f'staff_leads:{owner.id}', 'staff_user_id': str(owner.id),
               'staff_name': _staff_name(owner), 'staff_email': getattr(owner, 'email', ''),
               'moved': moved, 'not_moved': not_moved, 'moved_to': dict(to_counts)}
        title = f"Leads of {_staff_name(owner)}"
        if moved:
            PulseCubeService.record_system_event(
                organization=organization, reason_code='STAFF_LEADS_REASSIGNED', category='STAFF',
                status='AUTO_FIXED', title=title,
                message=f"{_staff_name(owner)} is no longer active. {moved} open lead(s) moved to active reps: "
                        + ', '.join(f'{k} {v}' for k, v in to_counts.most_common()),
                context=ctx, source='SYSTEM', action='LEAD_ASSIGNMENT', db_alias=alias, add_count=moved)
        if not_moved:
            PulseCubeService.record_system_event(
                organization=organization, reason_code='STAFF_LEADS_NOT_REASSIGNED', category='STAFF',
                status='OPEN', title=title,
                message=f"{_staff_name(owner)} is no longer active and {not_moved} open lead(s) could not be moved "
                        f"(no active rep available). Reassign them.",
                suggested_fix='REASSIGN_LEADS', context=ctx, source='SYSTEM', action='LEAD_ASSIGNMENT', db_alias=alias)
    return moved, not_moved, dict(to_counts)


def sweep_inactive_owner_leads(alias, only_owner_id=None):
    """Find open leads owned by inactive/deactivated staff and move them. Returns summary list."""
    from .models_crm import Lead
    from .models import TenantUser
    qs = (open_recent_leads(alias).filter(assigned_sales_user__isnull=False)
          .filter(Q(assigned_sales_user__email__contains='.deact') | ~Q(assigned_sales_user__status='ACTIVE')))
    if only_owner_id:
        qs = qs.filter(assigned_sales_user_id=only_owner_id)
    pairs = qs.values_list('organization_id', 'assigned_sales_user_id').distinct()
    out = []
    from .models_org import Organization
    for org_id, owner_id in pairs:
        org = Organization.objects.using(alias).filter(id=org_id).first()
        owner = TenantUser.objects.using(alias).filter(id=owner_id).first()
        if not org or not owner or getattr(org, 'status', 'ACTIVE') != 'ACTIVE':
            continue
        moved, not_moved, to = reassign_leads_of_owner(org, owner, alias)
        out.append({'owner': _staff_name(owner), 'moved': moved, 'not_moved': not_moved, 'to': to})
    return out
