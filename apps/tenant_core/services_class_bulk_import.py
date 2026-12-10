"""
Class Schedule Bulk Import — ID-first (name-fallback) flat Excel importer.

A clean, deterministic importer for class occurrences. One row = one class session.
Resolution order for every reference is ID FIRST, then Name as a fallback — so a wrong
or duplicate name never creates the wrong class/branch/trainer.

Template columns (header row, any order, case-insensitive):
  Date | Branch Name | Branch ID | Class Name | Class ID | Trainer Name | Trainer ID | Start Time | End Time | Capacity

- Branch ID  = Branch UUID
- Class ID   = ClassTemplate UUID
- Trainer ID = TrainerProfile trainer_code (e.g. TR-0064) or TrainerProfile UUID
- Times in IST, 24h (06:30) or 12h with AM/PM; Date as DD-MM-YYYY / YYYY-MM-DD / Excel date.

Upsert: if a class already exists at the same branch + start time for the same program,
that class is UPDATED (class, end time, capacity, trainer) instead of adding a new one.
"""

import io
import re
import datetime
from datetime import timedelta, timezone as dtz

import openpyxl

from .models_org import Branch
from .models_classes import ClassTemplate, ClassOccurrence, ClassOccurrenceTrainer
from .models_workforce import TrainerProfile

UTC = dtz.utc
IST_OFFSET = timedelta(hours=5, minutes=30)  # stored times are true UTC; sheet times are IST

# header substring -> canonical field. Longer/ID keys are checked first so "branch id"
# wins over "branch".
_HEADER_ORDER = [
    ('branch id', 'branch_id'), ('branch code', 'branch_id'),
    ('class id', 'class_id'), ('class code', 'class_id'), ('template id', 'class_id'),
    ('trainer id', 'trainer_id'), ('trainer code', 'trainer_id'), ('coach id', 'trainer_id'),
    ('branch', 'branch_name'),
    ('class', 'class_name'), ('program', 'class_name'),
    ('trainer', 'trainer_name'), ('coach', 'trainer_name'),
    ('date', 'date'),
    ('start', 'start'), ('end', 'end'),
    ('trial capacity', 'trial_capacity'), ('trial cap', 'trial_capacity'), ('trials', 'trial_capacity'),
    ('capacity', 'capacity'), ('cap', 'capacity'),
]

_TIME_RE = re.compile(r'^\s*(\d{1,2})[:.\-](\d{2})\s*(am|pm)?\s*$', re.IGNORECASE)


def _trainer_name(tp):
    try:
        u = tp.employee_profile.user_profile.user
        return ((getattr(u, 'full_name', None) or f"{u.first_name} {u.last_name}").strip())
    except Exception:
        return ''


def _parse_date(val):
    if val is None or val == '':
        return None
    if isinstance(val, (datetime.datetime, datetime.date)):
        return datetime.date(val.year, val.month, val.day)
    s = str(val).strip()
    for fmt in ('%d-%m-%Y', '%d/%m/%Y', '%Y-%m-%d', '%d-%m-%y', '%d %b %Y', '%d %B %Y', '%m/%d/%Y'):
        try:
            return datetime.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _parse_time(val):
    """Return minutes-from-midnight (IST) or None. Accepts 24h or 12h with AM/PM; bare
    12h (no AM/PM) is taken literally in 24h."""
    if val is None or val == '':
        return None
    if isinstance(val, datetime.time):
        return val.hour * 60 + val.minute
    if isinstance(val, datetime.datetime):
        return val.hour * 60 + val.minute
    m = _TIME_RE.match(str(val))
    if not m:
        return None
    h, mn, ap = int(m.group(1)), int(m.group(2)), (m.group(3) or '').lower()
    if ap == 'pm' and h != 12:
        h += 12
    elif ap == 'am' and h == 12:
        h = 0
    if h > 23 or mn > 59:
        return None
    return h * 60 + mn


class ClassScheduleBulkImportService:

    @classmethod
    def read_rows(cls, file_bytes):
        """Parse the first sheet into a list of raw row dicts. Raises ValueError on a
        sheet with no recognisable header."""
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        ws = wb.worksheets[0]
        max_r, max_c = ws.max_row or 1, ws.max_column or 1

        # find header row (within first 8 rows) that has at least a date/branch/class signal
        header_row = None
        col_map = {}
        for r in range(1, min(max_r, 8) + 1):
            m = {}
            for c in range(1, max_c + 1):
                raw = ws.cell(r, c).value
                if raw is None:
                    continue
                txt = str(raw).strip().lower()
                for key, field in _HEADER_ORDER:
                    if key in txt and field not in m:
                        m[field] = c
                        break
            if ('date' in m) and ('branch_name' in m or 'branch_id' in m) and ('class_name' in m or 'class_id' in m):
                header_row, col_map = r, m
                break
        if header_row is None:
            raise ValueError("No header row found. Expected columns like Date, Branch ID/Name, Class ID/Name, Start Time, End Time.")

        def g(r, field):
            c = col_map.get(field)
            if not c:
                return ''
            v = ws.cell(r, c).value
            return '' if v is None else (v if isinstance(v, (datetime.date, datetime.time, int, float)) else str(v).strip())

        rows = []
        for r in range(header_row + 1, max_r + 1):
            row = {f: g(r, f) for f in ['date', 'branch_name', 'branch_id', 'class_name',
                                        'class_id', 'trainer_name', 'trainer_id', 'start', 'end', 'capacity',
                                        'trial_capacity']}
            if not any(str(v).strip() for v in row.values()):
                continue  # blank line
            row['_row'] = r
            rows.append(row)
        return rows

    @classmethod
    def resolve_and_validate(cls, rows, db_alias):
        branches = {str(b.id): b for b in Branch.objects.using(db_alias).all()}
        branch_by_name = {}
        # duplicate names exist (old INACTIVE copies): an ACTIVE branch wins the name
        for b in sorted(branches.values(), key=lambda x: 0 if (getattr(x, 'status', 'ACTIVE') or 'ACTIVE') == 'ACTIVE' else 1):
            branch_by_name.setdefault((b.name or '').strip().lower(), b)
        templates = {str(t.id): t for t in ClassTemplate.objects.using(db_alias).filter(status='ACTIVE')}
        tmpl_by_name = {}
        # several templates share a name (e.g. "Sweat Stretch"): the most-scheduled one wins
        usage = _template_usage(db_alias)
        for t in sorted(templates.values(), key=lambda x: -usage.get(x.id, 0)):
            tmpl_by_name.setdefault((t.name or '').strip().lower(), t)
        tr_by_id, tr_by_code, tr_by_name = {}, {}, {}
        for tp in TrainerProfile.objects.using(db_alias).filter(trainer_status='ACTIVE'):
            tr_by_id[str(tp.id)] = tp
            if getattr(tp, 'trainer_code', None):
                tr_by_code[tp.trainer_code.strip().lower()] = tp
            nm = _trainer_name(tp)
            if nm:
                tr_by_name.setdefault(nm.split()[0].lower(), tp)

        out = []
        for r in rows:
            errs = []
            # branch: ID first, name fallback
            br = branches.get(str(r.get('branch_id')).strip()) if r.get('branch_id') else None
            if not br and r.get('branch_name'):
                br = branch_by_name.get(str(r['branch_name']).strip().lower())
            if not br:
                errs.append('branch not found')
            # class: ID first, name fallback
            tmpl = templates.get(str(r.get('class_id')).strip()) if r.get('class_id') else None
            if not tmpl and r.get('class_name'):
                tmpl = tmpl_by_name.get(str(r['class_name']).strip().lower())
            if not tmpl:
                errs.append('class not found')
            # trainer: optional; ID(code/uuid) first, name fallback
            tp = None
            if r.get('trainer_id'):
                k = str(r['trainer_id']).strip().lower()
                tp = tr_by_id.get(k) or tr_by_code.get(k)
            if not tp and r.get('trainer_name'):
                tp = tr_by_name.get(str(r['trainer_name']).strip().split()[0].lower() if str(r['trainer_name']).strip() else '')
            trainer_requested = bool(str(r.get('trainer_id') or '').strip() or str(r.get('trainer_name') or '').strip())
            # date + times
            dt = _parse_date(r.get('date'))
            if not dt:
                errs.append('invalid date')
            st = _parse_time(r.get('start'))
            et = _parse_time(r.get('end'))
            if st is None:
                errs.append('invalid start time')
            if et is None:
                errs.append('invalid end time')
            if st is not None and et is not None and et <= st:
                errs.append('end not after start')
            # capacity
            cap = None
            try:
                cap = int(float(r['capacity'])) if str(r.get('capacity')).strip() else (tmpl.default_capacity if tmpl else None)
            except (ValueError, TypeError):
                cap = tmpl.default_capacity if tmpl else None
            # trial capacity (optional column; defaults to the template's configured
            # trial allowance so trials are enabled by default when the template allows them)
            try:
                _tc_raw = str(r.get('trial_capacity') or '').strip()
                tcap = int(float(_tc_raw)) if _tc_raw else (tmpl.default_trial_capacity if tmpl else 0)
            except (ValueError, TypeError):
                tcap = tmpl.default_trial_capacity if tmpl else 0
            start_utc = end_utc = None
            if dt and st is not None and et is not None:
                start_utc = datetime.datetime(dt.year, dt.month, dt.day, st // 60, st % 60, tzinfo=UTC) - IST_OFFSET
                end_utc = datetime.datetime(dt.year, dt.month, dt.day, et // 60, et % 60, tzinfo=UTC) - IST_OFFSET
            cap_given = bool(str(r.get('capacity') or '').strip())
            tcap_given = bool(str(r.get('trial_capacity') or '').strip())
            action, existing = None, None
            if not errs:
                existing, match_err = _find_existing(db_alias, br, tmpl, start_utc)
                if match_err:
                    errs.append(match_err)
                elif existing is None:
                    action = 'create'
                else:
                    booked = _active_bookings(db_alias, existing)
                    new_cap = cap if cap_given else existing.capacity
                    if new_cap is not None and booked > int(new_cap):
                        errs.append(f'capacity {new_cap} is below {booked} booked')
                    else:
                        cur_tr = _lead_trainer_id(db_alias, existing)
                        same = (existing.class_template_id == tmpl.id and existing.end_at == end_utc
                                and (not cap_given or existing.capacity == cap)
                                and (not tcap_given or existing.trial_capacity == tcap)
                                and (tp is None or cur_tr == tp.id))
                        action = 'unchanged' if same else 'update'
            out.append({
                'row': r.get('_row'),
                'action': action, 'existing': existing,
                'existing_class': (existing.class_template.name if existing and existing.class_template else ''),
                'cap_given': cap_given, 'tcap_given': tcap_given,
                'ok': not errs,
                'errors': errs,
                'branch': br, 'template': tmpl, 'trainer': tp,
                'date': dt, 'start_utc': start_utc, 'end_utc': end_utc, 'capacity': cap, 'trial_capacity': tcap,
                'trainer_requested': trainer_requested,
                'trainer_unresolved': trainer_requested and tp is None,
                # display
                'branch_name': br.name if br else str(r.get('branch_name') or r.get('branch_id') or ''),
                'class_name': tmpl.name if tmpl else str(r.get('class_name') or r.get('class_id') or ''),
                'trainer_name': _trainer_name(tp) if tp else (str(r.get('trainer_name') or '') if trainer_requested else ''),
                'start_disp': f"{st // 60:02d}:{st % 60:02d}" if st is not None else str(r.get('start') or ''),
                'end_disp': f"{et // 60:02d}:{et % 60:02d}" if et is not None else str(r.get('end') or ''),
                'date_disp': dt.strftime('%d-%m-%Y') if dt else str(r.get('date') or ''),
            })
        return out

    @classmethod
    def commit(cls, resolved, db_alias, actor=None):
        res = {'created': 0, 'updated': 0, 'unchanged': 0, 'duplicates': 0, 'errors': 0,
               'trainer_assigned': 0, 'trainer_conflict': 0, 'trainer_unresolved': 0}
        for r in resolved:
            if not r['ok']:
                res['errors'] += 1
                continue
            if r.get('action') == 'unchanged':
                res['unchanged'] += 1
                continue
            if r.get('action') == 'update' and r.get('existing') is not None:
                occ = r['existing']
                template_changed = occ.class_template_id != r['template'].id
                occ.class_template = r['template']
                occ.end_at = r['end_utc']
                fields = ['class_template', 'end_at', 'updated_at']
                if r.get('cap_given') and r['capacity']:
                    occ.capacity = int(r['capacity'])
                    fields.append('capacity')
                if r.get('tcap_given') and r.get('trial_capacity') is not None:
                    occ.trial_capacity = r['trial_capacity']
                    fields.append('trial_capacity')
                occ.save(using=db_alias, update_fields=fields)
                if template_changed:
                    try:
                        from .services_class_video_bulk_import import restamp_for_template_change
                        restamp_for_template_change(occ, db_alias)
                    except Exception:
                        pass
                res['updated'] += 1
                if r['trainer']:
                    if _set_lead_trainer(db_alias, occ, r['trainer']):
                        res['trainer_assigned'] += 1
                    else:
                        res['trainer_conflict'] += 1
                elif r['trainer_unresolved']:
                    res['trainer_unresolved'] += 1
                continue
            occ = ClassOccurrence.objects.using(db_alias).create(
                class_template=r['template'], branch=r['branch'], schedule_rule=None,
                occurrence_date=r['date'], start_at=r['start_utc'], end_at=r['end_utc'],
                delivery_mode='OFFLINE',
                capacity=int(r['capacity']) if r['capacity'] else r['template'].default_capacity,
                trial_capacity=r.get('trial_capacity') if r.get('trial_capacity') is not None else (r['template'].default_trial_capacity or 0),
                status='SCHEDULED', is_manual=True,
            )
            res['created'] += 1
            if r['trainer']:
                try:
                    ClassOccurrenceTrainer.objects.using(db_alias).create(
                        occurrence=occ, trainer_profile=r['trainer'], trainer_role='LEAD', status='ASSIGNED')
                    res['trainer_assigned'] += 1
                except Exception:
                    res['trainer_conflict'] += 1  # overlapping assignment, etc.
            elif r['trainer_unresolved']:
                res['trainer_unresolved'] += 1
        return res

    @classmethod
    def build_sample(cls, db_alias):
        """Sample workbook: the upload sheet with example rows + reference lists of real
        branches, classes and trainers (IDs to copy)."""
        from openpyxl.styles import Font, PatternFill
        usage = _template_usage(db_alias)
        b_usage = _branch_usage(db_alias)
        branches = sorted(Branch.objects.using(db_alias).filter(status='ACTIVE'),
                          key=lambda b: -b_usage.get(b.id, 0))
        branches = [b for b in branches if b_usage.get(b.id, 0)] or branches
        all_templates = list(ClassTemplate.objects.using(db_alias).filter(status='ACTIVE')
                             .select_related('program', 'category'))
        templates = sorted(all_templates, key=lambda t: -usage.get(t.id, 0))
        tr_usage = _trainer_usage(db_alias)
        trainers = sorted(TrainerProfile.objects.using(db_alias).filter(trainer_status='ACTIVE'),
                          key=lambda tp: -tr_usage.get(tp.id, 0))
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Classes'
        ws.append(['Date', 'Branch Name', 'Branch ID', 'Class Name', 'Class ID', 'Trainer Name',
                   'Trainer ID', 'Start Time', 'End Time', 'Capacity', 'Trial Capacity'])
        day = (datetime.date.today() + timedelta(days=1)).strftime('%d-%m-%Y')
        b0 = branches[0] if branches else None
        for i, (st, en) in enumerate([('07:00', '08:00'), ('20:00', '21:00')]):
            t = templates[i] if len(templates) > i else None
            tr = trainers[i] if len(trainers) > i else None
            ws.append([day, b0.name if b0 else 'Andheri West', str(b0.id) if b0 else '',
                       t.name if t else 'Sweat Total', str(t.id) if t else '',
                       _trainer_name(tr) if tr else '', (getattr(tr, 'trainer_code', '') or '') if tr else '',
                       st, en, (t.default_capacity if t else 10) or 10, (t.default_trial_capacity if t else 2) or 0])
        _style(ws, [12, 18, 38, 24, 38, 20, 12, 11, 11, 10, 13])

        # Lookup sheets: help only (never uploaded - only the first sheet is read).
        # One row per name: the system has several branches/classes with the same name;
        # the listed ID is the one in use, which is also what a name-only row resolves to.
        def _pick(items, name_of, score):
            best = {}
            for it in items:
                k = (name_of(it) or '').strip().lower()
                if k and (k not in best or score(it) > score(best[k])):
                    best[k] = it
            return sorted(best.values(), key=lambda it: (name_of(it) or '').strip().lower())

        _lookup_sheet(wb, 'Lookup - Branches', ['Branch Name', 'Branch ID'],
                      [[b.name, str(b.id)] for b in _pick(branches, lambda b: b.name, lambda b: b_usage.get(b.id, 0))],
                      [28, 40])
        _lookup_sheet(wb, 'Lookup - Classes', ['Class Name', 'Class ID', 'Program', 'Category', 'Default Capacity'],
                      [[t.name, str(t.id), t.program.name if t.program else '', t.category.name if t.category else '',
                        t.default_capacity]
                       for t in _pick(all_templates, lambda t: t.name,
                                      lambda t: (usage.get(t.id, 0), 1 if t.program_id else 0, 1 if t.category_id else 0))],
                      [30, 40, 22, 18, 16])
        tr_list = [t for t in trainers if tr_usage.get(t.id, 0)] or trainers
        _lookup_sheet(wb, 'Lookup - Trainers', ['Trainer Name', 'Trainer ID'],
                      [[_trainer_name(tp), getattr(tp, 'trainer_code', '') or str(tp.id)]
                       for tp in _pick(tr_list, _trainer_name, lambda tp: tr_usage.get(tp.id, 0))],
                      [28, 16])
        rn = wb.create_sheet('Help')
        for line in [
            'Only the first sheet (Classes) is uploaded. The "Lookup" sheets are for help only - copy IDs from them.',
            'One row per class session. Times are IST (24h like 20:00, or 8:00 PM).',
            'Branch, Class and Trainer: the ID is used first, the name if the ID is blank.',
            'If a class already exists at the same branch, date and start time for the same program, '
            'it is updated (class, end time, capacity, trainer) - not added again.',
            'Leave Capacity / Trial Capacity blank to keep the current value (or the class default for new ones).',
            'Delete the example rows in the Classes sheet before uploading.',
        ]:
            rn.append([line])
        rn.column_dimensions['A'].width = 120
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()


INACTIVE_OCC_STATUSES = ['CANCELLED', 'DEACTIVATED']


def _recent_occ(db_alias):
    since = datetime.date.today() - timedelta(days=30)
    return ClassOccurrence.objects.using(db_alias).filter(occurrence_date__gte=since)


def _template_usage(db_alias):
    from django.db.models import Count
    return dict(_recent_occ(db_alias).values_list('class_template_id').annotate(n=Count('id')))


def _branch_usage(db_alias):
    from django.db.models import Count
    return dict(_recent_occ(db_alias).values_list('branch_id').annotate(n=Count('id')))


def _trainer_usage(db_alias):
    from django.db.models import Count
    since = datetime.date.today() - timedelta(days=30)
    return dict(ClassOccurrenceTrainer.objects.using(db_alias)
                .filter(occurrence__occurrence_date__gte=since)
                .values_list('trainer_profile_id').annotate(n=Count('id')))


def _program_key(tmpl):
    if tmpl is None:
        return None
    if getattr(tmpl, 'program_id', None):
        return ('program', tmpl.program_id)
    if getattr(tmpl, 'category_id', None):
        return ('category', tmpl.category_id)
    return ('template', tmpl.id)


def _find_existing(db_alias, branch, tmpl, start_utc):
    """Existing active class at the same branch + start time for the same program.
    Returns (occurrence or None, error or None)."""
    if not (branch and tmpl and start_utc):
        return None, None
    cands = list(ClassOccurrence.objects.using(db_alias).filter(branch=branch, start_at=start_utc)
                 .exclude(status__in=INACTIVE_OCC_STATUSES).select_related('class_template'))
    key = _program_key(tmpl)
    same_prog = [o for o in cands if _program_key(o.class_template) == key]
    if len(same_prog) == 1:
        return same_prog[0], None
    if len(same_prog) > 1:
        exact = [o for o in same_prog if o.class_template_id == tmpl.id]
        if len(exact) == 1:
            return exact[0], None
        return None, f'{len(same_prog)} classes of this program already at this time - fix in the calendar'
    return None, None


def _active_bookings(db_alias, occ):
    from .models_bookings import Booking
    return Booking.objects.using(db_alias).filter(
        occurrence=occ, status__in=['CONFIRMED', 'RESERVED']).count()


def _lead_trainer_id(db_alias, occ):
    a = (ClassOccurrenceTrainer.objects.using(db_alias)
         .filter(occurrence=occ, trainer_role='LEAD').exclude(status__in=['CANCELLED', 'REPLACED']).first())
    return a.trainer_profile_id if a else None


def _set_lead_trainer(db_alias, occ, tp):
    try:
        a = (ClassOccurrenceTrainer.objects.using(db_alias)
             .filter(occurrence=occ, trainer_role='LEAD').exclude(status__in=['CANCELLED', 'REPLACED']).first())
        if a:
            if a.trainer_profile_id != tp.id:
                a.trainer_profile = tp
                a.save(using=db_alias, update_fields=['trainer_profile'])
        else:
            ClassOccurrenceTrainer.objects.using(db_alias).create(
                occurrence=occ, trainer_profile=tp, trainer_role='LEAD', status='ASSIGNED')
        return True
    except Exception:
        return False


LOOKUP_BANNER = 'Lookup list for help only - copy the ID you need into the upload sheet. This sheet is NOT uploaded.'


def _lookup_sheet(wb, title, headers, rows, widths):
    """A help-only sheet: a banner row saying so, then the header and rows."""
    from openpyxl.styles import Font, PatternFill
    ws = wb.create_sheet(title)
    ws.append([LOOKUP_BANNER])
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max(len(headers), 2))
    ws['A1'].font = Font(italic=True, bold=True, color='7A4B00')
    ws['A1'].fill = PatternFill('solid', fgColor='FFF4CC')
    ws.append(headers)
    hdr_fill = PatternFill('solid', fgColor='E8EEF7')
    for c in ws[2]:
        c.font = Font(bold=True)
        c.fill = hdr_fill
    for r in rows:
        ws.append(r)
    for i, w in enumerate(widths):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i + 1)].width = w
    ws.freeze_panes = 'A3'
    return ws


def _style(ws, widths):
    from openpyxl.styles import Font, PatternFill
    fill = PatternFill('solid', fgColor='E8EEF7')
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = fill
    for i, w in enumerate(widths):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i + 1)].width = w
    ws.freeze_panes = 'A2'
