"""The rate-sourcing vendor master — CRM-RSA-01 foundation.

/vendors was a 404; this is the register the Rate Sourcing Agent reads to
suggest whom to ask and to send one mail per vendor. Email first: it is what
an RFQ goes to, so it is searched and shown; phone is secondary.

Pages (standalone, like the rest of the CRM): a searchable list, an add/edit
form, and archive/restore. A vendor is never hard-deleted — an RFQ that named
it must still resolve — it is archived with a reason and can be restored.
"""
from datetime import datetime
from functools import wraps

from flask import (Blueprint, abort, flash, redirect, render_template,
                   request, session, url_for)

bp = Blueprint('vendors', __name__)


def _me():
    return session.get('emp_code')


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


@bp.route('/vendors/new')
@_signed_in
def vendor_new():
    return render_template('vendor_form.html', vendor=None,
                           categories=_categories())


@bp.route('/vendors', methods=['POST'])
@_signed_in
def vendor_create():
    from app import db
    from app.models.rate_vendor import RateVendor
    name = (request.form.get('name') or '').strip()
    if not name:
        flash('A vendor needs a name.', 'error')
        return redirect(url_for('vendors.vendor_new'))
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
        flash('A vendor needs a name.', 'error')
        return redirect(url_for('vendors.vendor_edit', vid=vid))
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
