"""The rate-sourcing vendor master — CRM-RSA-01 foundation.

/vendors was a 404; this is the register the Rate Sourcing Agent reads to
suggest whom to ask and to send one mail per vendor. Email first: it is what
an RFQ goes to, so it is searched and shown; phone is secondary.

Pages (standalone, like the rest of the CRM): a searchable list, an add/edit
form, and archive/restore. A vendor is never hard-deleted — an RFQ that named
it must still resolve — it is archived with a reason and can be restored.
"""
import os
from datetime import datetime
from functools import wraps

from flask import (Blueprint, abort, flash, redirect, render_template,
                   request, session, url_for)

bp = Blueprint('vendors', __name__)


def _me():
    return session.get('emp_code')


def _hand_landed_to_line(line, p):
    """Copy the awarded vendor's TRUE line buy cost onto the sourcing line —
    per-unit rate × units + surcharges, converted to INR — plus the per-unit
    rate, currency, validity and the surcharge build-up, so the quote costs
    from the real landed total. Used by award and whenever an awarded pick's
    numbers change, so the line never drifts from the pick."""
    from app.services import rate_costing
    line.rate_amount = p.rate_amount
    line.rate_currency = p.rate_currency or line.rate_currency or 'INR'
    if p.rate_validity_until:
        line.rate_validity_until = p.rate_validity_until
    line.rate_received_at = datetime.utcnow()
    if p.vendor is not None:
        line.vendor_source = (p.vendor.name or '')[:240]
    ld = rate_costing.landed_inr(p, line.units or 1)
    line.buy_all_in_inr = ld.get('all_in_inr')
    line.buy_surcharges_json = p.surcharges_json


@bp.app_template_filter('ist')
def _ist(dt):
    """Show a stored UTC time in IST on screen (the mailbox and DB keep UTC).
    Returns '' for anything that is not a datetime, so a caller can fall back."""
    from datetime import datetime as _dt, timedelta
    if not isinstance(dt, _dt):
        return ''
    return (dt + timedelta(hours=5, minutes=30)).strftime('%d-%m %H:%M') + ' IST'


def _rate_reply_to():
    """Vendor rate mail sends from the CRM mailbox but points replies at
    the leads mailbox, so a vendor's quoted rate lands in the ingest
    pipeline and onto the RFQ line, not back in the sending mailbox."""
    return (os.environ.get('CRM_RATE_REPLY_TO') or '').strip() \
        or 'leads@procamgroup.in'


def _signed_in(f):
    @wraps(f)
    def wrap(*a, **kw):
        if not _me():
            return redirect(url_for('login', next=request.path))
        return f(*a, **kw)
    return wrap


def _categories():
    """Active `vendor_category` master items, the desk's own list."""
    from app.models.master_data import MasterItem
    return (MasterItem.query
            .filter_by(list_key='vendor_category', is_active=True)
            .order_by(MasterItem.sort_order, MasterItem.label)
            .all())


def _category_labels():
    return {c.code: c.label for c in _categories()}


@bp.route('/vendors')
@_signed_in
def vendor_list():
    from app.models.rate_vendor import RateVendor
    q = (request.args.get('q') or '').strip()
    cat = (request.args.get('category') or '').strip()
    show_archived = (request.args.get('archived') or '') in ('1', 'true', 'yes')

    query = RateVendor.query
    if not show_archived:
        query = query.filter(RateVendor.is_active.is_(True))
    if cat:
        query = query.filter(RateVendor.category_code == cat)
    if q:
        like = f'%{q}%'
        query = query.filter(db_or(RateVendor.name.ilike(like),
                                   RateVendor.email.ilike(like)))
    vendors = query.order_by(RateVendor.name).limit(500).all()

    return render_template('vendors_list.html',
                           vendors=vendors, q=q, cat=cat,
                           show_archived=show_archived,
                           categories=_categories(),
                           category_labels=_category_labels())


def db_or(*clauses):
    from app import db
    return db.or_(*clauses)


_VFIELDS = ('name', 'email', 'phone', 'category_code', 'services',
            'lanes', 'country', 'website', 'relationship_notes')


def _form_from_vendor(v):
    if v is None:
        return {}
    return {k: (getattr(v, k) or '') for k in _VFIELDS}


@bp.route('/vendors/new')
@_signed_in
def vendor_new():
    return render_template('vendor_form.html', vendor=None, form={},
                           error=None, categories=_categories())


@bp.route('/vendors', methods=['POST'])
@_signed_in
def vendor_create():
    from app import db
    from app.models.rate_vendor import RateVendor
    name = (request.form.get('name') or '').strip()
    if not name:
        return render_template('vendor_form.html', vendor=None,
                               form=request.form,
                               error='A vendor needs a name.',
                               categories=_categories()), 400
    v = RateVendor(
        name=name,
        email=(request.form.get('email') or '').strip() or None,
        phone=(request.form.get('phone') or '').strip() or None,
        category_code=(request.form.get('category_code') or '').strip() or None,
        services=(request.form.get('services') or '').strip() or None,
        lanes=(request.form.get('lanes') or '').strip() or None,
        country=(request.form.get('country') or '').strip() or None,
        website=(request.form.get('website') or '').strip() or None,
        relationship_notes=(request.form.get('relationship_notes') or '').strip() or None,
        source='manual', is_active=True, created_by=_me())
    db.session.add(v)
    db.session.commit()
    flash(f'Vendor “{v.name}” added.', 'success')
    return redirect(url_for('vendors.vendor_list'))


@bp.route('/vendors/<int:vid>/edit')
@_signed_in
def vendor_edit(vid):
    from app.models.rate_vendor import RateVendor
    v = RateVendor.query.get(vid)
    if v is None:
        abort(404)
    return render_template('vendor_form.html', vendor=v,
                           form=_form_from_vendor(v), error=None,
                           categories=_categories())


@bp.route('/vendors/<int:vid>', methods=['POST'])
@_signed_in
def vendor_update(vid):
    from app import db
    from app.models.rate_vendor import RateVendor
    v = RateVendor.query.get(vid)
    if v is None:
        abort(404)
    name = (request.form.get('name') or '').strip()
    if not name:
        return render_template('vendor_form.html', vendor=v,
                               form=request.form,
                               error='A vendor needs a name.',
                               categories=_categories()), 400
    v.name = name
    v.email = (request.form.get('email') or '').strip() or None
    v.phone = (request.form.get('phone') or '').strip() or None
    v.category_code = (request.form.get('category_code') or '').strip() or None
    v.services = (request.form.get('services') or '').strip() or None
    v.lanes = (request.form.get('lanes') or '').strip() or None
    v.country = (request.form.get('country') or '').strip() or None
    v.website = (request.form.get('website') or '').strip() or None
    v.relationship_notes = (request.form.get('relationship_notes') or '').strip() or None
    v.updated_by = _me()
    db.session.commit()
    flash(f'Vendor “{v.name}” updated.', 'success')
    return redirect(url_for('vendors.vendor_list'))


@bp.route('/vendors/<int:vid>/archive', methods=['POST'])
@_signed_in
def vendor_archive(vid):
    from app import db
    from app.models.rate_vendor import RateVendor
    v = RateVendor.query.get(vid)
    if v is None:
        abort(404)
    v.is_active = False
    v.archived_at = datetime.utcnow()
    v.archived_by = _me()
    v.archive_reason = (request.form.get('reason') or '').strip() or None
    db.session.commit()
    flash(f'Vendor “{v.name}” archived.', 'success')
    return redirect(url_for('vendors.vendor_list'))


def _suggested_vendors(service, q=''):
    """Active master vendors to suggest for a sourcing line's service.

    The service maps to a set of categories; an unmapped service suggests
    every active vendor. `q` narrows by name or email.
    """
    from app.models.rate_vendor import RateVendor, categories_for_service
    cats = categories_for_service(service)
    query = RateVendor.query.filter(RateVendor.is_active.is_(True))
    if cats:
        query = query.filter(RateVendor.category_code.in_(cats))
    if q:
        like = f'%{q.strip()}%'
        query = query.filter(db_or(RateVendor.name.ilike(like),
                                   RateVendor.email.ilike(like)))
    return query.order_by(RateVendor.name).limit(200).all()


@bp.route('/api/vendors/suggest')
@_signed_in
def api_vendor_suggest():
    from flask import jsonify
    service = request.args.get('service') or ''
    q = request.args.get('q') or ''
    rows = _suggested_vendors(service, q)
    return jsonify(ok=True, service=service,
                   vendors=[v.to_dict() for v in rows])


@bp.route('/rfq-line/<int:line_id>/vendors')
@_signed_in
def line_vendor_picker(line_id):
    """Pick which master vendors to ask for a rate on one sourcing line."""
    from app.models.rfq import RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    line = RateSourcingLine.query.get(line_id)
    if line is None:
        abort(404)
    from app.models.rate_vendor import RateVendor
    chosen = {r.vendor_id for r in RateSourcingLineVendor.query
              .filter(RateSourcingLineVendor.rate_sourcing_line_id == line_id,
                      RateSourcingLineVendor.status != 'removed').all()}
    q = (request.args.get('q') or '').strip()
    suggestions = _suggested_vendors(line.service, q)
    # Always show the already-chosen vendors too, even if they fall outside
    # the suggestion filter — or a save on a filtered view would drop them.
    seen = {v.id for v in suggestions}
    extra = (RateVendor.query
             .filter(RateVendor.id.in_(chosen - seen)).all()
             if (chosen - seen) else [])
    display = list(extra) + list(suggestions)
    return render_template('rfq_line_vendors.html',
                           line=line, vendors=display,
                           chosen=chosen, q=q,
                           category_labels=_category_labels())


@bp.route('/rfq-line/<int:line_id>/vendors', methods=['POST'])
@_signed_in
def line_vendor_save(line_id):
    """Replace the set of vendors chosen for this line with the ticked ones."""
    from app import db
    from app.models.rfq import RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    line = RateSourcingLine.query.get(line_id)
    if line is None:
        abort(404)
    picked = {int(v) for v in request.form.getlist('vendor_ids')
              if str(v).isdigit()}
    existing = {r.vendor_id: r for r in RateSourcingLineVendor.query
                .filter_by(rate_sourcing_line_id=line_id).all()}
    from app.models.rfq import RateSourcingLine as _RSL
    line_obj = line
    # add newly ticked
    for vid in picked - set(existing):
        db.session.add(RateSourcingLineVendor(
            rate_sourcing_line_id=line_id, vendor_id=vid,
            status='selected', created_by=_me()))
    for vid, row in existing.items():
        if vid in picked:
            # a re-ticked, previously-removed vendor comes back
            if row.status == 'removed':
                row.status = ('responded' if row.rate_amount is not None
                              else 'selected')
        else:
            # unticked: a never-sent pick is deleted outright; one with
            # any history (sent/quoted/awarded) is soft-removed so its
            # record survives but it leaves the line and is never mailed.
            if row.status == 'selected':
                db.session.delete(row)
            elif row.status != 'removed':
                if row.status == 'awarded':
                    # withdraw the award and clear the line's cost basis
                    row.award_reason = None
                    row.awarded_at = None
                    if line_obj is not None:
                        line_obj.rate_amount = None
                        line_obj.vendor_source = None
                        line_obj.status = 'Sourcing'
                row.status = 'removed'
    db.session.commit()
    active = (RateSourcingLineVendor.query
              .filter(RateSourcingLineVendor.rate_sourcing_line_id == line_id,
                      RateSourcingLineVendor.status != 'removed').count())
    flash(f'{active} vendor(s) selected for this line.', 'success')
    return redirect(url_for('vendors.line_vendor_picker', line_id=line_id))


def _rfq_vendor_mail(line, vendor):
    """The RFQ mail for one vendor, with the client removed — a rate request
    reveals the lane and cargo, never who the cargo is for. Returns
    (subject, html). The RFQ's own T-series reference (vendor_crn) identifies
    the enquiry without naming the customer."""
    from flask import current_app
    rfq = line.rfq if hasattr(line, 'rfq') else None
    try:
        from app.models.rfq import RFQ
        rfq = RFQ.query.get(line.rfq_id)
    except Exception:                                      # noqa: BLE001
        rfq = None
    from markupsafe import escape as _e
    # Vendor-facing reference. The T-series vendor_crn is purpose-made for
    # this when set; otherwise the full RFQ number (which names no client),
    # plus the line, so a reply is easy to match — not the bare row id.
    base_ref = None
    if rfq is not None:
        base_ref = getattr(rfq, 'vendor_crn', None) or getattr(rfq, 'rfq_number', None)
    base_ref = base_ref or f'RFQ-{line.rfq_id}'
    ref = f'{base_ref}/L{line.line_no}' if line.line_no else base_ref
    lane = f"{line.origin or '?'} → {line.destination or '?'}"
    # Subject is plain text (not HTML); the HTML body escapes every value.
    subject = f'Rate request — {line.service}: {lane} (Ref {ref})'
    rows = []
    rows.append(('Service', line.service or '—'))
    rows.append(('Origin', line.origin or '—'))
    rows.append(('Destination', line.destination or '—'))
    rows.append(('Cargo', line.cargo or '—'))
    if line.required_by:
        rows.append(('Required by', str(line.required_by)))
    if line.scope:
        rows.append(('Scope', line.scope))
    body_rows = ''.join(
        f'<tr><td style="padding:4px 10px;color:#555;">{_e(k)}</td>'
        f'<td style="padding:4px 10px;"><b>{_e(v)}</b></td></tr>' for k, v in rows)
    html = (
        f'<p>Dear {_e(vendor.name)},</p>'
        f'<p>We have an enquiry on the lane below and would like your best '
        f'rate. Kindly quote with validity and any inclusions/exclusions.</p>'
        f'<table style="border-collapse:collapse;font-family:Arial,sans-serif;">'
        f'{body_rows}</table>'
        f'<p>Please quote against reference <b>{_e(ref)}</b>.</p>'
        f'<p>Thank you.</p>'
        f'<p>Pricing Desk<br>Procam Logistics</p>')
    return subject, html


@bp.route('/rfq-line/<int:line_id>/mails')
@_signed_in
def line_mails_preview(line_id):
    """Preview the one-mail-per-vendor rate requests for a line's selected
    vendors, client removed, before anything is sent."""
    from app.models.rfq import RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    from app.services import mail_policy
    line = RateSourcingLine.query.get(line_id)
    if line is None:
        abort(404)
    picks = (RateSourcingLineVendor.query
             .filter(RateSourcingLineVendor.rate_sourcing_line_id == line_id,
                     RateSourcingLineVendor.status != 'removed')
             .order_by(RateSourcingLineVendor.id).all())
    ext_open = mail_policy.external_allowed() or mail_policy.vendor_external_allowed()
    mails = []
    for p in picks:
        if p.vendor is None:
            continue
        subject, html = _rfq_vendor_mail(line, p.vendor)
        email = (p.vendor.email or '').strip()
        on_own = bool(email) and mail_policy.is_internal(email)
        # What pressing Send would do, decided now so no one has to guess:
        #   none   — no address on file
        #   own    — a Procam address; policy WOULD send it (unusual for a
        #            vendor — flag it so an internal address isn't mailed by mistake)
        #   send   — external and the external switch is on; would send
        #   blocked— external and the switch is off; policy refuses it
        if not email:
            send_status = 'none'
        elif on_own:
            send_status = 'own'
        elif ext_open:
            send_status = 'send'
        else:
            send_status = 'blocked'
        mails.append({'pick': p, 'vendor': p.vendor,
                      'subject': subject, 'html': html,
                      'has_email': bool(email), 'send_status': send_status})
    return render_template('rfq_line_mails.html', line=line, mails=mails,
                           external_open=ext_open)


def _rfq_followup_mail(line, vendor, n):
    """A short reminder for a vendor who hasn't replied. Client-free, same
    reference as the original, worded by how many reminders have gone."""
    from markupsafe import escape as _e
    subject0, _ = _rfq_vendor_mail(line, vendor)
    subject = f'Reminder {n}: {subject0}' if n > 1 else f'Reminder: {subject0}'
    lane = f"{line.origin or '?'} → {line.destination or '?'}"
    nth = {1: 'a gentle reminder', 2: 'a second reminder'}.get(
        n, f'reminder {n}')
    html = (
        f'<p>Dear {_e(vendor.name)},</p>'
        f'<p>This is {nth} on our rate request for '
        f'<b>{_e(line.service)}</b> on <b>{_e(lane)}</b>. We would be '
        f'grateful for your best rate at your earliest, with validity.</p>'
        f'<p>Thank you.</p>'
        f'<p>Pricing Desk<br>Procam Logistics</p>')
    return subject, html


@bp.route('/rfq-line/<int:line_id>/mails/followup', methods=['POST'])
@_signed_in
def line_mails_followup(line_id):
    """Send a reminder to every selected vendor that was asked but has not
    replied and has not quoted a rate. Same mail-policy gate as the first
    send."""
    from app import db
    from app.models.rfq import RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    from app.services import outbox
    line = RateSourcingLine.query.get(line_id)
    if line is None:
        abort(404)
    picks = (RateSourcingLineVendor.query
             .filter(RateSourcingLineVendor.rate_sourcing_line_id == line_id,
                     RateSourcingLineVendor.status != 'removed').all())
    sent, blocked, skipped = 0, 0, 0
    for p in picks:
        # a non-responder: no reply recorded and no rate keyed yet
        if p.reply_received_at is not None or p.rate_amount is not None:
            skipped += 1
            continue
        if p.vendor is None or not (p.vendor.email or '').strip():
            skipped += 1
            continue
        n = (p.follow_up_count or 0) + 1
        subject, html = _rfq_followup_mail(line, p.vendor, n)
        row = outbox.enqueue(
            to=p.vendor.email.strip(), subject=subject, html=html,
            dedupe_key=f'rfq-rate-followup:{line_id}:{p.vendor_id}:{n}',
            event_key='rfq.rate_followup',
            entity_type='RateSourcingLine', entity_id=line_id,
            purpose='vendor_rfq', reply_to=_rate_reply_to())
        if row is None:
            blocked += 1
        else:
            p.follow_up_count = n
            p.last_followup_at = datetime.utcnow()
            sent += 1
    db.session.commit()
    msg = f'{sent} reminder(s) queued.'
    if skipped:
        msg += f' {skipped} skipped (already replied/quoted or no email).'
    if blocked:
        msg += (f' {blocked} not sent — the CRM mail policy does not allow '
                f'those external recipients yet.')
    # Red only when something was actually blocked and nothing went; an
    # all-skipped run (nobody to remind) is a normal, successful outcome.
    flash(msg, 'error' if (blocked and not sent) else 'success')
    return redirect(url_for('vendors.line_mails_preview', line_id=line_id))


@bp.route('/rfq-line/<int:line_id>/mails/send', methods=['POST'])
@_signed_in
def line_mails_send(line_id):
    """Queue one rate-request mail per selected vendor. External-vendor
    sending depends on the CRM mail policy; recipients it does not allow are
    reported, not forced."""
    from app import db
    from app.models.rfq import RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    from app.services import outbox
    line = RateSourcingLine.query.get(line_id)
    if line is None:
        abort(404)
    picks = (RateSourcingLineVendor.query
             .filter(RateSourcingLineVendor.rate_sourcing_line_id == line_id,
                     RateSourcingLineVendor.status != 'removed').all())
    sent, blocked, no_email = 0, 0, 0
    for p in picks:
        if p.vendor is None:
            continue
        email = (p.vendor.email or '').strip()
        if not email:
            no_email += 1
            continue
        subject, html = _rfq_vendor_mail(line, p.vendor)
        row = outbox.enqueue(
            to=email, subject=subject, html=html,
            dedupe_key=f'rfq-rate-req:{line_id}:{p.vendor_id}',
            event_key='rfq.rate_request',
            entity_type='RateSourcingLine', entity_id=line_id,
            purpose='vendor_rfq', reply_to=_rate_reply_to())
        if row is None:
            blocked += 1   # mail policy did not allow this recipient
        else:
            p.status = 'sent'
            p.sent_at = datetime.utcnow()
            sent += 1
    db.session.commit()
    msg = f'{sent} rate request(s) queued.'
    if no_email:
        msg += f' {no_email} skipped (no email on the vendor).'
    if blocked:
        msg += (f' {blocked} not sent — the CRM mail policy does not allow '
                f'those external recipients yet (enable vendor domains in the '
                f'mail policy to send).')
    flash(msg, 'error' if (blocked and not sent) else 'success')
    return redirect(url_for('vendors.line_mails_preview', line_id=line_id))


@bp.route('/rfq-line/<int:line_id>/vendor/<int:pick_id>/rate', methods=['POST'])
@_signed_in
def line_vendor_rate(line_id, pick_id):
    """Record the buy rate a vendor quoted on this line."""
    from datetime import datetime as _dt
    from decimal import Decimal, InvalidOperation
    from app import db
    from app.models.rate_vendor import RateSourcingLineVendor
    p = RateSourcingLineVendor.query.filter_by(
        id=pick_id, rate_sourcing_line_id=line_id).first()
    if p is None:
        abort(404)
    raw = (request.form.get('rate_amount') or '').strip().replace(',', '')
    if raw:
        try:
            p.rate_amount = Decimal(raw)
        except (InvalidOperation, ValueError):
            flash('Enter the rate as a number.', 'error')
            return redirect(url_for('vendors.line_compare', line_id=line_id))
    else:
        p.rate_amount = None
    # A rate with no currency can't be compared; default to USD (ocean/air
    # norm) when an amount is given but the box was left blank.
    cur = (request.form.get('rate_currency') or '').strip().upper()
    if not cur and p.rate_amount is not None:
        cur = 'USD'
    p.rate_currency = cur or None
    val = (request.form.get('rate_validity_until') or '').strip()
    if val:
        try:
            p.rate_validity_until = _dt.strptime(val, '%Y-%m-%d').date()
        except ValueError:
            p.rate_validity_until = None
    else:
        p.rate_validity_until = None
    p.rate_remarks = (request.form.get('rate_remarks') or '').strip() or None
    was_awarded = (p.status == 'awarded')
    note = None
    if was_awarded:
        # Editing the rate of the awarded vendor must not silently drop the
        # award and leave the line pointing at a stale rate.
        from app.models.rfq import RateSourcingLine
        line = RateSourcingLine.query.get(line_id)
        if p.rate_amount is not None:
            # keep the award, re-sync the line's cost basis to the new rate
            if line is not None:
                line.rate_amount = p.rate_amount
                line.rate_currency = p.rate_currency or line.rate_currency
                line.rate_validity_until = (p.rate_validity_until
                                            or line.rate_validity_until)
                line.rate_received_at = _dt.utcnow()
            p.responded_at = p.responded_at or _dt.utcnow()
            note = ('Rate updated — this vendor is still awarded and the '
                    'line now carries the new rate.')
        else:
            # rate cleared: withdraw the award and clear the line's basis
            p.status = 'selected'
            p.award_reason = None
            p.awarded_at = None
            if line is not None:
                line.rate_amount = None
                line.vendor_source = None
                line.status = 'Sourcing'
            note = ('Rate cleared — the award on this vendor was withdrawn '
                    'and the line no longer carries a rate.')
    elif p.rate_amount is not None:
        p.status = 'responded'
        p.responded_at = p.responded_at or _dt.utcnow()
    db.session.commit()
    flash(note or f'Rate saved for {p.vendor.name if p.vendor else "vendor"}.',
          'success')
    return redirect(url_for('vendors.line_compare', line_id=line_id))


@bp.route('/rfq-line/<int:line_id>/vendor/<int:pick_id>/award', methods=['POST'])
@_signed_in
def line_vendor_award(line_id, pick_id):
    """Award a vendor: copy its buy rate onto the sourcing line (which the
    quote reads as the cost basis) and mark the line Completed. This is the
    buy-rate -> quote handoff."""
    from app import db
    from app.models.rfq import RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    line = RateSourcingLine.query.get(line_id)
    if line is None:
        abort(404)
    p = RateSourcingLineVendor.query.filter_by(
        id=pick_id, rate_sourcing_line_id=line_id).first()
    if p is None:
        abort(404)
    if p.rate_amount is None:
        flash('Enter this vendor\u2019s rate before awarding it.', 'error')
        return redirect(url_for('vendors.line_compare', line_id=line_id))
    _hand_landed_to_line(line, p)
    if p.rate_remarks:
        line.remarks = p.rate_remarks
    # A reason when the award is not the lowest quoted rate — an audit trail
    # for why the cheapest was passed over.
    reason = (request.form.get('award_reason') or '').strip()
    if reason:
        stamp = f'Awarded over lowest: {reason}'
        line.remarks = (f'{line.remarks}\n{stamp}' if line.remarks else stamp)
    line.status = 'Completed'
    # this pick is the award; any previously-awarded one drops back.
    for q in RateSourcingLineVendor.query.filter_by(
            rate_sourcing_line_id=line_id).all():
        if q.id == pick_id:
            q.status = 'awarded'
            q.award_reason = reason or None
            q.awarded_at = datetime.utcnow()
        elif q.status == 'awarded':
            q.status = 'responded' if q.rate_amount is not None else 'selected'
            q.award_reason = None
            q.awarded_at = None
    db.session.commit()
    flash(f'Awarded {p.vendor.name if p.vendor else "vendor"} — buy rate '
          f'handed to the quote.', 'success')
    return redirect(url_for('vendors.line_compare', line_id=line_id))


@bp.route('/rfq-line/<int:line_id>/replies/scan', methods=['POST'])
@_signed_in
def line_replies_scan(line_id):
    """Match recent inbound mail to this line's vendors and flag replies."""
    from app.services import rate_reply
    # Go to the leads@ mailbox directly (recovers replies the webhook skipped
    # or never delivered), then also check the stored inbound as a fallback.
    fetched, note = rate_reply.fetch_from_mailbox(line_id)
    n = fetched + rate_reply.scan_line(line_id)
    if n:
        flash(f'{n} new vendor repl{"y" if n == 1 else "ies"} matched — '
              f'read each and key the rate.', 'success')
    else:
        d = rate_reply.diagnose(line_id)
        newest = (d['newest_at'].strftime('%d-%m %H:%M')
                  if d['newest_at'] else 'none')
        flash(
            'No new vendor replies matched. Scanned {total} inbound mail(s) '
            '(newest {newest}); {fv} from this line\u2019s vendor(s), {wr} '
            'quoting ref {ref}. If there are 0 from your vendor but mails are '
            'being scanned, the reply has not reached the ingested mailbox yet '
            '(or came from a different address); if the total is 0 or the '
            'newest is old, the inbound mailbox pull is not bringing mail in.'
            '{note}'
            .format(total=d['recent_total'], newest=newest,
                    fv=d['from_vendor'], wr=d['with_ref'],
                    ref=d['ref'] or '—',
                    note=(' Mailbox fetch: ' + note) if note else
                         ' Mailbox fetch ran but found no matching reply.'),
            'error')
    return redirect(url_for('vendors.line_compare', line_id=line_id))


@bp.route('/rfq-line/<int:line_id>/vendor/<int:pick_id>/suggest-rate',
          methods=['POST'])
@_signed_in
def line_vendor_suggest_rate(line_id, pick_id):
    """Read this vendor's matched reply into a suggested rate. A suggestion
    the desk confirms on the compare screen — never applied on its own."""
    import json as _json
    from datetime import datetime as _dt
    from app import db
    from app.models.rate_vendor import RateSourcingLineVendor
    from app.models.mailops import LeadRawEmail
    from app.services import rate_extract
    p = RateSourcingLineVendor.query.filter_by(
        id=pick_id, rate_sourcing_line_id=line_id).first()
    if p is None:
        abort(404)
    if not rate_extract.is_enabled():
        flash('The rate reader is not switched on. Key the rate from the '
              'reply by hand.', 'error')
        return redirect(url_for('vendors.line_compare', line_id=line_id))
    if not (p.reply_body or p.reply_raw_id):
        flash('No reply on file for this vendor yet — scan for replies first.',
              'error')
        return redirect(url_for('vendors.line_compare', line_id=line_id))
    # Prefer the body captured at ingest; fall back to the stored raw email.
    body = p.reply_body or ''
    if not body and p.reply_raw_id:
        raw = db.session.get(LeadRawEmail, p.reply_raw_id)
        body = rate_extract.body_text(raw) if raw is not None else ''
    result = rate_extract.extract(body)
    # A None result (failure/truncation) or a 0%-confidence read is not
    # trustworthy — don't offer a partial suggestion with a working button.
    if not result or not result.get('confidence'):
        flash('Could not read the reply reliably this time — please key the '
              'rate by hand, or try "Re-read the reply" again.', 'error')
        return redirect(url_for('vendors.line_compare', line_id=line_id))
    p.suggested_json = _json.dumps(result)
    p.suggested_at = _dt.utcnow()
    db.session.commit()
    flash('Read the reply — check the suggested rate and confirm it.',
          'success')
    return redirect(url_for('vendors.line_compare', line_id=line_id))


@bp.route('/rfq-line/<int:line_id>/vendor/<int:pick_id>/apply-suggestion',
          methods=['POST'])
@_signed_in
def line_vendor_apply_suggestion(line_id, pick_id):
    """Apply the AI-read suggestion to the pick — base rate, currency and the
    structured surcharges — so the landed-cost all-in can be computed. A
    confirm step, not an auto-apply: the desk clicked it, and still reviews
    and awards."""
    import json as _json
    from datetime import datetime as _dt
    from app import db
    from app.models.rate_vendor import RateSourcingLineVendor
    p = RateSourcingLineVendor.query.filter_by(
        id=pick_id, rate_sourcing_line_id=line_id).first()
    if p is None:
        abort(404)
    if not p.suggested_json:
        flash('No suggestion to apply — read the reply first.', 'error')
        return redirect(url_for('vendors.line_compare', line_id=line_id))
    try:
        sg = _json.loads(p.suggested_json)
    except Exception:
        sg = {}
    if sg.get('base_rate') is not None:
        p.rate_amount = sg['base_rate']
        p.rate_currency = (sg.get('currency') or p.rate_currency or 'USD')
    p.surcharges_json = _json.dumps([
        {'name': (s.get('name') or '')[:40], 'amount': s.get('amount'),
         'currency': (s.get('currency') or '').upper()[:8] or None,
         'basis': ('per_shipment' if (s.get('basis') == 'per_shipment')
                   else 'per_unit')}
        for s in (sg.get('surcharges') or []) if s.get('amount') is not None])
    # A concrete expiry date goes to the Valid-till field so filters and
    # expiry checks can use it; vague validity ("15 days") stays in remarks.
    vu = sg.get('valid_until')
    if vu:
        try:
            p.rate_validity_until = _dt.strptime(vu, '%Y-%m-%d').date()
        except (TypeError, ValueError):
            pass
    rem = []
    if sg.get('validity'):
        rem.append('valid ' + sg['validity'])
    if sg.get('transit_time'):
        rem.append('transit ' + sg['transit_time'])
    if sg.get('remarks'):
        rem.append(sg['remarks'])
    if rem:
        p.rate_remarks = ' | '.join(rem)[:240]
    if p.status in ('selected', 'sent'):
        p.status = 'responded'
    p.responded_at = p.responded_at or _dt.utcnow()
    # If this vendor is already the award, keep the line in step with the
    # numbers just applied, so the quote never reads a stale landed cost.
    extra = ''
    if p.status == 'awarded':
        from app.models.rfq import RateSourcingLine
        line = RateSourcingLine.query.get(line_id)
        if line is not None:
            _hand_landed_to_line(line, p)
            extra = ' The awarded line was refreshed with the new figures.'
    db.session.commit()
    flash('Applied the suggested rate and surcharges — review the all-in and '
          'award when ready.' + extra, 'success')
    return redirect(url_for('vendors.line_compare', line_id=line_id))


@bp.route('/rfq-line/<int:line_id>/vendor/<int:pick_id>/surcharge-basis',
          methods=['POST'])
@_signed_in
def line_vendor_surcharge_basis(line_id, pick_id):
    """Flip one surcharge between per-container and per-BL (per_unit vs
    per_shipment). The reader guesses the basis; this lets the desk correct
    it — e.g. a seal or BL fee the model marked per container. Recomputes the
    all-in and keeps an awarded line in step."""
    import json as _json
    from app import db
    from app.models.rate_vendor import RateSourcingLineVendor
    p = RateSourcingLineVendor.query.filter_by(
        id=pick_id, rate_sourcing_line_id=line_id).first()
    if p is None:
        abort(404)
    try:
        idx = int(request.form.get('idx'))
    except (TypeError, ValueError):
        abort(400)
    try:
        surch = _json.loads(p.surcharges_json or '[]')
    except Exception:
        surch = []
    if 0 <= idx < len(surch):
        cur = (surch[idx].get('basis') or 'per_unit')
        surch[idx]['basis'] = ('per_shipment' if cur == 'per_unit'
                               else 'per_unit')
        p.surcharges_json = _json.dumps(surch)
        if p.status == 'awarded':
            from app.models.rfq import RateSourcingLine
            line = RateSourcingLine.query.get(line_id)
            if line is not None:
                _hand_landed_to_line(line, p)
        db.session.commit()
        flash('Surcharge basis updated — all-in recomputed.', 'success')
    return redirect(url_for('vendors.line_compare', line_id=line_id))


@bp.route('/rfq-line/<int:line_id>/units', methods=['POST'])
@_signed_in
def line_set_units(line_id):
    """How many units the quoted rate multiplies by for the line total."""
    from app import db
    from app.models.rfq import RateSourcingLine
    line = RateSourcingLine.query.get(line_id)
    if line is None:
        abort(404)
    try:
        u = int(request.form.get('units') or 1)
    except (TypeError, ValueError):
        u = 1
    line.units = max(1, u)
    db.session.commit()
    flash(f'Line units set to {line.units} — the line total is the per-unit '
          f'rate times {line.units}.', 'success')
    return redirect(url_for('vendors.line_compare', line_id=line_id))


@bp.route('/rfq-line/<int:line_id>/compare')
@_signed_in
def line_compare(line_id):
    """Compare the vendors' quoted rates on one line — the comparative
    statement the desk negotiates from. Cheapest quoted rate first; vendors
    with no rate yet shown after, so the gaps are visible."""
    from decimal import Decimal
    from app.models.rfq import RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    line = RateSourcingLine.query.get(line_id)
    if line is None:
        abort(404)
    picks = (RateSourcingLineVendor.query
             .filter(RateSourcingLineVendor.rate_sourcing_line_id == line_id,
                     RateSourcingLineVendor.status != 'removed').all())

    quoted = [p for p in picks if p.rate_amount is not None]

    def _cur(p):
        return (p.rate_currency or '').upper() or '—'

    # Lowest WITHIN each currency, so a comparison never crosses currencies.
    # best_ids holds one winner per currency; with a single currency that is
    # the one overall lowest.
    best_ids = set()
    for cur in {_cur(p) for p in quoted}:
        same = [p for p in quoted if _cur(p) == cur]
        if same:
            best_ids.add(min(same, key=lambda p: p.rate_amount).id)
    # Group rows by currency (quoted first), ascending within each currency;
    # un-quoted vendors last. Never one raw-number sort across currencies.
    def _sort_key(p):
        if p.rate_amount is None:
            return (1, 'zzz', Decimal(0))
        return (0, _cur(p), p.rate_amount)
    picks.sort(key=_sort_key)
    currencies = {_cur(p) for p in quoted}
    mixed_currency = len(currencies) > 1
    awarded_id = next((p.id for p in picks if p.status == 'awarded'), None)

    # Landed cost in INR (base x units + surcharges), so vendors in different
    # currencies compare like-for-like. The lowest all-in wins when every
    # quoted vendor could be converted; otherwise fall back to per-currency.
    from app.services import rate_costing
    units = line.units or 1
    landed = {}
    for p in picks:
        if p.rate_amount is not None:
            d = rate_costing.landed_inr(p, units)
            d['surcharges'] = rate_costing.surcharges_of(p)
            d['line_total'] = p.rate_amount * units
            landed[p.id] = d
    allin_ids = {pid: d['all_in_inr'] for pid, d in landed.items()
                 if d.get('all_in_inr') is not None}
    best_allin_id = (min(allin_ids, key=allin_ids.get) if allin_ids else None)
    all_quoted_have_allin = bool(quoted) and len(allin_ids) == len(quoted)
    # A read of each vendor's reply into suggested fields, where one exists.
    import json as _json
    from app.services import rate_extract
    suggestions = {}
    for p in picks:
        if p.suggested_json:
            try:
                sg = _json.loads(p.suggested_json)
            except Exception:
                continue
            # A remarks summary the "Use these numbers" button drops into the
            # rate row, so the surcharges and validity are not lost when only
            # the base rate fills the amount box (the row holds one amount).
            bits = []
            for s in (sg.get('surcharges') or []):
                amt = s.get('amount')
                if amt is not None:
                    bits.append('%s %s %s' % (s.get('name') or 'surcharge',
                                              amt, s.get('currency') or ''))
            parts = []
            if sg.get('all_in') is not None:
                parts.append('all-in %s %s' % (sg['all_in'],
                                               sg.get('currency') or ''))
            if bits:
                parts.append('+ ' + '; '.join(bits))
            if sg.get('validity'):
                parts.append('valid ' + sg['validity'])
            if sg.get('remarks'):
                parts.append(sg['remarks'])
            sg['_rem'] = ' | '.join(parts)[:240]
            suggestions[p.id] = sg
    return render_template('rfq_line_compare.html', line=line,
                           picks=picks, best_ids=best_ids,
                           awarded_id=awarded_id,
                           mixed_currency=mixed_currency,
                           suggestions=suggestions,
                           reader_on=rate_extract.is_enabled(),
                           units=units, landed=landed,
                           best_allin_id=best_allin_id,
                           all_quoted_have_allin=all_quoted_have_allin,
                           n_quoted=len(quoted), n_total=len(picks))


@bp.route('/vendors/<int:vid>/restore', methods=['POST'])
@_signed_in
def vendor_restore(vid):
    from app import db
    from app.models.rate_vendor import RateVendor
    v = RateVendor.query.get(vid)
    if v is None:
        abort(404)
    v.is_active = True
    v.archived_at = None
    v.archived_by = None
    v.archive_reason = None
    db.session.commit()
    flash(f'Vendor “{v.name}” restored.', 'success')
    return redirect(url_for('vendors.vendor_list', archived='1'))
