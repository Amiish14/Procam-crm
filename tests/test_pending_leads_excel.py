"""CRM-EXCEL-ROUNDTRIP-01: download pending leads, fill, preview, apply."""
import io
from datetime import date, timedelta

from openpyxl import load_workbook

from tests.test_lead_popup_v2 import (  # noqa: F401
    flask_app, db, _lead, _client, _clean, OWNER, OTHER)


def _download(c):
    r = c.get(f'/pending-excel/download?owner={OWNER}')
    assert r.status_code == 200, r.data[:200]
    return load_workbook(io.BytesIO(r.data))


def _row_of(ws, lid):
    head = [c.value for c in ws[1]]
    for r in range(2, ws.max_row + 1):
        if ws.cell(row=r, column=1).value == lid:
            return r, {h: i + 1 for i, h in enumerate(head)}
    raise AssertionError(f'lead {lid} not in the sheet')


def _upload(c, wb):
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return c.post('/pending-excel/preview',
                  data={'owner': OWNER, 'file': (buf, 'p.xlsx')},
                  content_type='multipart/form-data').get_json()


def test_only_my_open_leads_are_in_the_file_and_grey_cells_are_ignored():
    with flask_app.app_context():
        mine = _lead(stage='New'); theirs = _lead(owner=OTHER); closed = _lead(stage='Lost')
        db.session.commit(); ids = (mine.id, theirs.id, closed.id)
    c = _client()
    wb = _download(c)
    listed = {wb['DATA'].cell(row=r, column=1).value for r in range(2, wb['DATA'].max_row + 1)}
    assert ids[0] in listed and ids[1] not in listed and ids[2] not in listed
    ws = wb['DATA']; r, col = _row_of(ws, ids[0])
    ws.cell(row=r, column=col['Company']).value = 'TAMPERED'
    d = _upload(c, wb)
    assert d['ok'] and d['will_apply'] == 0 and d['rows'] == []


def test_a_follow_up_and_remark_apply_through_the_lead_screen():
    with flask_app.app_context():
        lead = _lead(stage='New'); db.session.commit(); lid = lead.id
    c = _client()
    wb = _download(c); ws = wb['DATA']; r, col = _row_of(ws, lid)
    when = (date.today() + timedelta(days=3)).isoformat()
    ws.cell(row=r, column=col['New follow-up (YYYY-MM-DD)']).value = when
    ws.cell(row=r, column=col['Next action']).value = 'Call the buyer'
    ws.cell(row=r, column=col['Remark']).value = 'Spoke on phone'
    d = _upload(c, wb)
    assert d['ok'] and d['will_apply'] == 1, d
    res = c.post('/pending-excel/apply', json={'token': d['token']}).get_json()
    assert res['ok'] and len(res['applied']) == 1, res
    with flask_app.app_context():
        from app import Lead, LeadNote
        got = db.session.get(Lead, lid)
        assert got.followup_date.isoformat() == when
        assert got.next_action == 'Call the buyer'
        assert LeadNote.query.filter_by(lead_id=lid).filter(
            LeadNote.note_text.like('Excel update:%')).count() == 1


def test_bad_rows_are_refused_in_the_preview():
    with flask_app.app_context():
        a = _lead(stage='New'); b = _lead(stage='New'); e = _lead(stage='New')
        db.session.commit(); ids = (a.id, b.id, e.id)
    c = _client()
    wb = _download(c); ws = wb['DATA']
    r, col = _row_of(ws, ids[0]); ws.cell(row=r, column=col['New stage']).value = 'Lost'
    r, col = _row_of(ws, ids[1]); ws.cell(row=r, column=col['New follow-up (YYYY-MM-DD)']).value = 'next week'
    r, col = _row_of(ws, ids[2]); ws.cell(row=r, column=col['Next action']).value = 'x'
    with flask_app.app_context():
        from app import Lead
        db.session.get(Lead, ids[2]).project = 'edited on screen'
        db.session.commit()
    d = _upload(c, wb)
    errs = {row['lead_id']: ' '.join(row['errors']) for row in d['rows']}
    assert 'Lost needs a Lost reason' in errs[ids[0]]
    assert 'not a date' in errs[ids[1]]
    assert 'Changed on screen' in errs[ids[2]]
    assert d['will_apply'] == 0


def test_someone_else_cannot_download_my_leads():
    c = _client(code=OTHER)
    assert c.get(f'/pending-excel/download?owner={OWNER}').status_code == 403


def test_lost_with_a_reason_closes_through_the_close_door():
    with flask_app.app_context():
        from app import lost_reasons
        reason = [r for r in lost_reasons() if r != 'Others'][0]
        lead = _lead(stage='New'); db.session.commit(); lid = lead.id
    c = _client()
    wb = _download(c); ws = wb['DATA']; r, col = _row_of(ws, lid)
    ws.cell(row=r, column=col['New stage']).value = 'Lost'
    ws.cell(row=r, column=col['Lost reason']).value = reason
    d = _upload(c, wb)
    assert d['will_apply'] == 1, d
    res = c.post('/pending-excel/apply', json={'token': d['token']}).get_json()
    assert len(res['applied']) == 1, res
    with flask_app.app_context():
        from app import Lead
        got = db.session.get(Lead, lid)
        assert got.stage == 'Lost' and got.lost_reason.startswith(reason)


def test_the_page_fetches_the_file_and_names_people_only():
    c = _client()
    html = c.get('/pending-excel').get_data(as_text=True)
    assert "fetch(crmUrl('/pending-excel/download?owner='" in html
    assert 'id="pxDlMsg"' in html
    assert f'({OWNER})</option>' not in html


def test_the_panel_notes_tab_shows_saved_notes():
    with flask_app.app_context():
        from app import LeadNote
        from tests.test_lead_popup_v2 import _flag
        _flag('FEATURE_LEAD_POPUP_V2', True)
        lead = _lead(stage='New'); db.session.flush()
        db.session.add(LeadNote(lead_id=lead.id, note_text='Excel update: seen',
                                note_type='general', author=OWNER))
        db.session.commit(); lid = lead.id
    body = _client().get(f'/leads/{lid}/panel').get_data(as_text=True)
    assert 'Excel update: seen' in body


def test_a_save_mails_a_summary_of_what_changed(monkeypatch):
    from app.services import notify
    sent = []
    monkeypatch.setattr(notify, 'send', lambda who, **kw: sent.append((who, kw))
                        or {'emailed': True})
    with flask_app.app_context():
        lead = _lead(stage='New'); db.session.commit(); lid = lead.id
    c = _client()
    wb = _download(c); ws = wb['DATA']; r, col = _row_of(ws, lid)
    when = (date.today() + timedelta(days=2)).isoformat()
    ws.cell(row=r, column=col['New follow-up (YYYY-MM-DD)']).value = when
    d = _upload(c, wb)
    res = c.post('/pending-excel/apply', json={'token': d['token']}).get_json()
    assert res['ok'] and res['mailed'] is True, res
    assert len(sent) == 1                     # uploader is the owner: one mail
    who, kw = sent[0]
    assert kw['email'] and kw['in_app'] is False
    assert f'follow-up {when}' in kw['email_html'] and str(lid) in kw['email_html']
