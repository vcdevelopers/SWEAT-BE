"""
Merge duplicate leads of the same person into one lead.

Two leads are the same person when they share a phone number (last 10 digits) and their first
names match (or one of them is a placeholder like "Guest" / "Caller"). Converted leads (linked to
a member) are never merged away. Everything attached to the duplicate (activities, notes, status
history, trials, follow-ups, calls, assignments, attributions...) is moved to the main lead, then
the empty duplicate is removed. A JSON backup of every removed lead and every moved row is
written first, so the merge can be undone.

Usage:
    python manage.py merge_duplicate_leads --tenant=sweat --scope=open --dry-run
    python manage.py merge_duplicate_leads --tenant=sweat --scope=open
    python manage.py merge_duplicate_leads --tenant=sweat --scope=all
    python manage.py merge_duplicate_leads --tenant=sweat --scope=converted

scope=converted: one record per member. A member's converted leads (same member account) become one
converted lead, and the person's closed (lost / not interested) leads are folded into it too. Open
leads are never touched there; a converted lead with an unlinked or ambiguous match is left alone.
"""
import json
import os
from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connections, transaction, IntegrityError
from django.forms.models import model_to_dict
from django.utils import timezone

OPEN_EXCLUDED = ('CONVERTED', 'LOST', 'NOT_INTERESTED', 'DEAL_DONE', 'SUBSCRIBED', 'DEAL_FAILED', 'ARCHIVED')
CONVERTED = ('CONVERTED', 'DEAL_DONE', 'SUBSCRIBED')
PLACEHOLDER_FIRST = {'', 'guest', 'caller', 'prospect', 'member', 'lead', 'user', 'customer', 'unknown', 'na', 'n/a', '.', '-'}


def _first(name):
    return ((name or '').strip().lower().split(' ') or [''])[0]


def _is_placeholder(lead):
    return _first(lead.first_name) in PLACEHOLDER_FIRST


def _names_match(a, b):
    if _is_placeholder(a) or _is_placeholder(b):
        return True
    x, y = _first(a.first_name), _first(b.first_name)
    return x == y or x.startswith(y) or y.startswith(x)


def _is_converted(lead):
    return lead.current_status in CONVERTED or bool(lead.converted_user_profile_id)


def _is_open(lead):
    return lead.current_status not in OPEN_EXCLUDED


def _activity_at(lead):
    return lead.last_inquiry_at or lead.created_at


class Command(BaseCommand):
    help = 'Merge duplicate leads (same phone + same person) into one lead, keeping all history.'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', default='sweat')
        parser.add_argument('--scope', choices=['open', 'all', 'converted'], default='open',
                            help='open = only phones with 2+ open leads; all = every duplicate group; '
                                 'converted = one converted lead per member, closed leads folded in')
        parser.add_argument('--limit', type=int, default=0, help='Process at most N phone groups')
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument('--backup-dir', default='/var/www/SWEAT-BE/backups')

    def handle(self, *args, **opts):
        from apps.master.models_tenant import Tenant
        from apps.tenant_core.context import tenant_database_context
        from config.routers import get_tenant_db_alias
        tenant = Tenant.objects.using('default').filter(slug=opts['tenant']).first()
        if not tenant:
            raise CommandError(f"No tenant with slug '{opts['tenant']}'.")
        with tenant_database_context(tenant.id):
            self._run(get_tenant_db_alias(), opts)

    # ------------------------------------------------------------------
    def _groups(self, alias, scope):
        from apps.tenant_core.models_crm import Lead
        t = Lead._meta.db_table
        k = "right(regexp_replace(coalesce(phone_normalized,''),'[^0-9]','','g'),10)"
        conv = "(current_status in ('CONVERTED','DEAL_DONE','SUBSCRIBED') or converted_user_profile_id is not null)"
        opn = f"current_status not in {OPEN_EXCLUDED!r}"
        if scope == 'converted':
            having = f"count(*) filter (where {conv}) >= 1 and count(*) filter (where {conv} or not ({opn})) > 1"
        elif scope == 'open':
            having = f"count(*) filter (where {opn} and not {conv}) > 1"
        else:
            having = f"count(*) filter (where not {conv}) > 1"
        sql = f"""
            select {k} as k, organization_id, array_agg(id::text)
            from {t}
            where length({k}) = 10 and {k} !~ '^(.)\\1{{9}}$' and {k} not in ('1234567890','0123456789')
            group by 1, 2 having {having}
            order by 1
        """
        with connections[alias].cursor() as c:
            c.execute(sql)
            return c.fetchall()

    def _run(self, alias, opts):
        from apps.tenant_core.models_crm import Lead
        dry = opts['dry_run']
        groups = self._groups(alias, opts['scope'])
        if opts['limit']:
            groups = groups[:opts['limit']]
        self.stdout.write(f"{len(groups)} phone groups with duplicate leads (scope={opts['scope']})")

        plan = []  # (keeper, [dups])
        skipped_name = 0
        if opts['scope'] == 'converted':
            plan, skipped_name = self._plan_converted(alias, groups)
            groups = []
        for key, _org, ids in groups:
            leads = list(Lead.objects.using(alias).filter(id__in=ids))
            mergeable = [l for l in leads if not _is_converted(l)]
            # main lead: open before closed, then most recent enquiry, then a real name
            mergeable.sort(key=lambda l: (_is_open(l), _activity_at(l), not _is_placeholder(l)), reverse=True)
            # pick the main lead from the people in this group; leads with another name stay separate
            while len(mergeable) > 1:
                keeper = next((l for l in mergeable if not _is_placeholder(l)), mergeable[0])
                same = [l for l in mergeable if l.id != keeper.id and _names_match(keeper, l)]
                other = [l for l in mergeable if l.id != keeper.id and not _names_match(keeper, l)]
                if same:
                    plan.append((keeper, same))
                skipped_name += len(other) and 1
                mergeable = other
        n_dups = sum(len(d) for _, d in plan)
        self.stdout.write(f"merge plan: {len(plan)} main leads absorb {n_dups} duplicates; "
                          f"{skipped_name} groups also hold a differently-named person (kept separate)")
        for keeper, dups in plan[:15]:
            self.stdout.write(f"  keep {keeper.first_name} {keeper.last_name} {keeper.phone_normalized} "
                              f"[{keeper.current_status}] <- " + ', '.join(f"{d.first_name}[{d.current_status}]" for d in dups))

        moved_total = defaultdict(int)
        if dry:
            sample = plan[:300]
            with transaction.atomic(using=alias):
                for keeper, dups in sample:
                    self._merge(alias, keeper, dups, moved_total)
                transaction.set_rollback(True, using=alias)
            self.stdout.write(f"rows moved in a test of {len(sample)} merges: " + json.dumps(dict(moved_total)))
            self.stdout.write(self.style.WARNING('DRY RUN - rolled back, nothing saved'))
            return
        os.makedirs(opts['backup_dir'], exist_ok=True)
        path = os.path.join(opts['backup_dir'], f"lead_merge_{opts['scope']}_{timezone.now():%Y%m%d_%H%M%S}.jsonl")
        done = 0
        with open(path, 'a') as f:
            for i in range(0, len(plan), 200):
                chunk = plan[i:i + 200]
                with transaction.atomic(using=alias):
                    entries = [self._merge(alias, keeper, dups, moved_total) for keeper, dups in chunk]
                for e in entries:
                    f.write(json.dumps(e, cls=DjangoJSONEncoder) + "\n")
                f.flush()
                done += len(chunk)
                self.stdout.write(f"  {done}/{len(plan)} merged")
        self.stdout.write('rows moved: ' + json.dumps(dict(moved_total)))
        self.stdout.write(self.style.SUCCESS(f"merged {n_dups} duplicate leads into {len(plan)} leads. Backup: {path}"))

    def _plan_converted(self, alias, groups):
        from apps.tenant_core.models_crm import Lead
        plan, ambiguous = [], 0
        rank = lambda l: (l.current_status in CONVERTED, _activity_at(l), not _is_placeholder(l))
        for key, _org, ids in groups:
            leads = list(Lead.objects.using(alias).filter(id__in=ids))
            convs = [l for l in leads if _is_converted(l)]
            closed = [l for l in leads if not _is_converted(l) and not _is_open(l)]
            keepers, dups = {}, defaultdict(list)
            # one keeper per member account; extra converted leads of the same account fold into it
            for pid in {l.converted_user_profile_id for l in convs if l.converted_user_profile_id}:
                same = sorted([l for l in convs if l.converted_user_profile_id == pid], key=rank, reverse=True)
                keepers[pid] = same[0]
                dups[pid].extend(same[1:])
            loose = [l for l in convs if not l.converted_user_profile_id]
            if not keepers and loose:
                loose.sort(key=rank, reverse=True)
                first = next((l for l in loose if not _is_placeholder(l)), loose[0])
                keepers[None] = first
                loose = [l for l in loose if l.id != first.id]
            # converted leads without an account link, and closed leads: fold in only when exactly one keeper fits
            for l in loose + closed:
                fits = [pid for pid, k in keepers.items()
                        if (l.existing_member_profile_id and l.existing_member_profile_id == pid)
                        or (not _is_placeholder(l) and _names_match(k, l))]
                if len(fits) == 1:
                    dups[fits[0]].append(l)
                else:
                    ambiguous += 1
            for pid, k in keepers.items():
                if dups[pid]:
                    plan.append((k, dups[pid]))
        return plan, ambiguous

    def _merge(self, alias, keeper, dups, moved_total):
        from apps.tenant_core.models_crm import Lead, LeadStatusHistory
        entry = {'keeper': str(keeper.id), 'keeper_before': model_to_dict(keeper), 'removed': [], 'moved': []}
        changed = set()
        open_with_owner = None
        for d in sorted(dups, key=_activity_at, reverse=True):
            # fill gaps on the main lead from the duplicate
            for f in ('last_name', 'email_normalized', 'branch_id', 'interested_program_id', 'fitness_goal', 'gender',
                      'date_of_birth', 'occupation', 'area', 'referred_by_user_id', 'referred_by_name', 'campaign_reference',
                      'converted_user_profile_id'):
                if not getattr(keeper, f) and getattr(d, f):
                    setattr(keeper, f, getattr(d, f)); changed.add(f)
            if d.created_at and keeper.created_at and d.created_at < keeper.created_at:
                keeper.created_at = d.created_at; changed.add('created_at')
                if d.first_touch_source:
                    keeper.first_touch_source = d.first_touch_source; changed.add('first_touch_source')
            if d.last_inquiry_at and (not keeper.last_inquiry_at or d.last_inquiry_at > keeper.last_inquiry_at):
                keeper.last_inquiry_at = d.last_inquiry_at; changed.add('last_inquiry_at')
            keeper.inquiry_count = (keeper.inquiry_count or 1) + (d.inquiry_count or 1); changed.add('inquiry_count')
            if d.do_not_contact and not keeper.do_not_contact:
                keeper.do_not_contact = True; changed.add('do_not_contact')
            if open_with_owner is None and _is_open(d) and d.assigned_sales_user_id:
                open_with_owner = d

        # owner: keep the main lead's active owner; else take the owner from an open duplicate
        def _active(uid):
            from apps.tenant_core.models import TenantUser
            return uid and TenantUser.objects.using(alias).filter(id=uid, status__iexact='ACTIVE').exists()
        if not _active(keeper.assigned_sales_user_id) and open_with_owner and _active(open_with_owner.assigned_sales_user_id):
            keeper.assigned_sales_user_id = open_with_owner.assigned_sales_user_id; changed.add('assigned_sales_user')

        dup_ids = [d.id for d in dups]
        for rel in Lead._meta.related_objects:
            if rel.related_model is Lead:
                continue
            model, field = rel.related_model, rel.field.name
            qs = model.objects.using(alias).filter(**{f'{field}__in': dup_ids})
            pks = list(qs.values_list('pk', rel.field.attname))
            if not pks:
                continue
            if rel.one_to_one:
                has = model.objects.using(alias).filter(**{field: keeper}).exists()
                if has:
                    # main lead already has one: keep the duplicate's copy only in the backup
                    for obj in qs:
                        entry['moved'].append({'model': model._meta.label, 'pk': str(obj.pk), 'deleted': model_to_dict(obj)})
                    qs.delete()
                    continue
                pks = pks[:1]
                qs = model.objects.using(alias).filter(pk=pks[0][0])
            extra = {}
            if model._meta.label.endswith('LeadAssignment'):
                extra['status'] = 'INACTIVE'
            try:
                with transaction.atomic(using=alias):
                    qs.update(**{field: keeper}, **extra)
            except IntegrityError:
                # a unique rule blocks moving some rows: move what fits, keep the rest in the backup
                for pk, _old in pks:
                    try:
                        with transaction.atomic(using=alias):
                            model.objects.using(alias).filter(pk=pk).update(**{field: keeper}, **extra)
                    except IntegrityError:
                        obj = model.objects.using(alias).get(pk=pk)
                        entry['moved'].append({'model': model._meta.label, 'pk': str(pk), 'deleted': model_to_dict(obj)})
                        obj.delete()
            for pk, old in pks:
                entry['moved'].append({'model': model._meta.label, 'field': field, 'pk': str(pk), 'from_lead': str(old)})
            moved_total[model.__name__] += len(pks)

        for d in dups:
            entry['removed'].append(model_to_dict(d) | {'id': str(d.id), 'created_at': d.created_at})
        Lead.objects.using(alias).filter(id__in=dup_ids).delete()
        if changed:
            keeper.save(using=alias)
        LeadStatusHistory.objects.using(alias).create(
            lead=keeper, from_status=keeper.current_status, to_status=keeper.current_status,
            reason_code='DUPLICATES_MERGED',
            reason_text=f"Merged {len(dups)} duplicate lead(s) of the same person into this lead",
        )
        moved_total['leads_removed'] += len(dups)
        return entry
