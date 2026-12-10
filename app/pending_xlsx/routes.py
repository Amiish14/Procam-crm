"""CRM-EXCEL-ROUNDTRIP-01 routes: download, preview, apply."""
from __future__ import annotations

import os
from datetime import date

from flask import (Blueprint, current_app, jsonify, render_template, request,
                   send_file, session)

from app.pending_xlsx import service as px

bp = Blueprint('pending_xlsx', __name__)
MAX_BYTES = 8 * 1024 * 1024


def _signed_in(f):
    from functools import wraps

    @wraps(f)
    def wrap(*a, **kw):
        if 'emp_code' not in session:
            return jsonify(ok=False, error='Not signed in.'), 401
        return f(*a, **kw)
    return wrap


def _delegates():
    """{delegate_code: {owner codes}} from CRM_EXCEL_DELEGATES,
    written as DELEGATE:OWNER pairs separated by commas."""
    out = {}
    for pair in (os.environ.get('CRM_EXCEL_DELEGATES') or '').split(','):
        if ':' in pair:
            d, o = pair.split(':', 1)
            out.setdefault(d.strip().upper(), set()).add(o.strip().upper())
    return out


def _may_act_for(owner):
    me = (session.get('emp_code') or '').upper()
    if not me:
        return False
    if owner == me or session.get('role') == 'admin':
        return True
    return owner in _delegates().get(me, set())


def _owners_offered():
    from app import Employee
    me = (session.get('emp_code') or '').upper()
    codes = {me} | _delegates().get(me, set())
    q = Employee.query.filter_by(is_active=True)
    if session.get('role') != 'admin':
        q = q.filter(Employee.emp_code.in_(list(codes)))
    return [(e.emp_code, e.name) for e in q.order_by(Employee.name).all()]


def _lists():
    from app import STAGES_ALL, lost_reasons
    return list(STAGES_ALL), list(lost_reasons())


@bp.route('/pending-excel')
@_signed_in
def page():
    return render_template('pending_xlsx/index.html',
                           owners=_owners_offered(),
                           me=(session.get('emp_code') or '').upper())


@bp.route('/pending-excel/download')
@_signed_in
def download():
    from app import Employee
    owner = (request.args.get('owner') or session.get('emp_code') or '').upper()
    if not _may_act_for(owner):
        return jsonify(ok=False, error='You may not download for that person.'), 403
    emp = Employee.query.filter_by(emp_code=owner).first()
    stages, reasons = _lists()
    buf, n = px.build(owner, emp.name if emp else owner, stages, reasons)
    return send_file(buf, as_attachment=True,
                     download_name=f'pending_leads_{owner}_{date.today():%Y%m%d}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.'
                              'spreadsheetml.sheet')


def _lead_lookup():
    from app import Lead, leads_for_user
    scope = leads_for_user()

    def find(lid):
        return scope.filter(Lead.id == lid).first()
    return find


@bp.route('/pending-excel/preview', methods=['POST'])
@_signed_in
def preview():
    from app import Employee
    owner = (request.form.get('owner') or session.get('emp_code') or '').upper()
    if not _may_act_for(owner):
        return jsonify(ok=False, error='You may not update for that person.'), 403
    upload = request.files.get('file')
    if upload is None or not upload.filename:
        return jsonify(ok=False, error='Choose the Excel file first.'), 400
    upload.stream.seek(0, os.SEEK_END)
    if upload.stream.tell() > MAX_BYTES:
        return jsonify(ok=False, error='File larger than 8 MB.'), 400
    upload.stream.seek(0)
    try:
        rows = px.read(upload.stream)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    stages, reasons = _lists()
    active = {e.emp_code.upper() for e in
              Employee.query.filter_by(is_active=True).all() if e.emp_code}
    checked = px.check(rows, stages=stages, reasons=reasons,
                       active_codes=active, lead_lookup=_lead_lookup())
    token = px.stage_preview(owner, checked, session.get('emp_code'))
    good = [r for r in checked if not r[2] and r[1]]
    return jsonify(ok=True, token=token, rows=[
        {'lead_id': lid, 'company': co, 'changes': ch, 'errors': er}
        for lid, ch, er, co in checked],
        will_apply=len(good), refused=len([r for r in checked if r[2]]))


def _call(endpoint, path, method, payload, **kwargs):
    """Run one of the lead screen's own doors with this person's session,
    so every rule and audit row is the screen's."""
    saved = dict(session)
    with current_app.test_request_context(path, method=method, json=payload):
        session.update(saved)
        try:
            rv = current_app.view_functions[endpoint](**kwargs)
            resp = current_app.make_response(rv)
        except Exception as exc:                          # noqa: BLE001
            code = getattr(exc, 'code', 500)
            return False, f'{code}: {getattr(exc, "description", exc)}'
    body = resp.get_json(silent=True) or {}
    if resp.status_code >= 400 or body.get('ok') is False or body.get('error'):
        return False, str(body.get('error') or f'HTTP {resp.status_code}')
    return True, ''


@bp.route('/pending-excel/apply', methods=['POST'])
@_signed_in
def apply():
    d = request.get_json(silent=True) or {}
    found = px.load_preview((d.get('token') or '').strip())
    if not found:
        return jsonify(ok=False, error='Preview expired: upload the file again.'), 400
    data, path = found
    if data.get('actor') != session.get('emp_code'):
        return jsonify(ok=False, error='This preview belongs to someone else.'), 403
    done, failed = [], []
    for lid, ch, er, co in data['rows']:
        if er or not ch:
            continue
        remark = ch.get('remark', '')
        steps = []
        if ch.get('stage') == 'Lost':
            reason = ch['lost_reason'] + (f': {remark}' if remark else '')
            steps.append(('api_close_lost', f'/api/leads/{lid}/close-lost',
                          'POST', {'reason': reason}))
        else:
            put = {k: ch[k] for k in ('stage', 'followup', 'next_action')
                   if k in ch}
            if 'assigned_to' in ch:
                put['assigned_to'] = ch['assigned_to']
                put['reassignment_reason'] = remark or 'Excel update'
            if put:
                steps.append(('api_update_lead', f'/api/leads/{lid}',
                              'PUT', put))
        if remark:
            steps.append(('api_lead_note_add', f'/api/leads/{lid}/notes',
                          'POST', {'note_text': f'Excel update: {remark}',
                                   'note_type': 'general'}))
        ok_all, why = True, ''
        for endpoint, path_, method, payload in steps:
            ok, why = _call(endpoint, path_, method, payload, lid=lid)
            if not ok:
                ok_all = False
                break
        (done if ok_all else failed).append(
            {'lead_id': lid, 'company': co, 'error': why,
             'what': _what_changed(ch)})
    try:
        current_app.logger.info(
            'AUDIT pending_excel.apply by=%s owner=%s applied=%d failed=%d',
            session.get('emp_code'), data.get('owner'), len(done), len(failed))
        os.remove(path)
    except Exception:                                 # noqa: BLE001
        pass
    mailed = _mail_summary(data.get('owner'), done, failed)
    return jsonify(ok=True, applied=done, failed=failed, mailed=mailed)


def _what_changed(ch):
    bits = []
    if ch.get('stage'):
        bits.append(f"stage {ch['stage']}"
                    + (f" ({ch['lost_reason']})" if ch.get('lost_reason') else ''))
    if ch.get('followup'):
        bits.append(f"follow-up {ch['followup']}")
    if ch.get('next_action'):
        bits.append(f"next action: {ch['next_action']}")
    if ch.get('assigned_to'):
        bits.append('owner changed')
    if ch.get('remark'):
        bits.append(f"note: {ch['remark']}")
    return '; '.join(bits)


def _mail_summary(owner, done, failed):
    """CRM-EXCEL-ROUNDTRIP-01 part 2: after a save, one mail to the
    person who uploaded and (when different) the lead owner, listing
    what changed and what did not. Never fails the save."""
    from html import escape
    from app.services import notify

    if not done and not failed:
        return False
    def table(rows, last):
        body = ''.join(
            f'<tr><td>{r["lead_id"]}</td><td>{escape(str(r["company"] or ""))}</td>'
            f'<td>{escape(str(r.get(last) or ""))}</td></tr>' for r in rows)
        return ('<table border="1" cellpadding="4" cellspacing="0" '
                'style="border-collapse:collapse;font-family:Arial;font-size:13px">'
                f'<tr><th>Lead</th><th>Company</th><th>{"Updated" if last == "what" else "Not saved, why"}</th></tr>'
                f'{body}</table>')
    html = (f'<p>Your pending-leads Excel was saved in the CRM: '
            f'{len(done)} lead(s) updated'
            + (f', {len(failed)} not saved' if failed else '') + '.</p>')
    if done:
        html += table(done, 'what')
    if failed:
        html += '<p><b>Not saved — please correct these in the CRM:</b></p>' \
            + table(failed, 'error')
    title = (f'Pending leads Excel saved: {len(done)} updated'
             + (f', {len(failed)} not saved' if failed else ''))
    me = (session.get('emp_code') or '').upper()
    sent = False
    for who in dict.fromkeys([me, (owner or '').upper()]):
        if not who:
            continue
        try:
            res = notify.send(who, kind='pending_excel.summary', title=title,
                              body=title, url='/pending-excel', email=True,
                              email_html=html, in_app=False, dedupe=False)
            sent = sent or bool(res.get('emailed') or res.get('queued'))
        except Exception:                             # noqa: BLE001
            current_app.logger.exception('pending_excel summary mail')
    return sent
