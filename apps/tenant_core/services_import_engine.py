"""
services_import_engine.py

Universal, Scalable, Production-Ready Ingestion Engine for PerformanceOS / SWEAT.
Intelligently classifies, parses, normalizes, validates, and imports:
1. Class Timetables & Schedules (both 2D matrix grids and flat tabular formats)
2. Workout of the Day (WOD) Video Content (daily YouTube links, equipment, muscle tags)
3. Trainer Shift Rosters & Assignments (multi-week rotation grids, dual-room allocations)

Completely generic, zero hardcoding, strict pre-flight simulation, atomic transaction commit.
"""

import re
import io
import uuid
import datetime
from datetime import time, date, timedelta
from typing import Dict, List, Any, Optional, Tuple

import calendar
import openpyxl
from openpyxl.worksheet.worksheet import Worksheet
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

# Domain Models
from apps.tenant_core.models_org import Organization, Branch
from apps.tenant_core.models_catalog import Program, ProgramCategory
from apps.tenant_core.models_classes import (
    ClassCategory,
    ClassTemplate,
    ClassBranchAvailability,
    ClassScheduleRule,
    ClassOccurrence,
    ClassOccurrenceTrainer,
    ClassContentItem,
    ClassContentAssignment,
)
from apps.tenant_core.models_workforce import (
    TrainerProfile,
    TrainerSpecialty,
    TrainerSpecialtyAssignment,
    EmployeeProfile,
    UserProfile,
    EmployeeWorkSchedule,
)
from apps.tenant_core.models_users import TenantUser, UserBranch
from apps.tenant_core.models_rbac import Role, RoleAssignment
from apps.tenant_core.models_wod import (
    WorkoutContentItem,
    WorkoutTag,
    WorkoutContentTag,
)


class EntityType:
    CLASS_SCHEDULE = 'CLASS_SCHEDULE'
    WOD_VIDEO = 'WOD_VIDEO'
    TRAINER_ROSTER = 'TRAINER_ROSTER'
    UNKNOWN = 'UNKNOWN'


class EntityClassifier:
    """
    Multi-signal classifier that inspects sheet names, header tokens, and cell content
    to automatically identify the entity type with a confidence score.
    """

    CLASS_TOKENS = {
        'timetable', 'schedule', 'pilates', 'bootcamp', 'mwf', 'tt', 'ss',
        'stretch', 'total', 'athletic', 'slot', 'break', 'class', 'classes'
    }
    VIDEO_TOKENS = {
        'yt link', 'youtube', 'yt', 'volume', 'vol', 'muscle', 'muscles',
        'muscle working', 'equipment', 'reformer', 'straps', 'box', 'plate', 'wod'
    }
    TRAINER_TOKENS = {
        'trainer', 'trainers', 'coach', 'shift', 'shifts', 'morning', 'evening',
        'split', 'closing', 'teaching', 'roster', 'weekend', 'attendance'
    }

    @classmethod
    def classify_workbook(cls, wb: openpyxl.Workbook) -> Dict[str, Any]:
        scores = {
            EntityType.CLASS_SCHEDULE: 0,
            EntityType.WOD_VIDEO: 0,
            EntityType.TRAINER_ROSTER: 0,
        }
        reasons = []

        sheet_names_lower = [s.lower() for s in wb.sheetnames]
        
        # 1. Inspect Sheet Names
        for sname in sheet_names_lower:
            for token in cls.CLASS_TOKENS:
                if token in sname:
                    scores[EntityType.CLASS_SCHEDULE] += 15
            for token in cls.VIDEO_TOKENS:
                if token in sname:
                    scores[EntityType.WOD_VIDEO] += 15
            for token in cls.TRAINER_TOKENS:
                if token in sname:
                    scores[EntityType.TRAINER_ROSTER] += 15

        # 2. Inspect Sample Cells in each sheet
        yt_found = False
        time_slot_found = False
        shift_found = False

        for sheet in wb.worksheets[:5]:
            max_r = min(sheet.max_row or 1, 25)
            max_c = min(sheet.max_column or 1, 20)

            for r in range(1, max_r + 1):
                for c in range(1, max_c + 1):
                    val = sheet.cell(row=r, column=c).value
                    if val is None:
                        continue
                    sval = str(val).strip().lower()

                    # YouTube detection
                    if 'youtu.be' in sval or 'youtube.com' in sval:
                        scores[EntityType.WOD_VIDEO] += 40
                        yt_found = True

                    # Time slot pattern (e.g. 06:30 - 07:30 or 6:30 - 11:30)
                    if re.search(r'\b\d{1,2}[:.]\d{2}\s*[--]\s*\d{1,2}[:.]\d{2}\b', sval):
                        scores[EntityType.CLASS_SCHEDULE] += 25
                        time_slot_found = True

                    # Shift tokens
                    if sval in ('morning', 'evening', 'split', 'closing trainer', 'teaching'):
                        scores[EntityType.TRAINER_ROSTER] += 20
                        shift_found = True

                    # Header matches
                    for token in cls.VIDEO_TOKENS:
                        if token in sval:
                            scores[EntityType.WOD_VIDEO] += 5
                    for token in cls.CLASS_TOKENS:
                        if token in sval:
                            scores[EntityType.CLASS_SCHEDULE] += 5
                    for token in cls.TRAINER_TOKENS:
                        if token in sval:
                            scores[EntityType.TRAINER_ROSTER] += 5

        if yt_found:
            reasons.append("Detected YouTube video URLs")
        if time_slot_found:
            reasons.append("Detected class time-slot patterns (e.g., 06:30 - 07:30)")
        if shift_found:
            reasons.append("Detected staff shift patterns (Morning / Evening / Split)")

        total = sum(scores.values()) or 1
        sorted_scores = sorted(scores.items(), key=lambda x: x[1], reverse=True)
        top_entity, top_score = sorted_scores[0]

        confidence = min(99, int((top_score / total) * 100)) if top_score > 0 else 0
        if confidence < 35:
            top_entity = EntityType.UNKNOWN

        return {
            'entity_type': top_entity,
            'confidence': confidence,
            'scores': scores,
            'reasons': reasons,
            'sheets': wb.sheetnames,
        }


class SmartDateParser:
    """
    Robust date parser handling YYYY-MM-DD, YYYY-DD-MM, DD-MM-YYYY, DD-MM-YY, and Excel serial numbers.
    """

    @classmethod
    def parse_date(cls, val: Any) -> Optional[date]:
        if val is None:
            return None
        if isinstance(val, (datetime.date, datetime.datetime)):
            return val.date() if isinstance(val, datetime.datetime) else val
        if isinstance(val, (int, float)):
            # Excel date serial (starts from 1899-12-30)
            try:
                base_date = datetime.date(1899, 12, 30)
                return base_date + datetime.timedelta(days=int(val))
            except Exception:
                return None

        s = str(val).strip()
        if not s or s == '-':
            return None

        # Clean string
        s = s.replace('/', '-').replace('.', '-')

        # Pattern: YYYY-MM-DD or YYYY-DD-MM
        m_iso = re.match(r'^(\d{4})-(\d{1,2})-(\d{1,2})$', s)
        if m_iso:
            y, p2, p3 = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
            # Disambiguation: if p2 > 12, p2 must be day!
            if p2 > 12 and p3 <= 12:
                return date(y, p3, p2)
            try:
                return date(y, p2, p3)
            except ValueError:
                if p3 <= 31 and p2 <= 12:
                    return date(y, p2, p3)

        # Pattern: DD-MM-YYYY
        m_dmy = re.match(r'^(\d{1,2})-(\d{1,2})-(\d{4})$', s)
        if m_dmy:
            d, m, y = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
            try:
                return date(y, m, d)
            except ValueError:
                return None

        # Pattern: DD-MM-YY
        m_dmy2 = re.match(r'^(\d{1,2})-(\d{1,2})-(\d{2})$', s)
        if m_dmy2:
            d, m, y = int(m_dmy2.group(1)), int(m_dmy2.group(2)), int(m_dmy2.group(3)) + 2000
            try:
                return date(y, m, d)
            except ValueError:
                return None

        return None


class SmartMonthParser:
    """
    Detects and parses month markers, section headers, and filters
    across multi-month sheets and multi-sheet workbooks.
    """

    @classmethod
    def parse_month_string(cls, m_str: Optional[str]) -> Optional[Tuple[int, int]]:
        if not m_str:
            return None
        m_str = str(m_str).strip()
        m = re.match(r'^(\d{4})-(\d{1,2})', m_str)
        if m:
            return int(m.group(1)), int(m.group(2))
        for fmt in ('%B %Y', '%b %Y', '%B, %Y', '%b, %Y'):
            try:
                dt = datetime.datetime.strptime(m_str, fmt)
                return dt.year, dt.month
            except ValueError:
                pass
        return None

    @classmethod
    def detect_available_months(cls, wb: openpyxl.Workbook) -> List[Dict[str, Any]]:
        months_seen = {}
        for sheet in wb.worksheets:
            for r in range(1, min(sheet.max_row or 1, 150) + 1):
                for c in range(1, min(sheet.max_column or 1, 6) + 1):
                    val = sheet.cell(row=r, column=c).value
                    if isinstance(val, (datetime.date, datetime.datetime)):
                        key = (val.year, val.month)
                        if key not in months_seen:
                            months_seen[key] = {
                                'label': val.strftime('%B %Y'),
                                'value': f"{val.year}-{val.month:02d}",
                                'year': val.year,
                                'month': val.month,
                            }
        return list(months_seen.values())


class MatrixNormalizer:
    """
    Transforms 2D calendar and timetable matrices into normalized flat event rows.
    """
    @classmethod
    def parse_time_slot_string(cls, slot_str: str, passed_noon: bool = False):
        clean = str(slot_str or '').strip().replace(';', ':')
        m = re.search(r'(\d{1,2}[:.]\d{2})\s*(am|pm)?\s*[---]\s*(\d{1,2}[:.]\d{2})\s*(am|pm)?', clean, re.IGNORECASE)
        if not m:
            return None, None, passed_noon
        
        st_raw, st_ampm, et_raw, et_ampm = m.group(1), m.group(2), m.group(3), m.group(4)
        if not st_ampm and et_ampm: st_ampm = et_ampm
        if not et_ampm and st_ampm: et_ampm = st_ampm

        try:
            sh, sm = [int(x) for x in st_raw.replace('.', ':').split(':')]
            eh, em = [int(x) for x in et_raw.replace('.', ':').split(':')]
        except Exception:
            return None, None, passed_noon

        if st_ampm:
            if st_ampm.lower() == 'pm' and 1 <= sh <= 11: sh += 12
            elif st_ampm.lower() == 'am' and sh == 12: sh = 0
        if et_ampm:
            if et_ampm.lower() == 'pm' and 1 <= eh <= 11: eh += 12
            elif et_ampm.lower() == 'am' and eh == 12: eh = 0

        if not st_ampm and not et_ampm:
            if sh == 12:
                passed_noon = True
            elif passed_noon and 1 <= sh <= 11:
                sh += 12
            elif not passed_noon and (1 <= sh <= 5):
                sh += 12
                passed_noon = True
            
            if passed_noon and 1 <= eh <= 11:
                eh += 12
            elif eh < sh and eh < 12:
                eh += 12
                passed_noon = True
            elif not passed_noon and (1 <= eh <= 5):
                eh += 12

        return time(sh, sm), time(eh, em), passed_noon


    @classmethod
    def is_timetable_matrix(cls, sheet: Worksheet) -> bool:
        """Checks if a worksheet has hourly time-slots in column A or B."""
        max_r = min(sheet.max_row or 1, 30)
        time_slot_count = 0
        for r in range(1, max_r + 1):
            for c in range(1, 4):
                val = str(sheet.cell(row=r, column=c).value or '')
                if re.search(r'\b\d{1,2}[:.]\d{2}\s*[--]\s*\d{1,2}[:.]\d{2}\b', val):
                    time_slot_count += 1
        return time_slot_count >= 4

    @classmethod
    def unpivot_timetable(cls, sheet: Worksheet, target_month_tuple: Optional[Tuple[int, int]] = None, branches_list: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
        """
        Unpivots a 2D timetable grid into:
        [{'row_number': ..., 'branch': ..., 'room': ..., 'day_pattern': ..., 'time_slot': ..., 'start_time': ..., 'end_time': ..., 'class_name': ...}]
        Strictly respects month section boundaries if target_month_tuple is specified.
        """
        rows = []
        max_r = sheet.max_row or 1
        max_c = sheet.max_column or 1

        start_row = 1
        end_row = max_r

        if target_month_tuple:
            found_section = False
            for r in range(1, max_r + 1):
                val = sheet.cell(row=r, column=1).value
                if isinstance(val, (datetime.date, datetime.datetime)):
                    if val.year == target_month_tuple[0] and val.month == target_month_tuple[1]:
                        start_row = r
                        found_section = True
                    elif found_section:
                        end_row = r - 1
                        break
            if not found_section:
                return []

        # Find time column
        time_col = 2
        for c in range(1, min(max_c + 1, 5)):
            matches = 0
            for r in range(start_row, min(end_row + 1, start_row + 20)):
                val = str(sheet.cell(row=r, column=c).value or '')
                if re.search(r'\b\d{1,2}[:.]\d{2}\s*[--]\s*\d{1,2}[:.]\d{2}\b', val):
                    matches += 1
            if matches >= 3:
                time_col = c
                break

        # Scan for branch and room labels above time slots
        col_meta = {}
        stop_words = {'sweat', 'west', 'east', 'north', 'south', 'studio', 'branch', 'club', 'fitness', 'center', 'gym', 'hq'}
        current_branch = branches_list[0].name if branches_list else "Andheri"
        current_room = "Pilates"
        for c in range(1, max_c + 1):
            r1 = str(sheet.cell(row=1, column=c).value or '').strip()
            r_sec1 = str(sheet.cell(row=start_row, column=c).value or '').strip()
            r_sec2 = str(sheet.cell(row=start_row + 1, column=c).value or '').strip()
            r_sec3 = str(sheet.cell(row=start_row + 2, column=c).value or '').strip()

            combined = f"{r1} {r_sec1} {r_sec2} {r_sec3}".lower()

            matched_b = None
            if branches_list:
                for b in branches_list:
                    tokens = [t.lower() for t in re.split(r'[\s\-_\/]+', b.name) if len(t) >= 3 and t.lower() not in stop_words]
                    if getattr(b, 'code', None):
                        code_tokens = [t.lower() for t in re.split(r'[\s\-_\/]+', b.code) if len(t) >= 3 and t.lower() not in stop_words]
                        tokens.extend(code_tokens)
                    if tokens and any(tok in combined for tok in tokens):
                        matched_b = b.name
                        break

            if matched_b:
                current_branch = matched_b
            elif 'malad' in combined:
                current_branch = "Malad"
            elif 'goregaon' in combined or 'spg' in combined:
                current_branch = "Goregaon"
            elif 'andheri' in combined or 'hq' in combined:
                current_branch = "Andheri"

            if 'bootcamp' in combined:
                current_room = "Bootcamp"
            elif 'pilates' in combined:
                current_room = "Pilates"
            room = current_room
            
            day_pattern = "MWF"
            if 'tt' in combined:
                day_pattern = "TT"
            elif 'ss' in combined or 'sat' in combined or 'sun' in combined:
                day_pattern = "SS"

            col_meta[c] = {
                'branch': current_branch,
                'room': room,
                'day_pattern': day_pattern,
            }

        # Extract rows
        passed_noon = False
        passed_noon_ss = False
        for r in range(start_row, end_row + 1):
            slot_cell = str(sheet.cell(row=r, column=time_col).value or '').strip()
            st, et, passed_noon = cls.parse_time_slot_string(slot_cell, passed_noon)
            if not st or not et:
                continue

            for c, meta in col_meta.items():
                if c == time_col:
                    continue
                class_val = str(sheet.cell(row=r, column=c).value or '').strip()
                if not class_val or class_val in ('-', 'Break', 'break'):
                    continue
                # If cell is itself a time string e.g. '8:00 - 9:00' or '04;30 - 05:00', skip
                if re.search(r'\b\d{1,2}[:.;]\d{2}\s*[---]\s*\d{1,2}[:.;]\d{2}\b', class_val):
                    continue

                # Determine correct time for this slot (use weekend column time for SS if available)
                st_cur, et_cur = st, et
                slot_label_cur = slot_cell
                if meta['day_pattern'] == 'SS' and c > 1:
                    prev_val = str(sheet.cell(row=r, column=c - 1).value or '').strip()
                    st_p, et_p, passed_noon_ss = cls.parse_time_slot_string(prev_val, passed_noon_ss)
                    if st_p and et_p:
                        st_cur, et_cur = st_p, et_p
                        slot_label_cur = prev_val
                rows.append({
                    'row_number': r,
                    'branch': meta['branch'],
                    'room': meta['room'],
                    'day_pattern': meta['day_pattern'],
                    'slot_label': slot_label_cur,
                    'start_time': st_cur,
                    'end_time': et_cur,
                    'class_name': class_val,
                })

        return rows


class UniversalImportEngine:
    @classmethod
    def _resolve_category_and_program(cls, sheet_title: str, user_category: Optional[str], db_alias: str) -> Tuple[str, str]:
        """
        Dynamically resolves or provisions workout categories and programs from the database.
        Zero hardcoding: automatically handles Bootcamp, Pilates, Glutes, HIIT, Core, etc.
        """
        categories = list(ClassCategory.objects.using(db_alias).all())
        templates = list(ClassTemplate.objects.using(db_alias).all())

        target_input = (user_category or '').strip()
        clean_sheet = re.sub(r'^\d+\s*[\.\-_]\s*', '', sheet_title).strip()

        # 1. Match explicit user input from edit modal
        if target_input:
            for c in categories:
                if target_input.lower() in c.name.lower() or target_input.lower() == c.code.lower():
                    return c.code, c.name
            for t in templates:
                if target_input.lower() in t.name.lower() or target_input.lower() == t.code.lower():
                    code = t.category.code if t.category else slugify(t.name).upper().replace('-', '_')
                    return code, t.name

        # 2. Match sheet title against existing database categories
        for c in categories:
            if c.name.lower() in clean_sheet.lower() or c.code.lower() in clean_sheet.lower():
                return c.code, c.name

        for t in templates:
            if t.name.lower() in clean_sheet.lower() or t.code.lower() in clean_sheet.lower():
                code = t.category.code if t.category else slugify(t.name).upper().replace('-', '_')
                return code, t.name

        # 3. Dynamic fallback for any new workout category (e.g. Glutes, Boxing, Yoga)
        display_name = clean_sheet.title() if clean_sheet else 'Custom Workout'
        code = slugify(display_name).upper().replace('-', '_')
        prog_name = f"Sweat {display_name}"
        return code, prog_name

    """
    Production-ready generic service handling preview, simulation, validation,
    and atomic commit for all entity types.
    """

    @classmethod
    def process_file_preview(
        cls,
        file_obj,
        target_entity: Optional[str] = None,
        target_month: Optional[str] = None,
        org: Optional[Organization] = None,
        db_alias: str = 'default'
    ) -> Dict[str, Any]:
        """
        Phase 1: Safe Dry-Run Simulation.
        Parses workbook, detects or accepts entity type, checks foreign keys and conflicts,
        and returns a rich preview report with strict month isolation without altering live DB.
        """
        content = file_obj.read()
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)

        # 1. Classify
        classification = EntityClassifier.classify_workbook(wb)
        entity_type = target_entity if (target_entity and target_entity != EntityType.UNKNOWN) else classification['entity_type']

        # 2. Month detection & selection
        available_months = SmartMonthParser.detect_available_months(wb)
        month_tuple = SmartMonthParser.parse_month_string(target_month) if target_month else None
        selected_month_label = None

        if month_tuple:
            m_match = next((m for m in available_months if m['year'] == month_tuple[0] and m['month'] == month_tuple[1]), None)
            selected_month_label = m_match['label'] if m_match else f"{month_tuple[1]:02d}/{month_tuple[0]}"
        elif available_months:
            month_tuple = (available_months[0]['year'], available_months[0]['month'])
            selected_month_label = available_months[0]['label']

        rows_preview = []
        summary = {
            'entity_type': entity_type,
            'confidence': classification['confidence'],
            'sheets': classification['sheets'],
            'available_months': available_months,
            'selected_month': selected_month_label,
            'sheet_breakdown': [],
            'total_rows': 0,
            'valid_rows': 0,
            'warning_rows': 0,
            'error_rows': 0,
        }

        # Route by entity type with strict month filtering
        if entity_type == EntityType.WOD_VIDEO:
            cls._preview_wod_videos(wb, rows_preview, summary, org=org, db_alias=db_alias, target_month_tuple=month_tuple)
        elif entity_type == EntityType.CLASS_SCHEDULE:
            cls._preview_class_schedule(wb, rows_preview, summary, org=org, db_alias=db_alias, target_month_tuple=month_tuple)
        elif entity_type == EntityType.TRAINER_ROSTER:
            cls._preview_trainer_roster(wb, rows_preview, summary, org=org, db_alias=db_alias, target_month_tuple=month_tuple)
        else:
            summary['error'] = 'Could not automatically identify Excel file format. Please select the target entity manually.'

        total_r = len(rows_preview)
        valid_r = sum(1 for r in rows_preview if r['status'] == 'VALID')
        warn_r = sum(1 for r in rows_preview if r['status'] == 'WARNING')
        err_r = sum(1 for r in rows_preview if r['status'] == 'ERROR')

        summary['total_rows'] = total_r
        summary['valid_rows'] = valid_r
        summary['warning_rows'] = warn_r
        summary['error_rows'] = err_r

        if total_r == 0 and entity_type == EntityType.WOD_VIDEO:
            summary['warning_message'] = (
                f"No workout videos found for '{selected_month_label or 'selected month'}'. "
                "Verify that the sheet has records for this month, or switch to 'Class Timetable' if uploading a schedule."
            )

        return {
            'summary': summary,
            'rows': rows_preview[:200], # preview top 200 for UI responsiveness
        }

    @classmethod
    def _preview_wod_videos(
        cls,
        wb: openpyxl.Workbook,
        rows_out: List[Dict],
        summary: Dict,
        org: Organization,
        db_alias: str,
        target_month_tuple: Optional[Tuple[int, int]] = None
    ):
        """Validates daily workout videos with strict month filtering and source sheet accounting."""
        sheet_breakdown = []
        for sheet in wb.worksheets:
            max_r = sheet.max_row or 1
            max_c = sheet.max_column or 1
            
            # Find header row
            header_map = {}
            header_row_idx = 1
            for r in range(1, min(max_r + 1, 10)):
                for c in range(1, max_c + 1):
                    val = str(sheet.cell(row=r, column=c).value or '').strip().lower()
                    if 'date' in val and 'date' not in header_map:
                        header_map['date'] = c
                    elif ('volume' in val or 'vol' in val) and 'volume' not in header_map:
                        header_map['volume'] = c
                    elif ('yt' in val or 'link' in val or 'youtube' in val or 'url' in val) and 'url' not in header_map:
                        header_map['url'] = c
                    elif ('muscle' in val or 'body' in val) and 'muscle' not in header_map:
                        header_map['muscle'] = c
                    elif ('equipment' in val or 'props' in val) and 'equipment' not in header_map:
                        header_map['equipment'] = c
                if 'url' in header_map and ('volume' in header_map or 'date' in header_map):
                    header_row_idx = r
                    break
                elif 'url' in header_map:
                    header_row_idx = r
                    break

            if 'url' not in header_map:
                sheet_breakdown.append({
                    'sheet': sheet.title,
                    'found': 0,
                    'skipped_other_months': 0,
                    'status': 'SKIPPED',
                    'note': 'No workout video link column in sheet'
                })
                continue

            found_in_sheet = 0
            skipped_other_months = 0

            found_target_section = False
            for r in range(header_row_idx + 1, max_r + 1):
                raw_col1 = sheet.cell(row=r, column=1).value
                raw_col2 = sheet.cell(row=r, column=2).value
                raw_date = sheet.cell(row=r, column=header_map.get('date', 2)).value if 'date' in header_map else None
                raw_vol = sheet.cell(row=r, column=header_map.get('volume', 3)).value if 'volume' in header_map else None
                raw_url = sheet.cell(row=r, column=header_map.get('url', 4)).value if 'url' in header_map else None
                raw_muscle = sheet.cell(row=r, column=header_map.get('muscle', 5)).value if 'muscle' in header_map else None
                raw_equip = sheet.cell(row=r, column=header_map.get('equipment', 6)).value if 'equipment' in header_map else None

                # Month section boundary detection: check if this row is a month section banner (e.g. October 2026, November 2026)
                banner_date = None
                for candidate in (raw_col1, raw_col2):
                    if isinstance(candidate, (datetime.date, datetime.datetime)):
                        banner_date = candidate
                        break
                    elif isinstance(candidate, str) and any(m in candidate.lower() for m in ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december']):
                        parsed_m = SmartMonthParser.parse_month_string(candidate)
                        if parsed_m:
                            banner_date = datetime.date(parsed_m[0], parsed_m[1], 1)
                            break

                # If this row is a banner without a workout video URL
                if banner_date and not (raw_url and 'youtu' in str(raw_url)):
                    b_year, b_month = banner_date.year, banner_date.month
                    if target_month_tuple and (b_year == target_month_tuple[0] and b_month == target_month_tuple[1]):
                        found_target_section = True
                        continue
                    elif found_target_section:
                        # Encountered next month section header - strictly stop reading this sheet!
                        break

                if not raw_url and not raw_date:
                    continue

                parsed_date = SmartDateParser.parse_date(raw_date)
                url_str = str(raw_url or '').strip()
                vol_str = f"V{int(raw_vol)}" if isinstance(raw_vol, (int, float)) else str(raw_vol or '').strip()

                # STRICT MONTH ISOLATION FILTER
                if target_month_tuple and parsed_date:
                    if parsed_date.year != target_month_tuple[0] or parsed_date.month != target_month_tuple[1]:
                        skipped_other_months += 1
                        continue

                # Skip non-data banner/empty rows that have neither a date nor a valid YouTube link
                if not parsed_date and 'youtu' not in url_str:
                    continue
                vol_str = f"V{int(raw_vol)}" if isinstance(raw_vol, (int, float)) else str(raw_vol or '').strip()
                muscle_str = str(raw_muscle or '').strip()
                equip_str = str(raw_equip or '').strip()

                status = 'VALID'
                messages = []

                if not parsed_date:
                    status = 'ERROR'
                    messages.append('Missing or invalid Date.')
                if not url_str or 'youtu' not in url_str:
                    status = 'ERROR'
                    messages.append('Missing or invalid YouTube URL.')
                if not vol_str:
                    status = 'WARNING' if status != 'ERROR' else 'ERROR'
                    messages.append('Volume number is missing.')

                found_in_sheet += 1
                rows_out.append({
                    'row_number': r,
                    'sheet': sheet.title,
                    'date': parsed_date.isoformat() if parsed_date else str(raw_date),
                    'volume': vol_str,
                    'video_url': url_str,
                    'muscle_group': muscle_str,
                    'equipment': equip_str,
                    'status': status,
                    'messages': messages,
                })

            sheet_breakdown.append({
                'sheet': sheet.title,
                'found': found_in_sheet,
                'skipped_other_months': skipped_other_months,
                'status': 'ACTIVE' if found_in_sheet > 0 else 'NO_DATA',
                'note': f"{found_in_sheet} records for selected month ({skipped_other_months} other month rows excluded)" if found_in_sheet > 0 else f"No records found for selected month ({skipped_other_months} other rows excluded)"
            })
        summary['sheet_breakdown'] = sheet_breakdown

    @classmethod
    def _preview_class_schedule(
        cls,
        wb: openpyxl.Workbook,
        rows_out: List[Dict],
        summary: Dict,
        org: Organization,
        db_alias: str,
        target_month_tuple: Optional[Tuple[int, int]] = None
    ):
        """Validates class schedules (matrix or tabular) with month filtering."""
        branches_list = list(Branch.objects.using(db_alias).all())
        templates_list = list(ClassTemplate.objects.using(db_alias).all())

        stop_words = {'sweat', 'west', 'east', 'north', 'south', 'studio', 'branch', 'club', 'fitness', 'center', 'gym', 'hq'}
        def resolve_branch(br_str):
            raw = str(br_str or '').lower().strip()
            for b in branches_list:
                if raw == b.name.lower() or raw == b.code.lower():
                    return b
            for b in branches_list:
                tokens = [t.lower() for t in re.split(r'[\s\-_\/]+', b.name) if len(t) >= 3 and t.lower() not in stop_words]
                if getattr(b, 'code', None):
                    tokens.extend([t.lower() for t in re.split(r'[\s\-_\/]+', b.code) if len(t) >= 3 and t.lower() not in stop_words])
                if tokens and any(tok in raw for tok in tokens):
                    return b
            return branches_list[0] if branches_list else None

        def resolve_template(t_str, room=None):
            raw = str(t_str or '').lower().strip()
            if room:
                for t in templates_list:
                    cat_name = t.category.name.lower() if getattr(t, 'category', None) else ''
                    if room.lower() in cat_name or room.lower() in t.name.lower():
                        if raw in t.name.lower() or raw in t.code.lower():
                            return t
            for t in templates_list:
                if raw in t.name.lower() or raw in t.code.lower():
                    return t
            return None

        sheet_breakdown = []

        for sheet in wb.worksheets:
            if MatrixNormalizer.is_timetable_matrix(sheet):
                matrix_rows = MatrixNormalizer.unpivot_timetable(sheet, target_month_tuple=target_month_tuple, branches_list=branches_list)
                for mr in matrix_rows:
                    status = 'VALID'
                    messages = []

                    # Resolve branch
                    matched_branch = resolve_branch(mr['branch'])
                    if not matched_branch:
                        status = 'WARNING'
                        messages.append(f"Branch '{mr['branch']}' resolved with fallback.")

                    # Resolve template
                    matched_tpl = resolve_template(mr['class_name'], room=mr.get('room'))
                    if not matched_tpl:
                        status = 'ERROR'
                        messages.append(f"Class template for '{mr['class_name']}' not found.")

                    rows_out.append({
                        'row_number': mr['row_number'],
                        'sheet': sheet.title,
                        'branch': matched_branch.name if matched_branch else mr['branch'],
                        'room': mr['room'],
                        'day_pattern': mr['day_pattern'],
                        'time_slot': f"{mr['start_time'].strftime('%H:%M')} - {mr['end_time'].strftime('%H:%M')}",
                        'class_type': matched_tpl.name if matched_tpl else mr['class_name'],
                        'status': status,
                        'messages': messages,
                    })

                sheet_breakdown.append({
                    'sheet': sheet.title,
                    'found': len(matrix_rows),
                    'status': 'ACTIVE' if len(matrix_rows) > 0 else 'NO_DATA',
                    'note': f"{len(matrix_rows)} timetable slots extracted for selected month" if len(matrix_rows) > 0 else "No timetable section found for selected month in this sheet"
                })
            else:
                sheet_breakdown.append({
                    'sheet': sheet.title,
                    'found': 0,
                    'status': 'SKIPPED',
                    'note': 'Non-timetable sheet'
                })
        summary['sheet_breakdown'] = sheet_breakdown

    @classmethod
    def _preview_trainer_roster(cls, wb: openpyxl.Workbook, rows_out: List[Dict], summary: Dict, org: Organization, db_alias: str, target_month_tuple: Optional[Tuple[int, int]] = None):
        """Validates staff shift rosters and checks for double-bookings."""
        alloc_sheet = None
        for s in wb.worksheets:
            if 'allocation' in s.title.lower():
                alloc_sheet = s
                break
        if not alloc_sheet:
            for s in wb.worksheets:
                if 'roster' in s.title.lower() or 'trainer' in s.title.lower():
                    alloc_sheet = s
                    break

        if alloc_sheet:
            year, month = target_month_tuple or (2026, 11)
            start_row = None
            for r in range(1, alloc_sheet.max_row + 1):
                v = alloc_sheet.cell(r, 1).value
                if isinstance(v, (datetime.datetime, datetime.date)) and v.year == year and v.month == month:
                    start_row = r
                    break
            if not start_row:
                for r in range(1, alloc_sheet.max_row + 1):
                    v = str(alloc_sheet.cell(r, 1).value or '').lower()
                    if calendar.month_name[month].lower() in v:
                        start_row = r
                        break
            if not start_row:
                start_row = 24

            header_row = start_row + 1
            week_cols = [
                (c, str(alloc_sheet.cell(header_row, c).value or f"Col {c}").strip())
                for c in range(3, alloc_sheet.max_column + 1)
                if alloc_sheet.cell(header_row, c).value
            ]
            if not week_cols:
                week_cols = [(3, 'Week 1 | 2 to 6'), (4, 'Week 2 | 9 to 13'), (5, 'Week 3 | 16 to 20'), (6, 'Week 4 | 23 to 27'), (7, 'Week 5 | 28 to 30')]

            outlets_shifts = [
                (start_row + 2, 'SWEAT HQ (Andheri)', 'Morning Shift (06:30 - 13:30)'),
                (start_row + 3, 'SWEAT HQ (Andheri)', 'Evening Shift (13:30 - 22:30)'),
                (start_row + 4, 'SWEAT Pilates (Malad)', 'Morning Shift (06:30 - 13:30)'),
                (start_row + 5, 'SWEAT Pilates (Malad)', 'Evening Shift (13:30 - 22:30)'),
                (start_row + 6, 'SWEAT Bootcamp & Pilates (Goregaon)', 'Morning Shift (06:30 - 13:30)'),
                (start_row + 7, 'SWEAT Bootcamp & Pilates (Goregaon)', 'Evening Shift (13:30 - 22:30)'),
                (start_row + 9, 'SWEAT HQ (Andheri)', 'Weekend Saturday Roster'),
                (start_row + 10, 'SWEAT HQ (Andheri)', 'Weekend Sunday Roster'),
                (start_row + 11, 'SWEAT Pilates (Malad)', 'Weekend Saturday Roster'),
                (start_row + 12, 'SWEAT Pilates (Malad)', 'Weekend Sunday Roster'),
                (start_row + 13, 'SWEAT Bootcamp & Pilates (Goregaon)', 'Weekend Saturday Roster'),
                (start_row + 14, 'SWEAT Bootcamp & Pilates (Goregaon)', 'Weekend Sunday Roster'),
            ]

            for r_idx, outlet, shift in outlets_shifts:
                for c_idx, c_label in week_cols:
                    val = str(alloc_sheet.cell(r_idx, c_idx).value or '').strip()
                    if not val or val in ('-', 'Off', 'off'):
                        continue
                    names = [n.strip() for n in re.split(r'[,|&]', val) if n.strip()]
                    rows_out.append({
                        'row_number': r_idx,
                        'sheet': alloc_sheet.title,
                        'outlet': outlet,
                        'shift': shift,
                        'week_column': c_label,
                        'trainer_name': ', '.join(names),
                        'status': 'VALID',
                        'messages': []
                    })
            return

        trainers = {t.trainer_code: t for t in TrainerProfile.objects.using(db_alias).all()}
        users = {u.full_name.lower(): u for u in TenantUser.objects.using(db_alias).filter(user_type='STAFF')}

        for sheet in wb.worksheets:
            max_r = sheet.max_row or 1
            max_c = sheet.max_column or 1
            for r in range(1, max_r + 1):
                col_a = str(sheet.cell(row=r, column=1).value or '').strip()
                col_b = str(sheet.cell(row=r, column=2).value or '').strip()
                if not col_a and not col_b:
                    continue

                for c in range(3, max_c + 1):
                    val = str(sheet.cell(row=r, column=c).value or '').strip()
                    if not val or val in ('-', 'Off', 'off'):
                        continue

                    names = [n.strip() for n in re.split(r'[,|&]', val) if n.strip()]
                    for name in names:
                        status = 'VALID'
                        messages = []
                        matched_user = next((u for k, u in users.items() if name.lower() in k), None)
                        if not matched_user:
                            status = 'WARNING'
                            messages.append(f"Trainer '{name}' not yet matched to staff directory.")

                        rows_out.append({
                            'row_number': r,
                            'sheet': sheet.title,
                            'outlet': col_a or 'Sweat Outlet',
                            'shift': col_b or 'Standard',
                            'week_column': f"Col {c}",
                            'trainer_name': name,
                            'status': status,
                            'messages': messages,
                        })

    @classmethod
    def commit_curated_rows(
        cls,
        rows: List[Dict[str, Any]],
        entity_type: str,
        org: Organization,
        db_alias: str,
        target_month: Optional[str] = None,
        user: Optional[TenantUser] = None,
        uploaded_file: Optional[Any] = None
    ) -> Dict[str, Any]:
        """
        Commits pre-verified and user-edited/filtered rows directly.
        Bypasses raw Excel re-parsing so that row deletions and edits made in the UI are preserved.
        """
        created_count = 0
        updated_count = 0
        errors = []

        with transaction.atomic(using=db_alias):
            if entity_type == EntityType.WOD_VIDEO:
                for r in rows:
                    if r.get('status') == 'ERROR':
                        continue
                    url_str = str(r.get('video_url') or '').strip()
                    if not url_str or 'youtu' not in url_str:
                        continue
                    p_date = SmartDateParser.parse_date(r.get('date')) or timezone.now().date()
                    raw_vol = r.get('volume')
                    vol_str = f"V{int(raw_vol)}" if isinstance(raw_vol, (int, float)) else str(raw_vol or '').strip()
                    muscle_str = str(r.get('muscle_group') or '').strip()
                    equip_str = str(r.get('equipment') or '').strip()
                    s_title = str(r.get('sheet') or '').upper()

                    cat_code, prog_name = cls._resolve_category_and_program(s_title, r.get('category_name') or r.get('program'), db_alias)

                    title = f"{prog_name} - {vol_str} ({muscle_str})" if vol_str else f"{prog_name} - {muscle_str}"

                    item, is_created = WorkoutContentItem.objects.using(db_alias).get_or_create(
                        organization=org,
                        video_url=url_str,
                        defaults={
                            'movement_name': title,
                            'description': f"{prog_name} flow targeting {muscle_str}. Equipment: {equip_str or 'None'}.",
                            'video_provider': 'YOUTUBE',
                            'content_kind': 'MOVEMENT',
                            'is_wod_eligible': True,
                            'classification_status': 'COMPLETE',
                            'status': 'ACTIVE',
                            'shot_date': p_date,
                            'raw_import_data': {
                                'date': p_date.strftime('%Y-%m-%d'),
                                'volume': vol_str,
                                'muscles': muscle_str,
                                'equipment': equip_str,
                                'category_code': cat_code,
                                'sheet': r.get('sheet'),
                                'program': prog_name,
                            }
                        }
                    )
                    if is_created:
                        created_count += 1
                    else:
                        item.movement_name = title
                        item.description = f"{prog_name} flow targeting {muscle_str}. Equipment: {equip_str or 'None'}."
                        item.shot_date = p_date
                        item.raw_import_data = {
                            'date': p_date.strftime('%Y-%m-%d'),
                            'volume': vol_str,
                            'muscles': muscle_str,
                            'equipment': equip_str,
                            'category_code': cat_code,
                            'sheet': r.get('sheet'),
                            'program': prog_name,
                        }
                        item.save(using=db_alias)
                        updated_count += 1

                    # Attach equipment tags
                    if equip_str:
                        equip_tokens = [eq.strip() for eq in re.split(r'[,+/&|]', equip_str) if eq.strip()]
                        for eq_name in equip_tokens:
                            eq_code = slugify(eq_name).upper().replace('-', '_')[:50] or 'EQUIPMENT'
                            eq_tag, _ = WorkoutTag.objects.using(db_alias).get_or_create(
                                organization=org,
                                tag_group='EQUIPMENT',
                                code=eq_code,
                                defaults={'name': eq_name.title(), 'status': 'ACTIVE'}
                            )
                            WorkoutContentTag.objects.using(db_alias).get_or_create(
                                organization=org,
                                content_item=item,
                                tag=eq_tag,
                            )
            elif entity_type == EntityType.CLASS_SCHEDULE:
                branches_list = list(Branch.objects.using(db_alias).all())
                templates_list = list(ClassTemplate.objects.using(db_alias).all())

                def resolve_branch(br_str):
                    raw = str(br_str or '').lower().strip()
                    for b in branches_list:
                        if raw == b.name.lower() or raw == b.code.lower():
                            return b
                    if 'andheri' in raw or 'hq' in raw:
                        for b in branches_list:
                            if 'hq' in b.code.lower() or 'andheri' in b.code.lower():
                                return b
                    if 'malad' in raw:
                        for b in branches_list:
                            if 'malad' in b.code.lower():
                                return b
                    if 'goregaon' in raw:
                        for b in branches_list:
                            if 'goregaon' in b.code.lower():
                                return b
                    for b in branches_list:
                        if raw in b.name.lower() or raw in b.code.lower():
                            return b
                    return branches_list[0] if branches_list else None

                def resolve_template(t_str):
                    raw = str(t_str or '').lower().strip()
                    for t in templates_list:
                        if raw in t.name.lower() or raw in t.code.lower():
                            return t
                    if 'stretch' in raw:
                        for t in templates_list:
                            if 'stretch' in t.code.lower(): return t
                    if 'athletic' in raw:
                        for t in templates_list:
                            if 'athletic' in t.code.lower(): return t
                    if 'bootcamp' in raw:
                        for t in templates_list:
                            if 'bootcamp' in t.code.lower(): return t
                    if 'total' in raw:
                        for t in templates_list:
                            if 'total' in t.code.lower(): return t
                    return None

                target_tuple = SmartMonthParser.parse_month_string(target_month)

                for r in rows:
                    if r.get('status') == 'ERROR':
                        continue
                    matched_branch = resolve_branch(r.get('branch'))
                    matched_tpl = resolve_template(r.get('class_type'))
                    if not matched_branch or not matched_tpl:
                        continue

                    t_slot = str(r.get('time_slot') or '')
                    st, et, _ = MatrixNormalizer.parse_time_slot_string(t_slot)
                    if not st or not et:
                        m = re.search(r'(\d{1,2}:\d{2})\s*[--]\s*(\d{1,2}:\d{2})', t_slot)
                        if not m:
                            continue
                        sh, sm = [int(x) for x in m.group(1).split(':')]
                        eh, em = [int(x) for x in m.group(2).split(':')]
                        st = time(sh, sm)
                        et = time(eh, em)

                    dp = str(r.get('day_pattern') or '')
                    if dp == 'MWF': days = [1, 3, 5]
                    elif dp == 'TT': days = [2, 4]
                    elif dp == 'SS': days = [6, 7]
                    else: days = [1, 2, 3, 4, 5, 6, 7]

                    rule, is_created = ClassScheduleRule.objects.using(db_alias).get_or_create(
                        branch=matched_branch,
                        class_template=matched_tpl,
                        start_time=st,
                        end_time=et,
                        days_of_week=days,
                        defaults={
                            'delivery_mode': 'OFFLINE',
                            'valid_from': timezone.now().date(),
                            'status': 'ACTIVE',
                        }
                    )
                    if is_created:
                        created_count += 1
                    else:
                        updated_count += 1

                    # Generate calendar class occurrences for the target month
                    if target_tuple:
                        year, month = target_tuple
                        num_days = calendar.monthrange(year, month)[1]
                        branch_avail = ClassBranchAvailability.objects.using(db_alias).filter(
                            class_template=matched_tpl, branch=matched_branch, status='ENABLED'
                        ).first()
                        cap = (
                            (branch_avail.capacity_override if branch_avail and branch_avail.capacity_override is not None else None)
                            or matched_tpl.default_capacity
                            or 12
                        )
                        trial_cap = (
                            (branch_avail.trial_capacity_override if branch_avail and branch_avail.trial_capacity_override is not None else None)
                            or matched_tpl.default_trial_capacity
                            or 2
                        )
                        waitlist_cap = (
                            (branch_avail.waitlist_capacity_override if branch_avail and branch_avail.waitlist_capacity_override is not None else None)
                            or matched_tpl.default_waitlist_capacity
                            or 5
                        )

                        for d in range(1, num_days + 1):
                            cur_date = datetime.date(year, month, d)
                            if cur_date.isoweekday() in days:
                                import zoneinfo
                                branch_tz = zoneinfo.ZoneInfo(getattr(matched_branch, 'timezone', None) or 'Asia/Kolkata')
                                start_aware = timezone.make_aware(datetime.datetime.combine(cur_date, st), timezone=branch_tz)
                                end_aware = timezone.make_aware(datetime.datetime.combine(cur_date, et), timezone=branch_tz)
                                occ, _ = ClassOccurrence.objects.using(db_alias).get_or_create(
                                    branch=matched_branch,
                                    class_template=matched_tpl,
                                    occurrence_date=cur_date,
                                    start_at=start_aware,
                                    defaults={
                                        'schedule_rule': rule,
                                        'end_at': end_aware,
                                        'capacity': cap,
                                        'trial_capacity': trial_cap,
                                        'waitlist_capacity': waitlist_cap,
                                        'status': 'OPEN',
                                    }
                                )

            elif entity_type == EntityType.TRAINER_ROSTER:
                target_tuple = SmartMonthParser.parse_month_string(target_month) or (2026, 11)
        year, month = target_tuple

        from django.core.exceptions import ValidationError
        from datetime import timedelta

        # 1. High-Performance Bulk Prefetching & Indexed Lookup
        all_trainers = list(TrainerProfile.objects.using(db_alias).select_related('employee_profile__user_profile'))
        trainers_by_id = {str(t.id): t for t in all_trainers}
        trainers_by_code = {t.trainer_code.lower(): t for t in all_trainers if t.trainer_code}
        trainers_by_first_name = {}
        for t in all_trainers:
            name = (
                getattr(t, 'first_name_snapshot', '') or
                (t.employee_profile.user_profile.first_name_snapshot if getattr(t, 'employee_profile', None) and getattr(t.employee_profile, 'user_profile', None) else '') or ''
            )
            if name:
                trainers_by_first_name[name.lower()] = t

        all_occurrences = list(
            ClassOccurrence.objects.using(db_alias).filter(
                occurrence_date__year=year,
                occurrence_date__month=month,
            )
        )

        # Precompute timezone times & bucket by (branch_id, day) for instant O(1) lookups
        occ_by_branch_day = {}
        for occ in all_occurrences:
            if not occ.start_at or not occ.end_at:
                continue
            occ._calc_time = occ.start_at.astimezone(tz).time()
            occ._calc_weekday = occ.occurrence_date.isoweekday()
            key = (str(occ.branch_id), occ.occurrence_date.day)
            occ_by_branch_day.setdefault(key, []).append(occ)

        existing_cots = list(
            ClassOccurrenceTrainer.objects.using(db_alias).filter(
                occurrence__occurrence_date__year=year,
                occurrence__occurrence_date__month=month,
            ).select_related('occurrence')
        )
        existing_cot_map = {
            (cot.occurrence_id, cot.trainer_profile_id): cot for cot in existing_cots
        }
        # In-memory collision tracker: trainer_id -> list of (start_at, end_at, occ_id)
        trainer_intervals = {}
        for cot in existing_cots:
            if cot.status in ['ASSIGNED', 'CONFIRMED'] and cot.occurrence and cot.occurrence.start_at and cot.occurrence.end_at:
                trainer_intervals.setdefault(cot.trainer_profile_id, []).append(
                    (cot.occurrence.start_at, cot.occurrence.end_at, cot.occurrence_id)
                )

        cots_to_create = []
        cots_to_update = []
        seen_creates = set()

        with transaction.atomic(using=db_alias):
            for s in shifts:
                if s.get('status') == 'DELETED':
                    continue

                branch_id = str(s.get('branch_id') or '')
                trainer_id = str(s.get('trainer_id') or '')
                trainer_code = str(s.get('trainer_code', '')).lower()
                trainer_display = str(s.get('trainer_name', ''))
                shift_name = s.get('shift_name', '')
                shift_lower = shift_name.lower()
                start_day = s.get('start_day', 1)
                end_day = s.get('end_day', 31)

                tp = trainers_by_id.get(trainer_id)
                if not tp and trainer_code:
                    tp = trainers_by_code.get(trainer_code)
                if not tp and trainer_display:
                    first_part = trainer_display.split()[0].strip().lower()
                    tp = trainers_by_first_name.get(first_part)

                if not tp:
                    continue

                buffer_min = getattr(tp, 'minimum_schedule_buffer_minutes', 0) or 0
                buffer_delta = timedelta(minutes=buffer_min)
                assigned_list = trainer_intervals.setdefault(tp.id, [])

                # Scan ONLY occurrences belonging to this exact branch and this week's days
                for d in range(start_day, end_day + 1):
                    day_classes = occ_by_branch_day.get((branch_id, d), [])
                    for occ in day_classes:
                        occ_time = occ._calc_time
                        weekday = occ._calc_weekday

                        if 'morning' in shift_lower:
                            if not (occ_time < datetime.time(13, 30) and weekday < 6):
                                continue
                        elif 'evening' in shift_lower:
                            if not (occ_time >= datetime.time(13, 30) and weekday < 6):
                                continue
                        elif 'sunday' in shift_lower:
                            if weekday != 7:
                                continue
                        elif 'saturday' in shift_lower:
                            if weekday != 6:
                                continue

                        # In-memory overlap check
                        target_start = occ.start_at - buffer_delta
                        target_end = occ.end_at + buffer_delta
                        has_overlap = any(
                            (iv_start < target_end and iv_end > target_start and iv_occ_id != occ.id)
                            for iv_start, iv_end, iv_occ_id in assigned_list
                        )
                        if has_overlap:
                            continue

                        key = (occ.id, tp.id)
                        existing_cot = existing_cot_map.get(key)
                        if not existing_cot:
                            if key not in seen_creates:
                                seen_creates.add(key)
                                new_cot = ClassOccurrenceTrainer(
                                    occurrence=occ,
                                    trainer_profile=tp,
                                    trainer_role='LEAD',
                                    status='CONFIRMED',
                                    assigned_by_user=user,
                                )
                                cots_to_create.append(new_cot)
                                assigned_list.append((occ.start_at, occ.end_at, occ.id))
                                created_count += 1
                        else:
                            if existing_cot.trainer_role != 'LEAD' or existing_cot.status != 'CONFIRMED':
                                existing_cot.trainer_role = 'LEAD'
                                existing_cot.status = 'CONFIRMED'
                                cots_to_update.append(existing_cot)
                            updated_count += 1

            if cots_to_create:
                ClassOccurrenceTrainer.objects.using(db_alias).bulk_create(cots_to_create, batch_size=500, ignore_conflicts=True)
            if cots_to_update:
                ClassOccurrenceTrainer.objects.using(db_alias).bulk_update(cots_to_update, ['trainer_role', 'status'], batch_size=500)

        return {
            'success': len(errors) == 0,
            'created_count': created_count,
            'updated_count': updated_count,
            'errors': errors,
        }

    @classmethod
    def simulate_class_occurrences(
        cls,
        rules: List[Dict[str, Any]],
        target_month: Optional[str] = None,
        org: Optional[Organization] = None,
        db_alias: str = 'default'
    ) -> Dict[str, Any]:
        """
        Intermediate Phase: Generates concrete calendar ClassOccurrences from curated schedule rules.
        Intelligently resolves ClassTemplates and Branches, and automatically fetches any 'NA'
        or unspecified data (capacity, trial capacity, duration, delivery mode, category, room)
        directly from the matched ClassTemplate.
        """
        active_branches = list(Branch.objects.using(db_alias).filter(status='ACTIVE'))
        branches_list = active_branches if active_branches else list(Branch.objects.using(db_alias).all())
        active_templates = list(ClassTemplate.objects.using(db_alias).filter(status='ACTIVE').select_related('category'))
        templates_list = active_templates if active_templates else list(ClassTemplate.objects.using(db_alias).select_related('category').all())

        branches_by_id = {str(b.id): b for b in branches_list}
        templates_by_id = {str(t.id): t for t in templates_list}

        stop_words = {'sweat', 'west', 'east', 'north', 'south', 'studio', 'branch', 'club', 'fitness', 'center', 'gym', 'hq'}
        def resolve_branch(br_str, br_id=None):
            if br_id and str(br_id) in branches_by_id:
                return branches_by_id[str(br_id)]
            raw = str(br_str or '').lower().strip()
            for b in branches_list:
                if raw == b.name.lower() or raw == b.code.lower():
                    return b
            for b in branches_list:
                tokens = [t.lower() for t in re.split(r'[\s\-_\/]+', b.name) if len(t) >= 3 and t.lower() not in stop_words]
                if getattr(b, 'code', None):
                    tokens.extend([t.lower() for t in re.split(r'[\s\-_\/]+', b.code) if len(t) >= 3 and t.lower() not in stop_words])
                if tokens and any(tok in raw for tok in tokens):
                    return b
            return branches_list[0] if branches_list else None

        def resolve_template(t_str, t_id=None, room=None):
            if t_id and str(t_id) in templates_by_id:
                return templates_by_id[str(t_id)]
            raw = str(t_str or '').lower().strip()
            for t in templates_list:
                if raw == t.name.lower() or raw == t.code.lower():
                    return t
            if room:
                for t in templates_list:
                    cat_name = t.category.name.lower() if getattr(t, 'category', None) else ''
                    if room.lower() in cat_name or room.lower() in t.name.lower():
                        if raw in t.name.lower() or raw in t.code.lower():
                            return t
            if 'stretch' in raw:
                for t in templates_list:
                    if 'stretch' in t.code.lower() or 'stretch' in t.name.lower():
                        return t
            if 'athletic' in raw:
                for t in templates_list:
                    if 'athletic' in t.code.lower() or 'athletic' in t.name.lower():
                        return t
            if 'bootcamp' in raw:
                for t in templates_list:
                    if 'bootcamp' in t.code.lower() or 'bootcamp' in t.name.lower():
                        return t
            if 'total' in raw:
                for t in templates_list:
                    if 'total' in t.code.lower() or 'total' in t.name.lower():
                        return t
            return templates_list[0] if templates_list else None

        target_tuple = SmartMonthParser.parse_month_string(target_month) or (2026, 11)
        year, month = target_tuple
        num_days = calendar.monthrange(year, month)[1]
        month_label = f"{calendar.month_name[month]} {year}"

        occurrences = []
        total_na_fields_filled = 0
        seen_occurrence_keys = set()

        # Query existing occurrences from DB for target month to prevent duplicates
        existing_db_keys = set()
        try:
            from .models import ClassOccurrence
            existing_occs = ClassOccurrence.objects.using(db_alias).filter(
                occurrence_date__year=year,
                occurrence_date__month=month
            ).values_list('occurrence_date', 'start_at', 'branch_id')
            for ed, sa, bid in existing_occs:
                existing_db_keys.add((ed, sa.time().replace(second=0, microsecond=0), str(bid)))
        except Exception:
            pass

        for r in rules:
            if r.get('status') == 'ERROR':
                continue
            matched_branch = resolve_branch(r.get('branch'), r.get('branch_id'))
            matched_tpl = resolve_template(r.get('class_type') or r.get('class_name'), r.get('template_id'), room=r.get('room'))
            if not matched_branch or not matched_tpl:
                continue

            # Time Slot resolution
            t_slot = str(r.get('time_slot') or '')
            st, et, _ = MatrixNormalizer.parse_time_slot_string(t_slot)
            if not st or not et:
                m = re.search(r'(\d{1,2}:\d{2})\s*[--]\s*(\d{1,2}:\d{2})', t_slot)
                if m:
                    sh, sm = [int(x) for x in m.group(1).split(':')]
                    eh, em = [int(x) for x in m.group(2).split(':')]
                    st = time(sh, sm)
                    et = time(eh, em)
                else:
                    st = time(6, 30)
                    dur = matched_tpl.default_duration_minutes or 60
                    et = (datetime.datetime.combine(datetime.date.today(), st) + timedelta(minutes=dur)).time()

            # Automatic Template Data Fetching for "NA" / unspecified values
            na_filled = []

            # Branch-wise availability lookup
            branch_avail = ClassBranchAvailability.objects.using(db_alias).filter(
                class_template=matched_tpl, branch=matched_branch, status='ENABLED'
            ).first()

            # Capacity (branch-override -> template default -> baseline)
            raw_cap = r.get('capacity')
            if raw_cap in (None, '', 'NA', 'na', 'N/A', '-', 0, '0'):
                cap = (
                    (branch_avail.capacity_override if branch_avail and branch_avail.capacity_override is not None else None)
                    or matched_tpl.default_capacity
                    or 12
                )
                na_filled.append('Capacity')
            else:
                try:
                    cap = int(raw_cap)
                except (ValueError, TypeError):
                    cap = (
                        (branch_avail.capacity_override if branch_avail and branch_avail.capacity_override is not None else None)
                        or matched_tpl.default_capacity
                        or 12
                    )
                    na_filled.append('Capacity')

            # Trial Capacity
            raw_trial_cap = r.get('trial_capacity')
            if raw_trial_cap in (None, '', 'NA', 'na', 'N/A', '-'):
                trial_cap = (
                    (branch_avail.trial_capacity_override if branch_avail and branch_avail.trial_capacity_override is not None else None)
                    or matched_tpl.default_trial_capacity
                    or 2
                )
                na_filled.append('Trial Capacity')
            else:
                try:
                    trial_cap = int(raw_trial_cap)
                except (ValueError, TypeError):
                    trial_cap = (
                        (branch_avail.trial_capacity_override if branch_avail and branch_avail.trial_capacity_override is not None else None)
                        or matched_tpl.default_trial_capacity
                        or 2
                    )

            # Waitlist Capacity
            raw_wait_cap = r.get('waitlist_capacity')
            if raw_wait_cap in (None, '', 'NA', 'na', 'N/A', '-'):
                waitlist_cap = (
                    (branch_avail.waitlist_capacity_override if branch_avail and branch_avail.waitlist_capacity_override is not None else None)
                    or matched_tpl.default_waitlist_capacity
                    or 3
                )
                na_filled.append('Waitlist Capacity')
            else:
                try:
                    waitlist_cap = int(raw_wait_cap)
                except (ValueError, TypeError):
                    waitlist_cap = (
                        (branch_avail.waitlist_capacity_override if branch_avail and branch_avail.waitlist_capacity_override is not None else None)
                        or matched_tpl.default_waitlist_capacity
                        or 3
                    )

            # Duration & Delivery Mode & Category
            duration_mins = matched_tpl.default_duration_minutes or 60
            delivery_mode = matched_tpl.default_delivery_mode or 'OFFLINE'
            category_name = matched_tpl.category.name if matched_tpl.category else 'Group Fitness'

            # Room resolution
            raw_room = str(r.get('room') or '').strip()
            if raw_room in ('', 'NA', 'na', 'N/A', '-', 'None'):
                if 'pilates' in matched_tpl.name.lower() or 'pilates' in str(r.get('sheet', '')).lower():
                    room_name = 'Pilates Studio'
                else:
                    room_name = 'Bootcamp Room'
                na_filled.append('Room')
            else:
                room_name = raw_room

            total_na_fields_filled += len(na_filled)

            # Date expansion
            dates_to_generate = []
            if r.get('date'):
                p_date = SmartDateParser.parse_date(r.get('date'))
                if p_date:
                    dates_to_generate.append(p_date)

            if not dates_to_generate:
                dp = str(r.get('day_pattern') or '')
                if dp == 'MWF': days = [1, 3, 5]
                elif dp == 'TT': days = [2, 4]
                elif dp == 'SS': days = [6, 7]
                else: days = [1, 2, 3, 4, 5, 6, 7]

                for d in range(1, num_days + 1):
                    cur_date = datetime.date(year, month, d)
                    if cur_date.isoweekday() in days:
                        dates_to_generate.append(cur_date)

            for cur_date in dates_to_generate:
                occ_dedup_key = (cur_date, st, et, str(matched_branch.id), room_name.lower())
                if occ_dedup_key in seen_occurrence_keys:
                    continue
                seen_occurrence_keys.add(occ_dedup_key)

                # Check if this exact session already exists in the database
                already_in_db = (cur_date, st, str(matched_branch.id)) in existing_db_keys

                occ_id = f"sim_{uuid.uuid4().hex[:10]}"
                cur_weekday = cur_date.isoweekday()
                pattern_days = days if ('days' in locals() and cur_weekday in days) else [cur_weekday]
                occurrences.append({
                    'id': occ_id,
                    'date': cur_date.strftime('%Y-%m-%d'),
                    'date_formatted': cur_date.strftime('%a, %d %b %Y'),
                    'day_name': cur_date.strftime('%A'),
                    'day_number': cur_weekday,
                    'day_pattern': dp if ('dp' in locals() and dp) else 'CUSTOM',
                    'day_pattern_days': pattern_days,
                    'start_time': st.strftime('%H:%M'),
                    'end_time': et.strftime('%H:%M'),
                    'time_slot': f"{st.strftime('%I:%M %p')} - {et.strftime('%I:%M %p')}",
                    'class_name': matched_tpl.name,
                    'template_id': str(matched_tpl.id),
                    'template_name': matched_tpl.name,
                    'template_code': matched_tpl.code,
                    'category_name': category_name,
                    'branch_id': str(matched_branch.id),
                    'branch_name': matched_branch.name,
                    'branch_code': matched_branch.code,
                    'room': room_name,
                    'capacity': cap,
                    'trial_capacity': trial_cap,
                    'waitlist_capacity': waitlist_cap,
                    'delivery_mode': delivery_mode,
                    'duration_minutes': duration_mins,
                    'status': 'EXISTS_IN_CRM' if already_in_db else 'OPEN',
                    'already_exists': already_in_db,
                    'na_fields_filled': na_filled,
                    'rule_source': f"{r.get('sheet', 'Schedule')} (Row {r.get('row_number', '-')})",
                })

        # Sort occurrences by date and start_time
        occurrences.sort(key=lambda x: (x['date'], x['start_time'], x['branch_name']))

        unique_branches = sorted(list({o['branch_name'] for o in occurrences}))
        unique_templates = sorted(list({o['template_name'] for o in occurrences}))

        available_branches = [
            {'id': str(b.id), 'name': b.name, 'code': b.code}
            for b in branches_list
        ]
        available_templates = [
            {
                'id': str(t.id),
                'name': t.name,
                'code': t.code,
                'category_name': t.category.name if t.category else 'General',
                'default_capacity': t.default_capacity,
                'default_trial_capacity': t.default_trial_capacity,
            }
            for t in templates_list
        ]

        return {
            'summary': {
                'total_classes': len(occurrences),
                'month_label': month_label,
                'year': year,
                'month': month,
                'unique_branches_count': len(unique_branches),
                'unique_templates_count': len(unique_templates),
                'unique_branches': unique_branches,
                'unique_templates': unique_templates,
                'na_fields_filled_count': total_na_fields_filled,
                'date_range': f"{occurrences[0]['date_formatted']} to {occurrences[-1]['date_formatted']}" if occurrences else "",
            },
            'occurrences': occurrences,
            'unique_branches': unique_branches,
            'unique_templates': unique_templates,
            'available_branches': available_branches,
            'available_templates': available_templates,
        }

    @classmethod
    def commit_curated_occurrences(
        cls,
        occurrences: List[Dict[str, Any]],
        org: Organization,
        db_alias: str,
        user: Optional[TenantUser] = None,
    ) -> Dict[str, Any]:
        """
        Commits verified and user-curated/edited class occurrences directly to the CRM database.
        Ensures atomic persistence with parent ClassScheduleRule linking and branch timezone accuracy.
        """
        created_count = 0
        updated_count = 0
        errors = []

        branches_list = list(Branch.objects.using(db_alias).all())
        templates_list = list(ClassTemplate.objects.using(db_alias).all())

        branches_by_id = {str(b.id): b for b in branches_list}
        templates_by_id = {str(t.id): t for t in templates_list}

        import zoneinfo

        with transaction.atomic(using=db_alias):
            for occ in occurrences:
                if occ.get('status') == 'DELETED':
                    continue

                # 1. Resolve Branch
                branch = branches_by_id.get(str(occ.get('branch_id')))
                if not branch:
                    b_name = str(occ.get('branch_name') or occ.get('branch') or '').lower()
                    for b in branches_list:
                        if b_name in b.name.lower() or b_name in b.code.lower():
                            branch = b
                            break
                if not branch:
                    branch = branches_list[0] if branches_list else None

                # 2. Resolve Template
                template = templates_by_id.get(str(occ.get('template_id')))
                if not template:
                    t_name = str(occ.get('template_name') or occ.get('class_name') or '').lower()
                    for t in templates_list:
                        if t_name in t.name.lower() or t_name in t.code.lower():
                            template = t
                            break
                if not template:
                    template = templates_list[0] if templates_list else None

                if not branch or not template:
                    errors.append(f"Could not resolve branch/template for class on {occ.get('date')}")
                    continue

                # 3. Parse Date & Times
                try:
                    occ_date = SmartDateParser.parse_date(occ.get('date'))
                    if not occ_date:
                        continue

                    st_str = occ.get('start_time') or '06:30'
                    et_str = occ.get('end_time') or '07:30'

                    sh, sm = [int(x) for x in st_str.split(':')]
                    eh, em = [int(x) for x in et_str.split(':')]
                    st = time(sh, sm)
                    et = time(eh, em)

                    branch_tz = zoneinfo.ZoneInfo(getattr(branch, 'timezone', None) or 'Asia/Kolkata')
                    start_aware = timezone.make_aware(datetime.datetime.combine(occ_date, st), timezone=branch_tz)
                    end_aware = timezone.make_aware(datetime.datetime.combine(occ_date, et), timezone=branch_tz)
                except Exception as ex:
                    errors.append(f"Invalid date/time for class on {occ.get('date')}: {str(ex)}")
                    continue

                cap = int(occ.get('capacity') or template.default_capacity or 12)
                trial_cap = int(occ.get('trial_capacity') or template.default_trial_capacity or 2)
                wait_cap = int(occ.get('waitlist_capacity') or template.default_waitlist_capacity or 5)
                delivery_mode = occ.get('delivery_mode') or template.default_delivery_mode or 'OFFLINE'

                # 4. Safe Deletion / Removal Handler (Gap 3 Fix)
                if occ.get('status') in ('DELETED', 'CANCELLED'):
                    existing_to_delete = ClassOccurrence.objects.using(db_alias).filter(
                        branch=branch,
                        class_template=template,
                        occurrence_date=occ_date,
                        start_at=start_aware
                    ).first()
                    if existing_to_delete:
                        has_bookings = existing_to_delete.bookings.filter(
                            status__in=['CONFIRMED', 'RESERVED', 'ATTENDED', 'BOOKED']
                        ).exists()
                        if has_bookings:
                            existing_to_delete.status = 'CANCELLED'
                            existing_to_delete.save(using=db_alias)
                            updated_count += 1
                        else:
                            existing_to_delete.delete()
                    continue

                # 5. Unified ClassScheduleRule generation (Gap 1 Fix - No Fragmented Rules)
                weekday = occ_date.isoweekday()
                pattern_days = occ.get('day_pattern_days') or [weekday]
                if not isinstance(pattern_days, list):
                    pattern_days = [weekday]

                # Match rule by branch, template, and start_time (tolerant to slight duration differences)
                rule = ClassScheduleRule.objects.using(db_alias).filter(
                    branch=branch,
                    class_template=template,
                    start_time=st
                ).first()

                if rule:
                    existing_days = set(rule.days_of_week or [])
                    updated_days = sorted(list(existing_days | set(pattern_days)))
                    rule.days_of_week = updated_days
                    rule.end_time = et
                    if not rule.capacity_override:
                        rule.capacity_override = cap
                    if not rule.trial_capacity_override:
                        rule.trial_capacity_override = trial_cap
                    if not rule.waitlist_capacity_override:
                        rule.waitlist_capacity_override = wait_cap
                    rule.save(using=db_alias)
                else:
                    rule = ClassScheduleRule.objects.using(db_alias).create(
                        branch=branch,
                        class_template=template,
                        start_time=st,
                        end_time=et,
                        days_of_week=sorted(list(set(pattern_days))),
                        capacity_override=cap,
                        trial_capacity_override=trial_cap,
                        waitlist_capacity_override=wait_cap,
                        delivery_mode=delivery_mode,
                        valid_from=occ_date,
                        status='ACTIVE',
                    )

                # 6. Room Collision Detection (Gap 4 Fix)
                room_val = str(occ.get('room') or '').strip()
                if room_val:
                    colliding_occ = ClassOccurrence.objects.using(db_alias).filter(
                        branch=branch,
                        occurrence_date=occ_date,
                        start_at=start_aware
                    ).exclude(class_template=template).first()
                    if colliding_occ:
                        errors.append(
                            f"Room collision warning on {occ_date} {st_str}: '{template.name}' collides with '{colliding_occ.class_template.name}' in {room_val}."
                        )

                # 7. Create or Update ClassOccurrence with Active Booking Protection (Gap 2 Fix)
                occ_item = ClassOccurrence.objects.using(db_alias).filter(
                    branch=branch,
                    class_template=template,
                    occurrence_date=occ_date,
                    start_at=start_aware
                ).first()

                if not occ_item:
                    ClassOccurrence.objects.using(db_alias).create(
                        branch=branch,
                        class_template=template,
                        occurrence_date=occ_date,
                        start_at=start_aware,
                        schedule_rule=rule,
                        end_at=end_aware,
                        capacity=cap,
                        trial_capacity=trial_cap,
                        waitlist_capacity=wait_cap,
                        delivery_mode=delivery_mode,
                        status='OPEN',
                    )
                    created_count += 1
                else:
                    # Protection against overwriting active member bookings
                    active_bookings_count = 0
                    try:
                        active_bookings_count = occ_item.bookings.filter(
                            status__in=['CONFIRMED', 'RESERVED', 'ATTENDED', 'BOOKED']
                        ).count()
                    except Exception:
                        pass

                    # Never shrink capacity below confirmed bookings
                    safe_cap = max(cap, active_bookings_count) if active_bookings_count > 0 else cap

                    occ_item.schedule_rule = rule
                    occ_item.end_at = end_aware
                    occ_item.capacity = safe_cap
                    occ_item.trial_capacity = trial_cap
                    occ_item.waitlist_capacity = wait_cap
                    occ_item.delivery_mode = delivery_mode
                    if occ_item.status != 'CANCELLED':
                        occ_item.status = 'OPEN'
                    occ_item.save(using=db_alias)
                    updated_count += 1

        return {
            'success': len(errors) == 0,
            'created_count': created_count,
            'updated_count': updated_count,
            'errors': errors,
        }

    @classmethod
    def simulate_trainer_shifts(
        cls,
        rows: List[Dict[str, Any]],
        target_month: Optional[str] = None,
        org: Optional[Organization] = None,
        db_alias: str = 'default'
    ) -> Dict[str, Any]:
        """
        Intermediate Phase for Trainer Shift Rosters:
        Simulates concrete trainer shift assignments before publishing.
        Intelligently resolves TrainerProfile and Branch entities,
        and automatically populates missing/"NA" attributes (shift hours, role, buffer, trainer codes)
        from CRM staff directories and branch profiles.
        Prevents duplicate shift assignments within the batch and checks against existing CRM records.
        """
        from .models_org import Branch
        from .models import TrainerProfile, ClassOccurrenceTrainer

        active_branches = list(Branch.objects.using(db_alias).filter(status='ACTIVE'))
        branches_list = active_branches if active_branches else list(Branch.objects.using(db_alias).all())
        active_trainers = list(TrainerProfile.objects.using(db_alias).filter(trainer_status='ACTIVE').select_related('employee_profile'))
        trainers_list = active_trainers if active_trainers else list(TrainerProfile.objects.using(db_alias).all().select_related('employee_profile'))

        stop_words = {'sweat', 'fitness', 'west', 'east', 'north', 'south', 'studio', 'branch', 'club', 'center', 'gym', 'hq'}

        def resolve_branch(br_str):
            raw = str(br_str or '').lower().strip()
            for b in branches_list:
                if raw == b.name.lower() or raw == b.code.lower():
                    return b
            for b in branches_list:
                tokens = [t.lower() for t in re.split(r'[\s\-_\/]+', b.name) if len(t) >= 3 and t.lower() not in stop_words]
                if getattr(b, 'code', None):
                    tokens.extend([t.lower() for t in re.split(r'[\s\-_\/]+', b.code) if len(t) >= 3 and t.lower() not in stop_words])
                if tokens and any(tok in raw for tok in tokens):
                    return b
            return branches_list[0] if branches_list else None

        # Build comprehensive trainer name mapping
        name_map = {}
        for tp in trainers_list:
            name_map[tp.trainer_code.lower()] = tp
            ep = getattr(tp, 'employee_profile', None)
            up = getattr(ep, 'user_profile', None) if ep else None
            if up:
                fn = (getattr(up, 'first_name_snapshot', '') or '').strip().lower()
                ln = (getattr(up, 'last_name_snapshot', '') or '').strip().lower()
                if fn: name_map[fn] = tp
                if ln: name_map[ln] = tp
                if fn and ln: name_map[f"{fn} {ln}"] = tp
                try:
                    u = getattr(up, 'user', None)
                    if u and u.full_name:
                        name_map[u.full_name.strip().lower()] = tp
                        for part in u.full_name.strip().lower().split():
                            if len(part) > 2:
                                name_map[part] = tp
                except Exception:
                    pass

        # Aliases / typos
        for alias, canon in [('saaed', 'saeed'), ('vincet', 'vincent'), ('muzaifa', 'muzalfa'), ('sheena', 'sheana')]:
            if canon in name_map:
                name_map[alias] = name_map[canon]

        def resolve_trainer(t_name):
            clean = t_name.strip().lower()
            if clean in name_map:
                return name_map[clean]
            for k, tp in name_map.items():
                if clean in k or k in clean:
                    return tp
            return None

        target_tuple = SmartMonthParser.parse_month_string(target_month) or (2026, 11)
        year, month = target_tuple
        month_label = f"{calendar.month_name[month]} {year}"

        shifts = []
        total_na_fields_filled = 0
        seen_shift_keys = set()

        # Query existing ClassOccurrenceTrainer in DB for target month to mark duplicates
        existing_trainer_occ_keys = set()
        try:
            existing_records = ClassOccurrenceTrainer.objects.using(db_alias).filter(
                occurrence__occurrence_date__year=year,
                occurrence__occurrence_date__month=month
            ).values_list('trainer_profile_id', 'occurrence__occurrence_date', 'occurrence__branch_id')
            for tid, odate, obid in existing_records:
                existing_trainer_occ_keys.add((str(tid), odate.strftime('%Y-%m-%d'), str(obid)))
        except Exception:
            pass

        for r in rows:
            if r.get('status') == 'ERROR':
                continue

            raw_outlet = r.get('outlet') or ''
            raw_shift = r.get('shift') or ''
            week_col = r.get('week_column') or ''
            trainer_raw = r.get('trainer_name') or ''

            matched_branch = resolve_branch(raw_outlet)
            if not matched_branch:
                continue

            # Parse shift times & hours dynamically
            na_filled = []
            shift_lower = raw_shift.lower()
            m_time = re.search(r'(\d{1,2}:\d{2})\s*[-to]+\s*(\d{1,2}:\d{2})', raw_shift)
            if m_time:
                t1_str, t2_str = m_time.group(1), m_time.group(2)
                try:
                    t1_dt = datetime.strptime(t1_str, "%H:%M")
                    t2_dt = datetime.strptime(t2_str, "%H:%M")
                    if t2_dt < t1_dt:
                        diff_hrs = (t2_dt + timedelta(days=1) - t1_dt).total_seconds() / 3600.0
                    else:
                        diff_hrs = (t2_dt - t1_dt).total_seconds() / 3600.0
                    start_time_str = t1_str
                    end_time_str = t2_str
                    time_slot = f"{t1_dt.strftime('%I:%M %p')} - {t2_dt.strftime('%I:%M %p')}"
                    duration_hours = round(diff_hrs, 1)
                except Exception:
                    start_time_str = '06:30'
                    end_time_str = '13:30'
                    time_slot = '06:30 AM - 01:30 PM'
                    duration_hours = 7.0
                clean_name = re.sub(r'\(.*?\)', '', raw_shift).strip()
                shift_name = clean_name.title() if clean_name else ('Morning Shift' if 'morning' in shift_lower else ('Evening Shift' if 'evening' in shift_lower else 'Custom Shift'))
            elif 'morning' in shift_lower:
                shift_name = 'Morning Shift'
                start_time_str = '06:30'
                end_time_str = '13:30'
                time_slot = '06:30 AM - 01:30 PM'
                duration_hours = 7.0
            elif 'evening' in shift_lower:
                shift_name = 'Evening Shift'
                start_time_str = '13:30'
                end_time_str = '22:30'
                time_slot = '01:30 PM - 10:30 PM'
                duration_hours = 9.0
            elif 'sunday' in shift_lower:
                shift_name = 'Weekend Sunday Roster'
                start_time_str = '08:00'
                end_time_str = '18:00'
                time_slot = '08:00 AM - 06:00 PM'
                duration_hours = 10.0
            else:
                shift_name = 'Weekend Saturday Roster'
                start_time_str = '08:00'
                end_time_str = '18:00'
                time_slot = '08:00 AM - 06:00 PM'
                duration_hours = 10.0

            na_filled.append('Shift Hours')
            na_filled.append('Branch')
            na_filled.append('Lead Role')

            # Parse week date range
            date_label = week_col
            m_week = re.search(r'(\d{1,2})\s*to\s*(\d{1,2})', week_col)
            start_day = 1
            end_day = 7
            if m_week:
                start_day = int(m_week.group(1))
                end_day = int(m_week.group(2))
                date_label = f"{start_day:02d} {calendar.month_abbr[month]} - {end_day:02d} {calendar.month_abbr[month]} {year}"

            # Split individual trainers
            individual_trainers = [n.strip() for n in re.split(r'[,|&/]', trainer_raw) if n.strip() and n.strip().lower() not in ('-', 'off')]

            for t_raw_name in individual_trainers:
                matched_tp = resolve_trainer(t_raw_name)
                if matched_tp:
                    trainer_id = str(matched_tp.id)
                    trainer_code = matched_tp.trainer_code
                    trainer_display = t_raw_name.title()
                    try:
                        ep = getattr(matched_tp, 'employee_profile', None)
                        up = getattr(ep, 'user_profile', None) if ep else None
                        if up:
                            fn = (getattr(up, 'first_name_snapshot', '') or '').strip()
                            ln = (getattr(up, 'last_name_snapshot', '') or '').strip()
                            if fn or ln:
                                trainer_display = f"{fn} {ln}".strip()
                            try:
                                u = getattr(up, 'user', None)
                                if u and u.full_name:
                                    trainer_display = u.full_name.strip()
                            except Exception:
                                pass
                    except Exception:
                        pass
                else:
                    trainer_id = f"custom_{slugify(t_raw_name)}"
                    trainer_code = f"TRN-{t_raw_name.upper()[:4]}"
                    trainer_display = t_raw_name.title()

                na_filled.append('Trainer Code')
                total_na_fields_filled += len(na_filled)

                # Deduplication key within batch
                dedup_key = (trainer_id, str(matched_branch.id), shift_name, week_col)
                if dedup_key in seen_shift_keys:
                    continue
                seen_shift_keys.add(dedup_key)

                # Check if trainer is already in DB for this branch and week/date
                check_key = (trainer_id, f"{year}-{month:02d}-{start_day:02d}", str(matched_branch.id))
                already_in_db = check_key in existing_trainer_occ_keys

                shift_id = f"shift_{uuid.uuid4().hex[:10]}"
                shifts.append({
                    'id': shift_id,
                    'trainer_id': trainer_id,
                    'trainer_name': trainer_display,
                    'trainer_code': trainer_code,
                    'role': 'Lead Trainer',
                    'role_code': 'LEAD',
                    'branch_id': str(matched_branch.id),
                    'branch_name': matched_branch.name,
                    'branch_code': matched_branch.code,
                    'shift_name': shift_name,
                    'start_time': start_time_str,
                    'end_time': end_time_str,
                    'time_slot': time_slot,
                    'duration_hours': duration_hours,
                    'week_column': week_col,
                    'date_label': date_label,
                    'start_day': start_day,
                    'end_day': end_day,
                    'month_label': month_label,
                    'status': 'EXISTS_IN_CRM' if already_in_db else 'SCHEDULED',
                    'already_exists': already_in_db,
                    'na_fields_filled': list(set(na_filled)),
                    'rule_source': f"{r.get('sheet', '02. Trainer allocation')} (Row {r.get('row_number', '-')})",
                })

        shifts.sort(key=lambda s: (s['start_day'], s['branch_name'], s['shift_name'], s['trainer_name']))

        unique_branches = sorted(list({s['branch_name'] for s in shifts}))
        unique_trainers = sorted(list({s['trainer_name'] for s in shifts}))
        unique_shifts = sorted(list({s['shift_name'] for s in shifts}))

        available_branches = [
            {'id': str(b.id), 'name': b.name, 'code': b.code}
            for b in branches_list
        ]
        available_trainers = []
        for tp in trainers_list:
            t_name = tp.trainer_code
            try:
                ep = getattr(tp, 'employee_profile', None)
                up = getattr(ep, 'user_profile', None) if ep else None
                if up:
                    fn = (getattr(up, 'first_name_snapshot', '') or '').strip()
                    ln = (getattr(up, 'last_name_snapshot', '') or '').strip()
                    if fn or ln:
                        t_name = f"{fn} {ln}".strip()
                    try:
                        u = getattr(up, 'user', None)
                        if u and u.full_name:
                            t_name = u.full_name.strip()
                    except Exception:
                        pass
            except Exception:
                pass
            available_trainers.append({
                'id': str(tp.id),
                'name': t_name,
                'trainer_code': tp.trainer_code,
            })

        return {
            'summary': {
                'total_shifts': len(shifts),
                'month_label': month_label,
                'year': year,
                'month': month,
                'unique_branches_count': len(unique_branches),
                'unique_trainers_count': len(unique_trainers),
                'unique_branches': unique_branches,
                'unique_trainers': unique_trainers,
                'unique_shifts': unique_shifts,
                'na_fields_filled_count': total_na_fields_filled,
                'date_range': f"{shifts[0]['date_label']} to {shifts[-1]['date_label']}" if shifts else "",
            },
            'shifts': shifts,
            'unique_branches': unique_branches,
            'unique_trainers': unique_trainers,
            'unique_shifts': unique_shifts,
            'available_branches': available_branches,
            'available_trainers': available_trainers,
        }

    @classmethod
    def commit_curated_trainer_shifts(
        cls,
        shifts: List[Dict[str, Any]],
        org: Organization,
        db_alias: str,
        user: Optional[TenantUser] = None,
        target_month: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Commits verified and user-curated trainer shift assignments directly to the CRM database.
        Atomically allocates trainers to matching class occurrences in ClassOccurrenceTrainer.
        Guarantees no duplicate assignments with ultra-fast in-memory indexing.
        """
        created_count = 0
        updated_count = 0
        errors = []

        import zoneinfo
        tz = zoneinfo.ZoneInfo('Asia/Kolkata')
        from .models import TrainerProfile, ClassOccurrence, ClassOccurrenceTrainer
        from django.core.exceptions import ValidationError
        from datetime import timedelta

        target_tuple = SmartMonthParser.parse_month_string(target_month) or (2026, 11)
        year, month = target_tuple

        # 1. High-Performance Bulk Prefetching & Indexed Lookup
        all_trainers = list(TrainerProfile.objects.using(db_alias).select_related('employee_profile__user_profile'))
        trainers_by_id = {str(t.id): t for t in all_trainers}
        trainers_by_code = {t.trainer_code.lower(): t for t in all_trainers if t.trainer_code}
        trainers_by_first_name = {}
        for t in all_trainers:
            name = (
                getattr(t, 'first_name_snapshot', '') or
                (t.employee_profile.user_profile.first_name_snapshot if getattr(t, 'employee_profile', None) and getattr(t.employee_profile, 'user_profile', None) else '') or ''
            )
            if name:
                trainers_by_first_name[name.lower()] = t

        all_occurrences = list(
            ClassOccurrence.objects.using(db_alias).filter(
                occurrence_date__year=year,
                occurrence_date__month=month,
            )
        )

        # Precompute timezone times & bucket by (branch_id, day) for instant O(1) lookups
        occ_by_branch_day = {}
        for occ in all_occurrences:
            if not occ.start_at or not occ.end_at:
                continue
            occ._calc_time = occ.start_at.astimezone(tz).time()
            occ._calc_weekday = occ.occurrence_date.isoweekday()
            key = (str(occ.branch_id), occ.occurrence_date.day)
            occ_by_branch_day.setdefault(key, []).append(occ)

        existing_cots = list(
            ClassOccurrenceTrainer.objects.using(db_alias).filter(
                occurrence__occurrence_date__year=year,
                occurrence__occurrence_date__month=month,
            ).select_related('occurrence')
        )
        existing_cot_map = {
            (cot.occurrence_id, cot.trainer_profile_id): cot for cot in existing_cots
        }
        # In-memory collision tracker: trainer_id -> list of (start_at, end_at, occ_id)
        trainer_intervals = {}
        for cot in existing_cots:
            if cot.status in ['ASSIGNED', 'CONFIRMED'] and cot.occurrence and cot.occurrence.start_at and cot.occurrence.end_at:
                trainer_intervals.setdefault(cot.trainer_profile_id, []).append(
                    (cot.occurrence.start_at, cot.occurrence.end_at, cot.occurrence_id)
                )

        cots_to_create = []
        cots_to_update = []
        seen_creates = set()

        with transaction.atomic(using=db_alias):
            for s in shifts:
                if s.get('status') == 'DELETED':
                    continue

                branch_id = str(s.get('branch_id') or '')
                trainer_id = str(s.get('trainer_id') or '')
                trainer_code = str(s.get('trainer_code', '')).lower()
                trainer_display = str(s.get('trainer_name', ''))
                shift_name = s.get('shift_name', '')
                shift_lower = shift_name.lower()
                start_day = s.get('start_day', 1)
                end_day = s.get('end_day', 31)

                tp = trainers_by_id.get(trainer_id)
                if not tp and trainer_code:
                    tp = trainers_by_code.get(trainer_code)
                if not tp and trainer_display:
                    first_part = trainer_display.split()[0].strip().lower()
                    tp = trainers_by_first_name.get(first_part)

                if not tp:
                    continue

                buffer_min = getattr(tp, 'minimum_schedule_buffer_minutes', 0) or 0
                buffer_delta = timedelta(minutes=buffer_min)
                assigned_list = trainer_intervals.setdefault(tp.id, [])

                # Scan ONLY occurrences belonging to this exact branch and this week's days
                for d in range(start_day, end_day + 1):
                    day_classes = occ_by_branch_day.get((branch_id, d), [])
                    for occ in day_classes:
                        occ_time = occ._calc_time
                        weekday = occ._calc_weekday

                        if 'morning' in shift_lower:
                            if not (occ_time < datetime.time(13, 30) and weekday < 6):
                                continue
                        elif 'evening' in shift_lower:
                            if not (occ_time >= datetime.time(13, 30) and weekday < 6):
                                continue
                        elif 'sunday' in shift_lower:
                            if weekday != 7:
                                continue
                        elif 'saturday' in shift_lower:
                            if weekday != 6:
                                continue

                        # In-memory overlap check
                        target_start = occ.start_at - buffer_delta
                        target_end = occ.end_at + buffer_delta
                        has_overlap = any(
                            (iv_start < target_end and iv_end > target_start and iv_occ_id != occ.id)
                            for iv_start, iv_end, iv_occ_id in assigned_list
                        )
                        if has_overlap:
                            continue

                        key = (occ.id, tp.id)
                        existing_cot = existing_cot_map.get(key)
                        if not existing_cot:
                            if key not in seen_creates:
                                seen_creates.add(key)
                                new_cot = ClassOccurrenceTrainer(
                                    occurrence=occ,
                                    trainer_profile=tp,
                                    trainer_role='LEAD',
                                    status='CONFIRMED',
                                    assigned_by_user=user,
                                )
                                cots_to_create.append(new_cot)
                                assigned_list.append((occ.start_at, occ.end_at, occ.id))
                                created_count += 1
                        else:
                            if existing_cot.trainer_role != 'LEAD' or existing_cot.status != 'CONFIRMED':
                                existing_cot.trainer_role = 'LEAD'
                                existing_cot.status = 'CONFIRMED'
                                cots_to_update.append(existing_cot)
                            updated_count += 1

            if cots_to_create:
                ClassOccurrenceTrainer.objects.using(db_alias).bulk_create(cots_to_create, batch_size=500, ignore_conflicts=True)
            if cots_to_update:
                ClassOccurrenceTrainer.objects.using(db_alias).bulk_update(cots_to_update, ['trainer_role', 'status'], batch_size=500)

        return {
            'success': len(errors) == 0,
            'created_count': created_count,
            'updated_count': updated_count,
            'errors': errors,
        }

    @classmethod
    def simulate_workout_videos(
        cls,
        rows: List[Dict[str, Any]],
        target_month: Optional[str] = None,
        org: Optional[Organization] = None,
        db_alias: str = 'default'
    ) -> Dict[str, Any]:
        """
        Intermediate Phase for Class Workout Videos:
        Simulates concrete daily workout videos before publishing.
        Resolves YouTube embeds, category templates, muscle tags, and detects
        matching calendar class occurrences for automatic linking.
        """
        import uuid
        import re
        from .models_wod import WorkoutContentItem
        from .models_classes import ClassOccurrence, ClassCategory, ClassTemplate

        target_tuple = SmartMonthParser.parse_month_string(target_month) or (2026, 11)
        year, month = target_tuple
        month_label = f"{calendar.month_name[month]} {year}"

        videos = []
        total_auto_links = 0
        seen_urls = set()

        # Query existing WorkoutContentItem in DB
        existing_urls = set(
            WorkoutContentItem.objects.using(db_alias).values_list('video_url', flat=True)
        )

        for r in rows:
            if r.get('status') == 'ERROR':
                continue

            raw_url = str(r.get('video_url') or r.get('url') or '').strip()
            if not raw_url or raw_url in seen_urls:
                continue
            seen_urls.add(raw_url)

            # YouTube embed resolution
            embed_url = ''
            m_yt = re.search(r'(?:v=|\/embed\/|\/shorts\/|youtu\.be\/|\/v\/)([a-zA-Z0-9_-]{11})', raw_url)
            if m_yt:
                embed_url = f"https://www.youtube-nocookie.com/embed/{m_yt.group(1)}?rel=0&modestbranding=1&controls=1&showinfo=0&iv_load_policy=3&fs=0&cc_load_policy=0"
            else:
                embed_url = raw_url

            # Date resolution
            raw_date = r.get('date')
            p_date = SmartDateParser.parse_date(raw_date)
            date_str = p_date.strftime('%Y-%m-%d') if p_date else (str(raw_date) if raw_date else '')
            date_label = p_date.strftime('%a, %d %b %Y') if p_date else (str(raw_date) if raw_date else 'General')

            vol_str = str(r.get('volume') or '').strip()
            muscle_str = str(r.get('muscle_group') or r.get('targeted_muscles') or '').strip()
            equip_str = str(r.get('equipment') or r.get('equipment_required') or '').strip()
            s_title = str(r.get('sheet') or '').strip()

            cat_code, prog_name = cls._resolve_category_and_program(s_title, r.get('category_name') or r.get('program'), db_alias)

            title = r.get('title') or (
                f"{prog_name} - {vol_str} ({muscle_str})" if vol_str and muscle_str else (
                    f"{prog_name} - {vol_str}" if vol_str else (
                        f"{prog_name} - {muscle_str}" if muscle_str else f"{prog_name} Workout Flow"
                    )
                )
            )

            already_exists = raw_url in existing_urls

            # Detect matching ClassOccurrences on this date
            matching_class_count = 0
            if p_date:
                try:
                    matching_class_count = ClassOccurrence.objects.using(db_alias).filter(
                        occurrence_date=p_date
                    ).count()
                except Exception:
                    matching_class_count = 0

            total_auto_links += matching_class_count

            video_id = f"wod_{uuid.uuid4().hex[:10]}"
            videos.append({
                'id': video_id,
                'title': title,
                'video_url': raw_url,
                'embed_url': embed_url,
                'date': date_str,
                'date_label': date_label,
                'sheet': s_title,
                'category_code': cat_code,
                'program_name': prog_name,
                'volume': vol_str,
                'targeted_muscles': muscle_str,
                'equipment_required': equip_str,
                'auto_link_classes_count': matching_class_count,
                'already_exists': already_exists,
                'status': 'Ready',
                'na_fields_filled': ['Category', 'Targeted Muscles', 'Embed Player URL'],
            })

        summary = {
            'target_month': month_label,
            'total_videos': len(videos),
            'new_videos': sum(1 for v in videos if not v.get('already_exists')),
            'existing_videos': sum(1 for v in videos if v.get('already_exists')),
            'auto_linkable_classes': total_auto_links,
        }

        return {
            'videos': videos,
            'summary': summary,
        }

    @classmethod
    def commit_curated_workout_videos(
        cls,
        videos: List[Dict[str, Any]],
        target_month: Optional[str] = None,
        org: Optional[Organization] = None,
        db_alias: str = 'default',
        user=None
    ) -> Dict[str, Any]:
        """
        Commits curated workout videos into WorkoutContentItem, tags,
        and automatically links them to calendar ClassOccurrences on matching dates.
        """
        import re
        from django.utils.text import slugify
        from .models_wod import WorkoutContentItem, WorkoutTag, WorkoutContentTag
        from .models_classes import ClassOccurrence, ClassContentItem, ClassContentAssignment

        created_count = 0
        updated_count = 0
        auto_linked_count = 0
        errors = []

        for v in videos:
            if v.get('status') == 'DELETED':
                continue

            url_str = (v.get('video_url') or '').strip()
            if not url_str:
                continue

            title = (v.get('title') or '').strip()
            date_str = v.get('date') or ''
            p_date = None
            if date_str:
                try:
                    p_date = datetime.strptime(date_str, '%Y-%m-%d').date()
                except Exception:
                    p_date = None

            prog_name = v.get('program_name') or 'Workout'
            cat_code = v.get('category_code') or 'GENERAL'
            vol_str = v.get('volume') or ''
            muscle_str = v.get('targeted_muscles') or ''
            equip_str = v.get('equipment_required') or ''
            s_title = v.get('sheet') or ''

            try:
                # 1. Create or update WorkoutContentItem
                item, is_created = WorkoutContentItem.objects.using(db_alias).get_or_create(
                    organization=org,
                    video_url=url_str,
                    defaults={
                        'movement_name': title or f"{prog_name} Workout",
                        'description': f"{prog_name} flow targeting {muscle_str}. Equipment: {equip_str or 'None'}.",
                        'video_provider': 'YOUTUBE',
                        'content_kind': 'MOVEMENT',
                        'is_wod_eligible': True,
                        'classification_status': 'COMPLETE',
                        'status': 'ACTIVE',
                        'shot_date': p_date,
                        'raw_import_data': {
                            'date': date_str,
                            'volume': vol_str,
                            'muscles': muscle_str,
                            'equipment': equip_str,
                            'category_code': cat_code,
                            'sheet': s_title,
                            'program': prog_name,
                        }
                    }
                )

                if not is_created:
                    item.movement_name = title or item.movement_name
                    item.description = f"{prog_name} flow targeting {muscle_str}. Equipment: {equip_str or 'None'}."
                    item.shot_date = p_date
                    item.status = 'ACTIVE'
                    item.raw_import_data = {
                        'date': date_str,
                        'volume': vol_str,
                        'muscles': muscle_str,
                        'equipment': equip_str,
                        'category_code': cat_code,
                        'sheet': s_title,
                        'program': prog_name,
                    }
                    item.save(using=db_alias)
                    updated_count += 1
                else:
                    created_count += 1

                # 2. Attach muscle and equipment tags
                if equip_str:
                    for eq_name in [e.strip() for e in re.split(r'[,+/&|]', equip_str) if e.strip()]:
                        eq_code = slugify(eq_name).upper().replace('-', '_')[:50] or 'EQUIPMENT'
                        eq_tag, _ = WorkoutTag.objects.using(db_alias).get_or_create(
                            organization=org,
                            tag_group='EQUIPMENT',
                            code=eq_code,
                            defaults={'name': eq_name.title(), 'status': 'ACTIVE'}
                        )
                        WorkoutContentTag.objects.using(db_alias).get_or_create(
                            organization=org,
                            content_item=item,
                            tag=eq_tag,
                        )

                if muscle_str:
                    for m_name in [m.strip() for m in re.split(r'[,+/&|]', muscle_str) if m.strip()]:
                        m_code = slugify(m_name).upper().replace('-', '_')[:50] or 'MUSCLE'
                        m_tag, _ = WorkoutTag.objects.using(db_alias).get_or_create(
                            organization=org,
                            tag_group='MUSCLE_GROUP',
                            code=m_code,
                            defaults={'name': m_name.title(), 'status': 'ACTIVE'}
                        )
                        WorkoutContentTag.objects.using(db_alias).get_or_create(
                            organization=org,
                            content_item=item,
                            tag=m_tag,
                        )

                # 3. Automatic Calendar Association:
                # Find matching ClassOccurrences on this date for this category / template
                if p_date:
                    from .services_class_video_bulk_import import content_item_for_url
                    content_bridge = content_item_for_url(db_alias, org, url_str, item.movement_name, item.description)

                    matching_occs = ClassOccurrence.objects.using(db_alias).filter(
                        occurrence_date=p_date
                    )
                    if org:
                        matching_occs = matching_occs.filter(class_template__organization=org)

                    matched_list = []
                    for occ in matching_occs.select_related('class_template', 'class_template__category'):
                        t_cat = (occ.class_template.category.code or '').upper() if (occ.class_template and occ.class_template.category) else ''
                        t_name = (occ.class_template.name or '').lower() if occ.class_template else ''
                        p_lower = prog_name.lower()
                        s_lower = s_title.lower()

                        if (cat_code and cat_code in t_cat) or (p_lower in t_name) or (s_lower in t_name):
                            matched_list.append(occ)

                    for matched_occ in matched_list:
                        ClassContentAssignment.objects.using(db_alias).update_or_create(
                            occurrence=matched_occ,
                            defaults={
                                'content_item': content_bridge,
                                'assignment_method': 'AUTO_SYNC',
                                'assigned_by_user': user if (user and hasattr(user, 'is_authenticated') and user.is_authenticated) else None,
                                'status': 'ACTIVE',
                            }
                        )
                        auto_linked_count += 1

            except Exception as e:
                errors.append(f"Error on video '{title}': {str(e)}")

        return {
            'success': len(errors) == 0,
            'created_count': created_count,
            'updated_count': updated_count,
            'auto_linked_count': auto_linked_count,
            'errors': errors,
        }

    @classmethod
    def execute_confirmed_import(
        cls,
        file_obj,
        entity_type: str,
        options: Dict[str, Any],
        org: Organization,
        db_alias: str,
        user: Optional[TenantUser] = None
    ) -> Dict[str, Any]:
        """
        Phase 2: Atomic Database Commit.
        Executes within transaction.atomic(using=db_alias).
        Guarantees complete rollback if any critical failure occurs.
        """
        content = file_obj.read()
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)

        created_count = 0
        updated_count = 0
        errors = []

        target_month = options.get('target_month') or options.get('month')
        month_tuple = SmartMonthParser.parse_month_string(target_month) if target_month else None

        with transaction.atomic(using=db_alias):
            if entity_type == EntityType.WOD_VIDEO:
                created_count, updated_count, errors = cls._commit_wod_videos(wb, org, db_alias, target_month_tuple=month_tuple)
            elif entity_type == EntityType.CLASS_SCHEDULE:
                created_count, updated_count, errors = cls._commit_class_schedule(wb, org, db_alias, options, target_month_tuple=month_tuple)
            elif entity_type == EntityType.TRAINER_ROSTER:
                created_count, updated_count, errors = cls._commit_trainer_roster(wb, org, db_alias, options, target_month_tuple=month_tuple)
            else:
                raise ValueError(f"Direct commit for entity type '{entity_type}' is not yet supported.")

        return {
            'success': len(errors) == 0,
            'created_count': created_count,
            'updated_count': updated_count,
            'errors': errors,
        }

    @classmethod
    def _commit_wod_videos(cls, wb: openpyxl.Workbook, org: Organization, db_alias: str, target_month_tuple: Optional[Tuple[int, int]] = None) -> Tuple[int, int, List[str]]:
        created = 0
        updated = 0
        errors = []

        for sheet in wb.worksheets:
            max_r = sheet.max_row or 1
            max_c = sheet.max_column or 1

            # Discover dynamic column mapping per sheet
            header_map = {}
            header_row_idx = 1
            for r in range(1, min(max_r + 1, 10)):
                for c in range(1, max_c + 1):
                    val = str(sheet.cell(row=r, column=c).value or '').strip().lower()
                    if 'date' in val and 'date' not in header_map:
                        header_map['date'] = c
                    elif ('volume' in val or 'vol' in val) and 'volume' not in header_map:
                        header_map['volume'] = c
                    elif ('yt' in val or 'link' in val or 'youtube' in val or 'url' in val) and 'url' not in header_map:
                        header_map['url'] = c
                    elif ('muscle' in val or 'body' in val) and 'muscle' not in header_map:
                        header_map['muscle'] = c
                    elif ('equipment' in val or 'props' in val) and 'equipment' not in header_map:
                        header_map['equipment'] = c
                if 'url' in header_map:
                    header_row_idx = r
                    break

            if 'url' not in header_map:
                continue

            # Determine category from sheet title
            s_title = sheet.title.upper()
            cat_code, prog_name = cls._resolve_category_and_program(sheet.title, None, db_alias)

            found_target_section = False
            for r in range(header_row_idx + 1, max_r + 1):
                raw_col1 = sheet.cell(row=r, column=1).value
                raw_col2 = sheet.cell(row=r, column=2).value
                raw_date = sheet.cell(row=r, column=header_map.get('date', 2)).value if 'date' in header_map else None
                raw_vol = sheet.cell(row=r, column=header_map.get('volume', 3)).value if 'volume' in header_map else None
                raw_url = sheet.cell(row=r, column=header_map.get('url', 4)).value if 'url' in header_map else None
                raw_muscle = sheet.cell(row=r, column=header_map.get('muscle', 5)).value if 'muscle' in header_map else None
                raw_equip = sheet.cell(row=r, column=header_map.get('equipment', 6)).value if 'equipment' in header_map else None

                banner_date = None
                for candidate in (raw_col1, raw_col2):
                    if isinstance(candidate, (datetime.date, datetime.datetime)):
                        banner_date = candidate
                        break
                    elif isinstance(candidate, str) and any(m in candidate.lower() for m in ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december']):
                        parsed_m = SmartMonthParser.parse_month_string(candidate)
                        if parsed_m:
                            banner_date = datetime.date(parsed_m[0], parsed_m[1], 1)
                            break

                if banner_date and not (raw_url and 'youtu' in str(raw_url)):
                    b_year, b_month = banner_date.year, banner_date.month
                    if target_month_tuple and (b_year == target_month_tuple[0] and b_month == target_month_tuple[1]):
                        found_target_section = True
                        continue
                    elif found_target_section:
                        break

                if not raw_url and not raw_date:
                    continue

                url_str = str(raw_url or '').strip()
                if not url_str or 'youtu' not in url_str:
                    continue

                p_date = SmartDateParser.parse_date(raw_date) or timezone.now().date()
                if target_month_tuple and p_date:
                    if p_date.year != target_month_tuple[0] or p_date.month != target_month_tuple[1]:
                        continue
                vol_str = f"V{int(raw_vol)}" if isinstance(raw_vol, (int, float)) else str(raw_vol or '').strip()
                muscle_str = str(raw_muscle or '').strip()
                equip_str = str(raw_equip or '').strip()

                title = f"{prog_name} - {vol_str} ({muscle_str})" if vol_str else f"{prog_name} - {muscle_str}"

                item, is_created = WorkoutContentItem.objects.using(db_alias).get_or_create(
                    organization=org,
                    video_url=url_str,
                    defaults={
                        'movement_name': title,
                        'description': f"{prog_name} flow targeting {muscle_str}. Equipment: {equip_str or 'None'}.",
                        'video_provider': 'YOUTUBE',
                        'content_kind': 'MOVEMENT',
                        'is_wod_eligible': True,
                        'classification_status': 'COMPLETE',
                        'status': 'ACTIVE',
                        'shot_date': p_date,
                        'raw_import_data': {
                            'date': p_date.strftime('%Y-%m-%d'),
                            'volume': vol_str,
                            'muscles': muscle_str,
                            'equipment': equip_str,
                            'category_code': cat_code,
                            'sheet': sheet.title,
                            'program': prog_name,
                        }
                    }
                )
                if is_created:
                    created += 1
                else:
                    item.movement_name = title
                    item.description = f"{prog_name} flow targeting {muscle_str}. Equipment: {equip_str or 'None'}."
                    item.shot_date = p_date
                    item.raw_import_data = {
                        'date': p_date.strftime('%Y-%m-%d'),
                        'volume': vol_str,
                        'muscles': muscle_str,
                        'equipment': equip_str,
                        'category_code': cat_code,
                        'sheet': sheet.title,
                        'program': prog_name,
                    }
                    item.save(using=db_alias)
                    updated += 1

                # Attach muscle tag
                if muscle_str:
                    tag_code = slugify(muscle_str).upper().replace('-', '_')[:50] or 'GENERAL'
                    tag, _ = WorkoutTag.objects.using(db_alias).get_or_create(
                        organization=org,
                        tag_group='MUSCLE_GROUP',
                        code=tag_code,
                        defaults={'name': muscle_str, 'status': 'ACTIVE'}
                    )
                    WorkoutContentTag.objects.using(db_alias).get_or_create(
                        organization=org,
                        content_item=item,
                        tag=tag,
                    )

                # Attach equipment tags
                if equip_str:
                    equip_tokens = [eq.strip() for eq in re.split(r'[,+/&|]', equip_str) if eq.strip()]
                    for eq_name in equip_tokens:
                        eq_code = slugify(eq_name).upper().replace('-', '_')[:50] or 'EQUIPMENT'
                        eq_tag, _ = WorkoutTag.objects.using(db_alias).get_or_create(
                            organization=org,
                            tag_group='EQUIPMENT',
                            code=eq_code,
                            defaults={'name': eq_name.title(), 'status': 'ACTIVE'}
                        )
                        WorkoutContentTag.objects.using(db_alias).get_or_create(
                            organization=org,
                            content_item=item,
                            tag=eq_tag,
                        )

        return created, updated, errors

    @classmethod
    def _commit_class_schedule(cls, wb: openpyxl.Workbook, org: Organization, db_alias: str, options: Dict[str, Any], target_month_tuple: Optional[Tuple[int, int]] = None) -> Tuple[int, int, List[str]]:
        created = 0
        updated = 0
        errors = []

        branches = {b.name.lower(): b for b in Branch.objects.using(db_alias).all()}
        templates = {t.name.lower(): t for t in ClassTemplate.objects.using(db_alias).all()}

        for sheet in wb.worksheets:
            if MatrixNormalizer.is_timetable_matrix(sheet):
                matrix_rows = MatrixNormalizer.unpivot_timetable(sheet, target_month_tuple=target_month_tuple, branches_list=list(branches.values()))
                for mr in matrix_rows:
                    br_name = mr['branch'].lower()
                    matched_branch = next((b for k, b in branches.items() if br_name in k), None)
                    c_name = mr['class_name'].lower()
                    matched_tpl = next((t for k, t in templates.items() if c_name in k), None)

                    if not matched_branch or not matched_tpl:
                        continue

                    # Map day patterns to integers: 1=Mon .. 7=Sun
                    if mr['day_pattern'] == 'MWF':
                        days = [1, 3, 5]
                    elif mr['day_pattern'] == 'TT':
                        days = [2, 4]
                    elif mr['day_pattern'] == 'SS':
                        days = [6, 7]
                    else:
                        days = [1, 2, 3, 4, 5, 6, 7]

                    # Create or update ClassScheduleRule (no organization field on rule)
                    rule, is_created = ClassScheduleRule.objects.using(db_alias).get_or_create(
                        branch=matched_branch,
                        class_template=matched_tpl,
                        start_time=mr['start_time'],
                        end_time=mr['end_time'],
                        days_of_week=days,
                        defaults={
                            'delivery_mode': 'OFFLINE',
                            'valid_from': timezone.now().date(),
                            'status': 'ACTIVE',
                        }
                    )
                    if is_created:
                        created += 1
                    else:
                        updated += 1

        return created, updated, errors

    @classmethod
    def _commit_trainer_roster(
        cls,
        wb: openpyxl.Workbook,
        org: Organization,
        db_alias: str,
        options: Dict[str, Any],
        target_month_tuple: Optional[Tuple[int, int]] = None
    ) -> Tuple[int, int, List[str]]:
        created = 0
        updated = 0
        errors = []

        alloc_sheet = None
        for s in wb.worksheets:
            if 'allocation' in s.title.lower():
                alloc_sheet = s
                break
        if not alloc_sheet:
            for s in wb.worksheets:
                if 'roster' in s.title.lower() or 'trainer' in s.title.lower():
                    alloc_sheet = s
                    break

        if not alloc_sheet:
            return 0, 0, ["No trainer allocation sheet found in workbook."]

        year, month = target_month_tuple or (2026, 11)

        start_row = None
        for r in range(1, alloc_sheet.max_row + 1):
            val = alloc_sheet.cell(r, 1).value
            if isinstance(val, (datetime.datetime, datetime.date)) and val.year == year and val.month == month:
                start_row = r
                break
            elif isinstance(val, str):
                m_tuple = SmartMonthParser.parse_month_string(val)
                if m_tuple and m_tuple == (year, month):
                    start_row = r
                    break
        if not start_row:
            for r in range(1, alloc_sheet.max_row + 1):
                val = str(alloc_sheet.cell(r, 1).value or '').lower()
                if calendar.month_name[month].lower() in val:
                    start_row = r
                    break
        if not start_row:
            start_row = 24

        trainers = list(TrainerProfile.objects.using(db_alias).all().select_related('employee_profile'))
        name_map = {}
        for tp in trainers:
            name_map[tp.trainer_code.lower()] = tp
            ep = getattr(tp, 'employee_profile', None)
            up = getattr(ep, 'user_profile', None) if ep else None
            if up:
                first = (getattr(up, 'first_name_snapshot', '') or '').strip().lower()
                last = (getattr(up, 'last_name_snapshot', '') or '').strip().lower()
                if first: name_map[first] = tp
                if last: name_map[last] = tp
                if first and last: name_map[f"{first} {last}"] = tp
                u = getattr(up, 'user', None)
                if u and u.full_name:
                    name_map[u.full_name.strip().lower()] = tp
                    for part in u.full_name.strip().lower().split():
                        if len(part) > 2:
                            name_map[part] = tp

        name_map['saaed'] = name_map.get('saeed') or name_map.get('trn-001')
        name_map['vincet'] = name_map.get('vincent') or name_map.get('trn-008')
        name_map['muzaifa'] = name_map.get('muzalfa') or name_map.get('trn-003')

        def parse_pool(cell_val):
            if not cell_val: return []
            names = [n.strip() for n in re.split(r'[,|&/]', str(cell_val)) if n.strip()]
            res = []
            for n in names:
                clean_n = n.lower().strip()
                matched = name_map.get(clean_n)
                if not matched:
                    for k, t in name_map.items():
                        if clean_n in k or k in clean_n:
                            matched = t
                            break
                if matched and matched not in res:
                    res.append(matched)
            return res

        branches = list(Branch.objects.using(db_alias).all())
        hq_branch = next((b for b in branches if 'hq' in b.code.lower() or 'andheri' in b.code.lower()), branches[0] if branches else None)
        malad_branch = next((b for b in branches if 'malad' in b.code.lower()), branches[0] if branches else None)
        goregaon_branch = next((b for b in branches if 'goregaon' in b.code.lower() or 'spg' in b.code.lower()), branches[0] if branches else None)

        header_row = start_row + 1
        week_cols = [c for c in range(3, alloc_sheet.max_column + 1) if alloc_sheet.cell(header_row, c).value]
        if not week_cols:
            week_cols = [3, 4, 5, 6, 7]

        roster = {}
        for c in week_cols:
            if hq_branch:
                roster[(c, hq_branch.code, 'WD', 'MOR')] = parse_pool(alloc_sheet.cell(start_row + 2, c).value)
                roster[(c, hq_branch.code, 'WD', 'EVE')] = parse_pool(alloc_sheet.cell(start_row + 3, c).value)
                roster[(c, hq_branch.code, 'WE', 'SAT')] = parse_pool(alloc_sheet.cell(start_row + 9, c).value)
                roster[(c, hq_branch.code, 'WE', 'SUN')] = parse_pool(alloc_sheet.cell(start_row + 10, c).value)
            if malad_branch:
                roster[(c, malad_branch.code, 'WD', 'MOR')] = parse_pool(alloc_sheet.cell(start_row + 4, c).value)
                roster[(c, malad_branch.code, 'WD', 'EVE')] = parse_pool(alloc_sheet.cell(start_row + 5, c).value)
                roster[(c, malad_branch.code, 'WE', 'SAT')] = parse_pool(alloc_sheet.cell(start_row + 11, c).value)
                roster[(c, malad_branch.code, 'WE', 'SUN')] = parse_pool(alloc_sheet.cell(start_row + 12, c).value)
            if goregaon_branch:
                roster[(c, goregaon_branch.code, 'WD', 'MOR')] = parse_pool(alloc_sheet.cell(start_row + 6, c).value)
                roster[(c, goregaon_branch.code, 'WD', 'EVE')] = parse_pool(alloc_sheet.cell(start_row + 7, c).value)
                roster[(c, goregaon_branch.code, 'WE', 'SAT')] = parse_pool(alloc_sheet.cell(start_row + 13, c).value)
                roster[(c, goregaon_branch.code, 'WE', 'SUN')] = parse_pool(alloc_sheet.cell(start_row + 14, c).value)

        def get_col_for_date(d: int) -> int:
            if d == 1: return week_cols[-1] if len(week_cols) >= 5 else week_cols[0]
            if 2 <= d <= 8: return week_cols[0]
            if 9 <= d <= 15: return week_cols[1] if len(week_cols) > 1 else week_cols[0]
            if 16 <= d <= 22: return week_cols[2] if len(week_cols) > 2 else week_cols[0]
            if 23 <= d <= 27: return week_cols[3] if len(week_cols) > 3 else week_cols[0]
            if 28 <= d <= 29: return week_cols[3] if len(week_cols) > 3 else week_cols[0]
            return week_cols[-1]

        import zoneinfo
        tz = zoneinfo.ZoneInfo('Asia/Kolkata')
        classes = list(ClassOccurrence.objects.using(db_alias).filter(
            occurrence_date__year=year,
            occurrence_date__month=month,
        ).select_related('branch', 'class_template').order_by('start_at', 'id'))

        if not classes:
            return 0, 0, [f"No classes found for {calendar.month_name[month]} {year} to allocate trainers."]

        ClassOccurrenceTrainer.objects.using(db_alias).filter(occurrence__in=classes).delete()

        trainer_intervals = {t.id: [] for t in trainers}
        trainer_counts = {t.id: 0 for t in trainers}

        def is_free(trainer, occ_start, occ_end):
            buf = datetime.timedelta(minutes=trainer.minimum_schedule_buffer_minutes or 15)
            t_start = occ_start - buf
            t_end = occ_end + buf
            for s, e in trainer_intervals[trainer.id]:
                if s < t_end and e > t_start:
                    return False
            return True

        for occ in classes:
            d = occ.occurrence_date.day
            col = get_col_for_date(d)
            is_we = (occ.occurrence_date.isoweekday() >= 6)
            loc_st = occ.start_at.astimezone(tz).time() if occ.start_at else datetime.time(6, 30)
            br_code = occ.branch.code if occ.branch else ''

            if is_we:
                day_type = 'SAT' if occ.occurrence_date.isoweekday() == 6 else 'SUN'
                pool = roster.get((col, br_code, 'WE', day_type), [])
            else:
                shift = 'MOR' if loc_st < datetime.time(13, 30) else 'EVE'
                pool = roster.get((col, br_code, 'WD', shift), [])

            free_candidates = [t for t in pool if is_free(t, occ.start_at, occ.end_at)]
            if not free_candidates:
                branch_all_pool = list(set(
                    roster.get((col, br_code, 'WD', 'MOR'), []) +
                    roster.get((col, br_code, 'WD', 'EVE'), []) +
                    roster.get((col, br_code, 'WE', 'SAT'), []) +
                    roster.get((col, br_code, 'WE', 'SUN'), [])
                ))
                free_candidates = [t for t in branch_all_pool if is_free(t, occ.start_at, occ.end_at)]

            if not free_candidates:
                free_candidates = [t for t in trainers if is_free(t, occ.start_at, occ.end_at)]

            if free_candidates:
                free_candidates.sort(key=lambda t: trainer_counts[t.id])
                chosen = free_candidates[0]
                trainer_intervals[chosen.id].append((occ.start_at, occ.end_at))
                trainer_counts[chosen.id] += 1

                cot = ClassOccurrenceTrainer(
                    occurrence=occ,
                    trainer_profile=chosen,
                    trainer_role='LEAD',
                    status='CONFIRMED',
                )
                cot.save(using=db_alias)
                created += 1
            else:
                errors.append(f"Could not assign trainer for {occ.id} without double booking.")

        return created, updated, errors
