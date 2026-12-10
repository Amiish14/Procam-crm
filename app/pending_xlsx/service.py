"""CRM-EXCEL-ROUNDTRIP-01: my pending leads, out to Excel and back.

The owner (or a named delegate) downloads every open lead waiting on
them, fills only the yellow cells, and uploads the file. Nothing is
written on upload: the file is read, every row is checked, and a
preview says what would change. Only a confirmed preview is applied,
and every change goes through the same doors the lead screen uses --
so the stage rules, the lost reasons, the reassignment reason and the
audit trail are the screen's own, not a second copy of them.

Rules the preview enforces before anything is sent:
  * only the yellow columns are read; the grey ones are ignored;
  * the lead must be in the file that was exported (the hidden
    version column) and must not have changed since -- a lead edited
    on screen after the download is reported as a conflict, not
    overwritten;
  * stage and lost reason come from the CRM's own lists;
  * Lost needs a lost reason, and "Others" needs a remark;
  * dates are real dates; a new owner must be an active employee.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import uuid
from datetime import date, datetime

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill, Protection
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

LOCKED = PatternFill('solid', fgColor='E5E7EB')
EDIT = PatternFill('solid', fgColor='FFF7CC')
HEAD = PatternFill('solid', fgColor='0A0B0F')
HEAD_FONT = Font(color='FFFFFF', bold=True, size=10, name='Arial')
BODY_FONT = Font(name='Arial', size=10)

#: (header, kind) -- kind 'ro' is read only (grey), 'ed' editable.
COLUMNS = [
    ('Lead ID', 'ro'), ('Company', 'ro'), ('Project', 'ro'),
    ('Vertical', 'ro'), ('Owner', 'ro'), ('Stage now', 'ro'),
    ('Follow-up now', 'ro'),
    ('New stage', 'ed'), ('New follow-up (YYYY-MM-DD)', 'ed'),
    ('Next action', 'ed'), ('New owner (employee code)', 'ed'),
    ('Lost reason', 'ed'), ('Remark', 'ed'),
    ('Version (do not edit)', 'ro'),
]
HEADERS = [c[0] for c in COLUMNS]
MAX_ROWS = 1500


def _stage_dir():
    path = os.path.join(tempfile.gettempdir(), 'crm_pending_xlsx')
    os.makedirs(path, exist_ok=True)
    return path


def version_of(lead):
    # To the microsecond: two edits in one second are still two edits.
    return (lead.updated_at or lead.created_at or datetime(2000, 1, 1)
            ).isoformat()


def open_leads_for(owner_code):
    """The open leads this person owns or is second owner on."""
    from app import Lead, STAGES_TERMINAL, db
    q = (Lead.query
         .filter(db.or_(Lead.assigned_to == owner_code,
                        Lead.secondary_owner == owner_code))
         .filter(~Lead.stage.in_(list(STAGES_TERMINAL)))
         .filter(Lead.is_archived.isnot(True),
                 Lead.junk_deleted.isnot(True),
                 Lead.merged_into_id.is_(None)))
    return (q.order_by(Lead.followup_date.is_(None), Lead.followup_date,
                       Lead.id).limit(MAX_ROWS).all())


def build(owner_code, owner_name, stages, reasons):
    """The workbook: one DATA sheet, a LISTS sheet, a HOW TO sheet."""
    leads = open_leads_for(owner_code)
    wb = Workbook()
    ws = wb.active
    ws.title = 'DATA'
    ws.append(HEADERS)
    for i, (h, kind) in enumerate(COLUMNS, start=1):
        c = ws.cell(row=1, column=i)
        c.fill, c.font = HEAD, HEAD_FONT
        c.alignment = Alignment(wrap_text=True, vertical='center')
        ws.column_dimensions[get_column_letter(i)].width = (
            10 if h == 'Lead ID' else 26 if kind == 'ed' else 22)
    for lead in leads:
        ws.append([lead.id, lead.company or '', (lead.project or '')[:200],
                   lead.procam_vertical or '',
                   lead.assigned_name or lead.assigned_to or '',
                   lead.stage or '',
                   lead.followup_date.isoformat() if lead.followup_date else '',
                   '', '', '', '', '', '', version_of(lead)])
    last = ws.max_row
    for r in range(2, last + 1):
        for i, (_h, kind) in enumerate(COLUMNS, start=1):
            c = ws.cell(row=r, column=i)
            c.font = BODY_FONT
            if kind == 'ed':
                c.fill = EDIT
                c.protection = Protection(locked=False)
            else:
                c.fill = LOCKED
    ws.freeze_panes = 'B2'
    ws.column_dimensions[get_column_letter(len(COLUMNS))].hidden = True

    lists = wb.create_sheet('LISTS')
    lists.append(['Stages', 'Lost reasons'])
    for i in range(max(len(stages), len(reasons))):
        lists.append([stages[i] if i < len(stages) else None,
                      reasons[i] if i < len(reasons) else None])
    lists.sheet_state = 'hidden'
    if last >= 2:
        col = {h: get_column_letter(i) for i, (h, _k) in
               enumerate(COLUMNS, start=1)}
        dv_stage = DataValidation(
            type='list', formula1=f'=LISTS!$A$2:$A${len(stages) + 1}',
            allow_blank=True)
        dv_reason = DataValidation(
            type='list', formula1=f'=LISTS!$B$2:$B${len(reasons) + 1}',
            allow_blank=True)
        ws.add_data_validation(dv_stage)
        ws.add_data_validation(dv_reason)
        dv_stage.add(f"{col['New stage']}2:{col['New stage']}{last}")
        dv_reason.add(f"{col['Lost reason']}2:{col['Lost reason']}{last}")
    ws.protection.sheet = True
    ws.protection.formatColumns = False
    ws.protection.formatRows = False
    ws.protection.autoFilter = False

    how = wb.create_sheet('HOW TO')
    for line in (
            f'Pending leads for {owner_name or owner_code}, '
            f'{date.today():%d %b %Y}.',
            'Fill only the yellow cells. Grey cells are not read.',
            'Leave a yellow cell empty to change nothing in it.',
            'New stage and Lost reason: pick from the list.',
            'Lost needs a Lost reason; "Others" also needs a Remark.',
            'New owner: an employee code. A Remark is used as the reason.',
            'Remark alone is saved as a note on the lead.',
            'Upload the same file back on the CRM page; you will see a '
            'preview before anything is saved.'):
        how.append([line])
    how.column_dimensions['A'].width = 100
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf, len(leads)


def _cell(v):
    if v is None:
        return ''
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return str(v).strip()


def read(stream):
    """[{header: value}] from the uploaded file, or raise ValueError."""
    try:
        wb = load_workbook(stream, data_only=True)
    except Exception as exc:                              # noqa: BLE001
        raise ValueError('That is not an Excel file this page made.') from exc
    if 'DATA' not in wb.sheetnames:
        raise ValueError('No DATA sheet: upload the file downloaded here.')
    ws = wb['DATA']
    head = [_cell(c.value) for c in ws[1]]
    missing = [h for h in HEADERS if h not in head]
    if missing:
        raise ValueError('Columns missing or renamed: ' + ', '.join(missing))
    idx = {h: head.index(h) for h in HEADERS}
    rows = []
    for r in ws.iter_rows(min_row=2, values_only=True):
        if r is None or all(v in (None, '') for v in r):
            continue
        rows.append({h: _cell(r[i]) if i < len(r) else ''
                     for h, i in idx.items()})
        if len(rows) > MAX_ROWS:
            raise ValueError(f'More than {MAX_ROWS} rows.')
    return rows


def check(rows, *, stages, reasons, active_codes, lead_lookup):
    """[(lead_id, changes, errors, note)] -- nothing is written.

    `changes` is what would be sent; `errors` stop the row; a row with
    no yellow cell filled is dropped as unchanged.
    """
    out = []
    stage_set = {s.lower(): s for s in stages}
    reason_set = {r.lower(): r for r in reasons}
    for row in rows:
        lid = row['Lead ID']
        errors, changes = [], {}
        new_stage = row['New stage']
        follow = row['New follow-up (YYYY-MM-DD)']
        nxt = row['Next action']
        owner = row['New owner (employee code)'].upper()
        lost = row['Lost reason']
        remark = row['Remark']
        if not any((new_stage, follow, nxt, owner, lost, remark)):
            continue
        if not str(lid).isdigit():
            out.append((lid, {}, ['Lead ID is not a number.'], ''))
            continue
        lead = lead_lookup(int(lid))
        if lead is None:
            out.append((int(lid), {}, ['No such lead, or not yours to edit.'], ''))
            continue
        if version_of(lead) != row['Version (do not edit)']:
            out.append((lead.id, {}, ['Changed on screen since the download '
                                      '-- download again and redo this row.'],
                        lead.company or ''))
            continue
        if new_stage:
            canon = stage_set.get(new_stage.lower())
            if not canon:
                errors.append(f'Stage "{new_stage}" is not on the list.')
            elif canon != (lead.stage or ''):
                changes['stage'] = canon
        if lost:
            canon_r = reason_set.get(lost.lower())
            if not canon_r:
                errors.append(f'Lost reason "{lost}" is not on the list.')
            else:
                changes['lost_reason'] = canon_r
        if changes.get('stage') == 'Lost':
            if 'lost_reason' not in changes:
                errors.append('Lost needs a Lost reason.')
            elif changes['lost_reason'] == 'Others' and len(remark) < 3:
                errors.append('Lost reason "Others" needs a Remark.')
        elif 'lost_reason' in changes:
            errors.append('A Lost reason is only read when New stage is Lost.')
        if follow:
            try:
                d = datetime.strptime(follow[:10], '%Y-%m-%d').date()
                if d < date.today():
                    errors.append('Follow-up is in the past.')
                else:
                    changes['followup'] = d.isoformat()
            except ValueError:
                errors.append(f'Follow-up "{follow}" is not a date (YYYY-MM-DD).')
        if nxt:
            changes['next_action'] = nxt[:200]
        if owner:
            if owner not in active_codes:
                errors.append(f'Owner "{owner}" is not an active employee code.')
            elif owner != (lead.assigned_to or '').upper():
                changes['assigned_to'] = owner
                if len(remark) < 3:
                    errors.append('A new owner needs a Remark (the reason).')
        if remark:
            changes['remark'] = remark[:1000]
        out.append((lead.id, changes, errors, lead.company or ''))
    return out


def stage_preview(owner_code, checked, actor):
    token = uuid.uuid4().hex
    path = os.path.join(_stage_dir(), f'{token}.json')
    with open(path, 'w') as fh:
        json.dump({'owner': owner_code, 'actor': actor,
                   'at': datetime.utcnow().isoformat(),
                   'rows': [[lid, ch, er, co] for lid, ch, er, co in checked]},
                  fh)
    return token


def load_preview(token):
    if not token or not token.isalnum():
        return None
    path = os.path.join(_stage_dir(), f'{token}.json')
    if not os.path.exists(path):
        return None
    with open(path) as fh:
        data = json.load(fh)
    return data, path
