"""
Class Video Bulk Import - day-wise workout video links from a flat Excel sheet.

One row = the video for one class type of one program on one date.

Template columns (header row, any order, case-insensitive):
  Date | Program | Class Type | Video Link | Video Name | Volume | Muscles | Equipment

- Program    = class category: Pilates / Bootcamp (also accepts "Sweat Pilates", category code)
- Class Type = Total / Stretch / Athletic / DTP / Foundation
- Date       = DD-MM-YYYY / YYYY-MM-DD / Excel date

Upsert key = (Date, Program, Class Type). An existing WOD library video for that key is
updated in place (never duplicated), and every class on that date of that program + type
gets the new link, except classes where the admin explicitly removed the video.
"""

import io
import datetime

import openpyxl
from openpyxl.styles import Font, PatternFill
from django.db import transaction

from .models_classes import ClassCategory, ClassOccurrence, ClassContentItem, ClassContentAssignment
from .models_wod import WorkoutContentItem
from .services_class_bulk_import import _parse_date

CLASS_TYPES = ['TOTAL', 'STRETCH', 'ATHLETIC', 'DTP', 'FOUNDATION']
INACTIVE_OCC_STATUSES = ['CANCELLED', 'DEACTIVATED']

_HEADER_ORDER = [
    ('class type', 'class_type'), ('type', 'class_type'), ('format', 'class_type'),
    ('video link', 'url'), ('video url', 'url'), ('youtube', 'url'), ('link', 'url'), ('url', 'url'),
    ('video name', 'name'), ('title', 'name'), ('name', 'name'),
    ('program', 'program'), ('category', 'program'),
    ('date', 'date'),
    ('volume', 'volume'), ('vol', 'volume'),
    ('muscle', 'muscles'), ('body', 'muscles'),
    ('equipment', 'equipment'), ('props', 'equipment'),
]


def wod_class_type(text):
    """Same type detection the class video resolver uses (views_classes._wod_ctype)."""
    u = (text or '').upper()
    if 'DTP' in u:
        return 'DTP'
    if 'FOUNDATION' in u:
        return 'FOUNDATION'
    if 'STRETCH' in u:
        return 'STRETCH'
    if 'ATHLETIC' in u:
        return 'ATHLETIC'
    if 'TOTAL' in u:
        return 'TOTAL'
    return ''


def _split_list(val):
    s = str(val or '').strip()
    if not s:
        return []
    return [p.strip() for p in s.replace(';', ',').split(',') if p.strip()]


def _categories(db_alias):
    """category code -> (code, name), plus a name/alias lookup."""
    cats = {}
    for c in ClassCategory.objects.using(db_alias).all():
        code = (c.code or '').strip().upper()
        if code:
            cats.setdefault(code, c)
    lookup = {}
    for code, c in cats.items():
        lookup[code.lower()] = code
        nm = (c.name or '').strip().lower()
        if nm:
            lookup.setdefault(nm, code)
            lookup.setdefault(nm.replace('sweat', '').strip(), code)
    return cats, lookup


def _wod_key_items(db_alias, date_str, cat_code, ctype):
    items = WorkoutContentItem.objects.using(db_alias).filter(
        raw_import_data__date=date_str, status='ACTIVE').order_by('created_at')
    out = []
    for it in items:
        rd = it.raw_import_data or {}
        if str(rd.get('category_code', '')).upper() != cat_code:
            continue
        if wod_class_type(rd.get('class_type') or rd.get('sheet') or it.movement_name) != ctype:
            continue
        out.append(it)
    return out


def matching_occurrences(db_alias, date, cat_code, ctype):
    """Classes on that date whose template is in the category and of that class type."""
    qs = ClassOccurrence.objects.using(db_alias).filter(
        occurrence_date=date,
        class_template__category__code__iexact=cat_code,
    ).exclude(status__in=INACTIVE_OCC_STATUSES).select_related('class_template')
    return [o for o in qs if wod_class_type(o.class_template.name if o.class_template else '') == ctype]


def stamp_occurrence_video(occ, wod_item, db_alias, org=None, method='SCHEDULED'):
    """Point one class at a WOD video (class link + Content Studio assignment).
    Skips classes where the admin explicitly removed the video. Returns True if changed."""
    if occ.online_join_url == '__NONE__' or occ.online_provider == 'NO_VIDEO':
        return False
    url = (wod_item.video_url or '').strip()
    if not url:
        return False
    changed = False
    if (occ.online_join_url or '').strip() != url or occ.online_provider != 'WOD_LIBRARY':
        occ.online_join_url = url
        occ.online_provider = 'WOD_LIBRARY'
        occ.save(using=db_alias, update_fields=['online_join_url', 'online_provider', 'updated_at'])
        changed = True
    org = org or wod_item.organization
    content_item = content_item_for_url(db_alias, org, url, wod_item.movement_name, wod_item.description)
    existing = ClassContentAssignment.objects.using(db_alias).filter(occurrence=occ).first()
    if existing is None or existing.content_item_id != content_item.id:
        ClassContentAssignment.objects.using(db_alias).update_or_create(
            occurrence=occ,
            defaults={'content_item': content_item, 'assignment_method': method, 'status': 'ACTIVE'})
        changed = True
    return changed


def restamp_for_template_change(occ, db_alias):
    """After a class changes to a different class template, replace its video with the
    WOD video of the new type for that date (or clear a stale link if there is none)."""
    if occ.online_join_url == '__NONE__' or occ.online_provider == 'NO_VIDEO':
        return
    tmpl = occ.class_template
    cat_code = (tmpl.category.code or '').upper() if (tmpl and tmpl.category) else ''
    ctype = wod_class_type(tmpl.name if tmpl else '')
    items = _wod_key_items(db_alias, occ.occurrence_date.strftime('%Y-%m-%d'), cat_code, ctype) \
        if (cat_code and ctype and occ.occurrence_date) else []
    if items:
        stamp_occurrence_video(occ, items[-1], db_alias)
        return
    # No video for the new type: drop the old type's link so the resolver falls back cleanly.
    if occ.online_join_url:
        occ.online_join_url = None
        occ.online_provider = None
        occ.save(using=db_alias, update_fields=['online_join_url', 'online_provider', 'updated_at'])
    ClassContentAssignment.objects.using(db_alias).filter(occurrence=occ).delete()


class ClassVideoBulkImportService:

    @classmethod
    def read_rows(cls, file_bytes):
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        ws = wb.worksheets[0]
        max_r, max_c = ws.max_row or 1, ws.max_column or 1
        header_row, col_map = None, {}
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
            if {'date', 'program', 'class_type', 'url'} <= set(m):
                header_row, col_map = r, m
                break
        if header_row is None:
            raise ValueError("No header row found. Expected columns: Date, Program, Class Type, Video Link.")

        def g(r, field):
            c = col_map.get(field)
            if not c:
                return ''
            v = ws.cell(r, c).value
            if v is None:
                return ''
            if field == 'url' and ws.cell(r, c).hyperlink is not None and ws.cell(r, c).hyperlink.target:
                return str(ws.cell(r, c).hyperlink.target).strip()
            return v if isinstance(v, (datetime.date, datetime.datetime, int, float)) else str(v).strip()

        rows = []
        for r in range(header_row + 1, max_r + 1):
            row = {f: g(r, f) for f in ['date', 'program', 'class_type', 'url', 'name', 'volume', 'muscles', 'equipment']}
            if not any(str(v).strip() for v in row.values()):
                continue
            row['_row'] = r
            rows.append(row)
        return rows

    @classmethod
    def resolve_and_validate(cls, rows, db_alias):
        cats, cat_lookup = _categories(db_alias)
        out, seen = [], {}
        for r in rows:
            errs = []
            dt = _parse_date(r.get('date'))
            if not dt:
                errs.append('invalid date')
            prog_raw = str(r.get('program') or '').strip().lower()
            cat_code = cat_lookup.get(prog_raw) or cat_lookup.get(prog_raw.replace('sweat', '').strip())
            if not cat_code:
                errs.append('program not found')
            ctype = wod_class_type(str(r.get('class_type') or ''))
            if not ctype:
                errs.append('class type must be Total/Stretch/Athletic/DTP/Foundation')
            url = str(r.get('url') or '').strip()
            if not url.lower().startswith(('http://', 'https://')):
                errs.append('invalid video link')
            vol = r.get('volume')
            vol_str = f"V{int(vol)}" if isinstance(vol, (int, float)) else str(vol or '').strip()

            key = (dt, cat_code, ctype)
            if not errs and key in seen:
                errs.append(f'same date/program/type as row {seen[key]}')
            elif not errs:
                seen[key] = r.get('_row')

            action, existing, classes = None, None, []
            if not errs:
                items = _wod_key_items(db_alias, dt.strftime('%Y-%m-%d'), cat_code, ctype)
                existing = items[-1] if items else None
                if existing is None:
                    action = 'create'
                elif (existing.video_url or '').strip() == url:
                    action = 'unchanged'
                else:
                    action = 'update'
                classes = matching_occurrences(db_alias, dt, cat_code, ctype)

            cat = cats.get(cat_code) if cat_code else None
            out.append({
                'row': r.get('_row'), 'ok': not errs, 'errors': errs,
                'date': dt, 'cat_code': cat_code, 'cat_name': (cat.name if cat else ''), 'class_type': ctype,
                'url': url, 'name': str(r.get('name') or '').strip(), 'volume': vol_str,
                'muscles': _split_list(r.get('muscles')), 'equipment': _split_list(r.get('equipment')),
                'action': action, 'existing': existing,
                'old_url': (existing.video_url if existing else ''),
                'classes': classes,
                'classes_to_change': sum(1 for o in classes
                                         if o.online_join_url != '__NONE__' and o.online_provider != 'NO_VIDEO'
                                         and (o.online_join_url or '').strip() != url),
                'date_disp': dt.strftime('%d-%m-%Y') if dt else str(r.get('date') or ''),
                'program_disp': (cat.name if cat else str(r.get('program') or '')),
                'type_disp': ctype.title() if ctype and ctype != 'DTP' else (ctype or str(r.get('class_type') or '')),
            })
        return out

    @classmethod
    def commit(cls, resolved, db_alias, org):
        res = {'created': 0, 'updated': 0, 'unchanged': 0, 'errors': 0, 'classes_updated': 0}
        with transaction.atomic(using=db_alias):
            for r in resolved:
                if not r['ok']:
                    res['errors'] += 1
                    continue
                dt, cat_code, ctype = r['date'], r['cat_code'], r['class_type']
                prog_word = cat_code.title()
                type_word = ctype if ctype == 'DTP' else ctype.title()
                title = r['name'] or f"Sweat {type_word} ({prog_word}) - {r['volume'] or dt.strftime('%Y-%m-%d')}"
                item = r['existing']
                raw = dict(item.raw_import_data or {}) if item else {}
                raw.update({
                    'date': dt.strftime('%Y-%m-%d'), 'class_type': ctype, 'category_code': cat_code,
                    'category_name': r['cat_name'], 'sheet': ctype, 'source': 'BULK_VIDEO_UPLOAD',
                })
                if r['volume']:
                    raw['volume'] = r['volume']
                if r['muscles']:
                    raw['muscles'] = r['muscles']
                if r['equipment']:
                    raw['equipment'] = r['equipment']
                if item is None:
                    item = WorkoutContentItem.objects.using(db_alias).create(
                        organization=org, movement_name=title[:255], video_provider='YOUTUBE',
                        video_url=r['url'], content_kind='MOVEMENT', is_wod_eligible=True,
                        classification_status='COMPLETE', status='ACTIVE', shot_date=dt,
                        raw_import_data=raw)
                    res['created'] += 1
                elif r['action'] == 'unchanged' and not (r['name'] or r['volume'] or r['muscles'] or r['equipment']):
                    res['unchanged'] += 1
                else:
                    item.video_url = r['url']
                    if r['name'] or r['volume']:
                        item.movement_name = title[:255]
                    item.shot_date = dt
                    item.raw_import_data = raw
                    item.save(using=db_alias)
                    res['updated' if r['action'] == 'update' else 'unchanged'] += 1
                for occ in matching_occurrences(db_alias, dt, cat_code, ctype):
                    if stamp_occurrence_video(occ, item, db_alias, org=org):
                        res['classes_updated'] += 1
        return res

    @classmethod
    def build_sample(cls, db_alias):
        cats, _ = _categories(db_alias)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Videos'
        headers = ['Date', 'Program', 'Class Type', 'Video Link', 'Video Name', 'Volume', 'Muscles', 'Equipment']
        ws.append(headers)
        today = datetime.date.today()
        ws.append([today.strftime('%d-%m-%Y'), 'Pilates', 'Total', 'https://youtu.be/XXXXXXXXXXX',
                   'Sweat Total (Pilates) - V1', 1, 'Core, Glutes', 'Mat, Ring'])
        ws.append([today.strftime('%d-%m-%Y'), 'Pilates', 'Stretch', 'https://youtu.be/YYYYYYYYYYY',
                   '', 2, 'Full Body', ''])
        ws.append([today.strftime('%d-%m-%Y'), 'Bootcamp', 'DTP', 'https://youtu.be/ZZZZZZZZZZZ',
                   '', 3, 'Legs', 'DB'])
        _style_header(ws, [12, 14, 14, 36, 30, 9, 24, 24])

        from .services_class_bulk_import import _lookup_sheet
        prog_names = [code.title() for code in sorted(cats)]
        types = [t if t == 'DTP' else t.title() for t in CLASS_TYPES]
        n = max(len(prog_names), len(types))
        _lookup_sheet(wb, 'Lookup - Programs & Types', ['Program (column B)', 'Class Type (column C)'],
                      [[prog_names[i] if i < len(prog_names) else '', types[i] if i < len(types) else ''] for i in range(n)],
                      [28, 30])
        hp = wb.create_sheet('Help')
        for line in [
            'Only the first sheet (Videos) is uploaded. The "Lookup" sheet is for help only.',
            'One row per date + program + class type. Required: Date, Program, Class Type, Video Link.',
            'If a video already exists for that date/program/type it is replaced, not added again, and all classes '
            'of that type on that date get the new link.',
            'Delete the example rows in the Videos sheet before uploading.',
        ]:
            hp.append([line])
        hp.column_dimensions['A'].width = 120
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()


def _style_header(ws, widths):
    fill = PatternFill('solid', fgColor='E8EEF7')
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = fill
    for i, w in enumerate(widths):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i + 1)].width = w
    ws.freeze_panes = 'A2'


def content_item_for_url(db_alias, org, url, title='', description=''):
    """One ClassContentItem per (organization, link). The same video is shared by the same class at every
    branch; older imports left duplicate rows, so reuse the oldest instead of get_or_create (which crashes)."""
    from .models_classes import ClassContentItem
    item = ClassContentItem.objects.using(db_alias).filter(
        organization=org, external_url=url).order_by('created_at').first()
    if item is None:
        item = ClassContentItem.objects.using(db_alias).create(
            organization=org, external_url=url, title=(title or '')[:255], description=description or '',
            content_type='VIDEO', status='ACTIVE')
    return item
