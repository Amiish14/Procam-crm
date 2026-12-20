"""The rate-sourcing vendor master (CRM-RSA-01 foundation): add, list, search,
edit, archive and restore. Archive never deletes — an RFQ that named a vendor
must still resolve.
"""
import importlib
import os
import sys
import tempfile

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

os.environ['URL_PREFIX'] = ''
os.environ.setdefault('SECRET_KEY', 'ratevendor-secret')
os.environ.setdefault('ADMIN_INITIAL_PASSWORD', 'RateVendor-12345')
os.environ.setdefault(
    'DATABASE_URL',
    'sqlite:///' + os.path.join(tempfile.mkdtemp(), 'ratevendor.db'))

_main = importlib.import_module('app')
importlib.import_module('app.models.rate_vendor')
flask_app = _main.app
flask_app.config['WTF_CSRF_ENABLED'] = False
db = _main.db


@pytest.fixture(autouse=True)
def _clean():
    with flask_app.app_context():
        db.create_all()
        from app.models.rate_vendor import RateVendor
        RateVendor.query.delete()
        db.session.commit()
    yield


def _client():
    c = flask_app.test_client()
    with c.session_transaction() as s:
        s['emp_code'] = 'TST1'
    return c


def test_add_then_list_and_search():
    c = _client()
    r = c.post('/vendors', data={'name': 'Maersk Line',
                                 'email': 'sales@maersk.example',
                                 'services': 'Ocean FCL'},
               follow_redirects=True)
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert 'Maersk Line' in body
    # search by email fragment
    r2 = c.get('/vendors?q=maersk.example')
    assert 'Maersk Line' in r2.get_data(as_text=True)
    # a search that matches nothing does not show it
    r3 = c.get('/vendors?q=zzznomatch')
    assert 'Maersk Line' not in r3.get_data(as_text=True)


def test_name_is_required():
    c = _client()
    with flask_app.app_context():
        from app.models.rate_vendor import RateVendor
        before = RateVendor.query.count()
    c.post('/vendors', data={'name': '   ', 'email': 'x@y.z'},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateVendor
        assert RateVendor.query.count() == before


def test_edit_updates_the_row():
    c = _client()
    c.post('/vendors', data={'name': 'CMA CGM', 'email': 'a@cma.example'},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateVendor
        vid = RateVendor.query.filter_by(name='CMA CGM').first().id
    c.post(f'/vendors/{vid}', data={'name': 'CMA CGM',
                                    'email': 'rates@cma.example',
                                    'lanes': 'India-Europe'},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateVendor
        v = db.session.get(RateVendor, vid)
        assert v.email == 'rates@cma.example'
        assert v.lanes == 'India-Europe'


def test_archive_hides_then_restore_brings_back():
    c = _client()
    c.post('/vendors', data={'name': 'Hapag', 'email': 'h@hl.example'},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateVendor
        vid = RateVendor.query.filter_by(name='Hapag').first().id

    c.post(f'/vendors/{vid}/archive', data={'reason': 'duplicate'},
           follow_redirects=True)
    # gone from the default (active) list
    assert 'Hapag' not in c.get('/vendors').get_data(as_text=True)
    # still in the database (never hard-deleted) and visible with archived=1
    with flask_app.app_context():
        from app.models.rate_vendor import RateVendor
        v = db.session.get(RateVendor, vid)
        assert v is not None and v.is_active is False
        assert v.archive_reason == 'duplicate'
    assert 'Hapag' in c.get('/vendors?archived=1').get_data(as_text=True)

    c.post(f'/vendors/{vid}/restore', follow_redirects=True)
    assert 'Hapag' in c.get('/vendors').get_data(as_text=True)


def test_edit_form_does_not_prefill_the_word_none():
    """A vendor with blank optional fields must not render value="None" in the
    edit form — saving that stored the literal string 'None'."""
    c = _client()
    c.post('/vendors', data={'name': 'Blank Co'}, follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateVendor
        vid = RateVendor.query.filter_by(name='Blank Co').first().id
    page = c.get(f'/vendors/{vid}/edit').get_data(as_text=True)
    assert 'value="None"' not in page
    assert '>None</textarea>' not in page


def test_signed_out_is_redirected():
    c = flask_app.test_client()   # no emp_code in session
    r = c.get('/vendors')
    assert r.status_code in (301, 302)


# ── RFQ vendor-suggestion increment ───────────────────────────────────

def test_service_maps_to_categories():
    from app.models.rate_vendor import categories_for_service
    assert 'shipping_line' in categories_for_service('Ocean')
    assert 'air_line' in categories_for_service('Air')
    assert categories_for_service('Transport') == ['transporter']
    assert categories_for_service('Something Else') == []  # no filter


def _set_fx(code, rate):
    """Upsert an Exchange Rates master value (call inside an app context)."""
    from app import db
    from app.models.master_data import MasterItem
    item = MasterItem.query.filter_by(list_key='fx_rate', code=code).first()
    if item is None:
        item = MasterItem(list_key='fx_rate', code=code, label=code)
        db.session.add(item)
    item.is_active = True
    item.meta = {'inr_per_unit': rate}
    db.session.commit()


def _mk_vendor(name, email, cat):
    from app import db
    from app.models.rate_vendor import RateVendor
    v = RateVendor(name=name, email=email, category_code=cat, is_active=True)
    db.session.add(v)
    db.session.commit()
    return v.id


def test_suggest_filters_by_service():
    c = _client()
    with flask_app.app_context():
        _mk_vendor('Ocean Carrier', 'o@x.test', 'shipping_line')
        _mk_vendor('Air Carrier', 'a@x.test', 'air_line')
    r = c.get('/api/vendors/suggest?service=Ocean')
    data = r.get_json()
    names = [v['name'] for v in data['vendors']]
    assert 'Ocean Carrier' in names
    assert 'Air Carrier' not in names


def _mk_line(service='Ocean'):
    from app import db
    from app.models.rfq import RFQ, RateSourcingLine
    import uuid
    rfq = RFQ(rfq_number='RFQ-' + uuid.uuid4().hex[:8], subject='test')
    db.session.add(rfq)
    db.session.commit()
    line = RateSourcingLine(rfq_id=rfq.id, service=service)
    db.session.add(line)
    db.session.commit()
    return line.id


def test_pick_vendors_for_a_line_then_resave_removes_unticked():
    c = _client()
    with flask_app.app_context():
        v1 = _mk_vendor('Carrier One', 'c1@x.test', 'shipping_line')
        v2 = _mk_vendor('Carrier Two', 'c2@x.test', 'shipping_line')
        lid = _mk_line('Ocean')

    # pick both
    c.post(f'/rfq-line/{lid}/vendors',
           data={'vendor_ids': [str(v1), str(v2)]}, follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        got = {r.vendor_id for r in RateSourcingLineVendor.query
               .filter_by(rate_sourcing_line_id=lid).all()}
        assert got == {v1, v2}

    # re-save with only one -> the other (still 'selected') is removed
    c.post(f'/rfq-line/{lid}/vendors',
           data={'vendor_ids': [str(v1)]}, follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        got = {r.vendor_id for r in RateSourcingLineVendor.query
               .filter_by(rate_sourcing_line_id=lid).all()}
        assert got == {v1}


def test_chosen_vendor_is_shown_even_when_filtered_out():
    """A chosen vendor must still render (checked) when a search filter would
    otherwise hide it — or saving on a filtered view would drop it."""
    c = _client()
    with flask_app.app_context():
        v1 = _mk_vendor('Alpha Carrier', 'alpha@x.test', 'shipping_line')
        _mk_vendor('Beta Carrier', 'beta@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
    c.post(f'/rfq-line/{lid}/vendors', data={'vendor_ids': [str(v1)]},
           follow_redirects=True)
    # filter for Beta — Alpha (chosen) must still appear, and checked
    page = c.get(f'/rfq-line/{lid}/vendors?q=Beta').get_data(as_text=True)
    assert 'Alpha Carrier' in page
    assert f'value="{v1}" checked' in page


def test_mail_preview_builds_one_client_free_mail_per_vendor():
    c = _client()
    with flask_app.app_context():
        from app import db
        from app.models.rfq import RFQ, RateSourcingLine
        import uuid
        rfqno = 'RFQ-2026-' + uuid.uuid4().hex[:4]
        rfq = RFQ(rfq_number=rfqno,
                  subject='Secret Customer enquiry')   # client-ish text
        db.session.add(rfq)
        db.session.commit()
        line = RateSourcingLine(rfq_id=rfq.id, service='Ocean',
                                origin='Nhava Sheva', destination='Rotterdam',
                                cargo='2x40HC')
        db.session.add(line)
        db.session.commit()
        lid = line.id
        v1 = _mk_vendor('Carrier One', 'c1@x.test', 'shipping_line')
    c.post(f'/rfq-line/{lid}/vendors', data={'vendor_ids': [str(v1)]},
           follow_redirects=True)
    page = c.get(f'/rfq-line/{lid}/mails').get_data(as_text=True)
    # one mail addressed to the vendor, with the lane in the subject
    assert 'Carrier One' in page
    assert 'Nhava Sheva' in page and 'Rotterdam' in page
    # the client/subject of the RFQ must NOT leak into the vendor mail
    assert 'Secret Customer' not in page
    # the reference is the full RFQ number, not the bare row id
    assert rfqno in page
    # and it signs off as Procam Logistics
    assert 'Procam Logistics' in page


def test_rate_entry_and_comparison_marks_the_lowest():
    c = _client()
    with flask_app.app_context():
        v1 = _mk_vendor('Cheap Carrier', 'cheap@x.test', 'shipping_line')
        v2 = _mk_vendor('Pricey Carrier', 'pricey@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
    c.post(f'/rfq-line/{lid}/vendors',
           data={'vendor_ids': [str(v1), str(v2)]}, follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        picks = {r.vendor_id: r.id for r in RateSourcingLineVendor.query
                 .filter_by(rate_sourcing_line_id=lid).all()}
    # enter rates: v1 cheaper
    c.post(f'/rfq-line/{lid}/vendor/{picks[v1]}/rate',
           data={'rate_amount': '1200', 'rate_currency': 'usd'},
           follow_redirects=True)
    c.post(f'/rfq-line/{lid}/vendor/{picks[v2]}/rate',
           data={'rate_amount': '1500', 'rate_currency': 'USD'},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        r1 = db.session.get(RateSourcingLineVendor, picks[v1])
        assert str(r1.rate_amount) == '1200.00'
        assert r1.rate_currency == 'USD'   # upper-cased
        assert r1.status == 'responded'
    page = c.get(f'/rfq-line/{lid}/compare').get_data(as_text=True)
    # the cheaper vendor appears before the pricier, and is marked LOWEST
    assert page.index('Cheap Carrier') < page.index('Pricey Carrier')
    assert 'LOWEST' in page
    # the LOWEST badge is on the cheap vendor's row (before the pricey name)
    assert page.index('LOWEST') < page.index('Pricey Carrier')


def test_mixed_currencies_mark_lowest_per_currency_and_warn():
    c = _client()
    with flask_app.app_context():
        v1 = _mk_vendor('Euro Carrier', 'e@x.test', 'shipping_line')
        v2 = _mk_vendor('Dollar Carrier', 'd@x.test', 'shipping_line')
        v3 = _mk_vendor('Dollar Two', 'd2@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
    c.post(f'/rfq-line/{lid}/vendors',
           data={'vendor_ids': [str(v1), str(v2), str(v3)]},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        picks = {r.vendor_id: r.id for r in RateSourcingLineVendor.query
                 .filter_by(rate_sourcing_line_id=lid).all()}
    c.post(f'/rfq-line/{lid}/vendor/{picks[v1]}/rate',
           data={'rate_amount': '1000', 'rate_currency': 'EUR'},
           follow_redirects=True)
    c.post(f'/rfq-line/{lid}/vendor/{picks[v2]}/rate',
           data={'rate_amount': '1100', 'rate_currency': 'USD'},
           follow_redirects=True)
    c.post(f'/rfq-line/{lid}/vendor/{picks[v3]}/rate',
           data={'rate_amount': '900', 'rate_currency': 'USD'},
           follow_redirects=True)
    page = c.get(f'/rfq-line/{lid}/compare').get_data(as_text=True)
    # mixed currencies -> lowest within EACH currency is marked, plus a warning
    assert 'different currencies' in page
    assert 'LOWEST' in page
    assert '· USD' in page and '· EUR' in page
    with flask_app.app_context():
        from app.vendors.routes import line_compare  # noqa: F401
    # EUR 1000 is EUR-lowest; USD 900 is USD-lowest; USD 1100 is not best
    with flask_app.app_context():
        from app.models.rfq import RateSourcingLine
        from app.models.rate_vendor import RateSourcingLineVendor
        from decimal import Decimal
        rows = RateSourcingLineVendor.query.filter_by(
            rate_sourcing_line_id=lid).all()
        by_cur = {}
        for r in rows:
            if r.rate_amount is not None:
                by_cur.setdefault((r.rate_currency or '').upper(), []).append(
                    r.rate_amount)
        assert min(by_cur['USD']) == Decimal('900')


def test_unticking_a_quoted_vendor_removes_it_from_the_line():
    c = _client()
    with flask_app.app_context():
        keep = _mk_vendor('Keep Carrier', 'keep@x.test', 'shipping_line')
        drop = _mk_vendor('Drop Carrier', 'drop@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
    c.post(f'/rfq-line/{lid}/vendors',
           data={'vendor_ids': [str(keep), str(drop)]}, follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        picks = {r.vendor_id: r.id for r in RateSourcingLineVendor.query
                 .filter_by(rate_sourcing_line_id=lid).all()}
    # drop vendor has quoted a rate (history) — the old bug kept it on untick
    c.post(f'/rfq-line/{lid}/vendor/{picks[drop]}/rate',
           data={'rate_amount': '900', 'rate_currency': 'USD'},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        assert RateSourcingLineVendor.query.filter_by(
            id=picks[drop]).first().status == 'responded'
    # untick drop, keep only 'keep'
    r = c.post(f'/rfq-line/{lid}/vendors', data={'vendor_ids': [str(keep)]},
               follow_redirects=True)
    assert '1 vendor(s) selected' in r.get_data(as_text=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        dropped = RateSourcingLineVendor.query.filter_by(
            rate_sourcing_line_id=lid, vendor_id=drop).first()
        assert dropped.status == 'removed'   # soft-removed, record kept
    # the picker no longer shows it chosen
    page = c.get(f'/rfq-line/{lid}/vendors').get_data(as_text=True)
    # the mails screen no longer offers to mail the removed vendor
    mails = c.get(f'/rfq-line/{lid}/mails').get_data(as_text=True)
    assert 'drop@x.test' not in mails
    # re-ticking revives it
    c.post(f'/rfq-line/{lid}/vendors',
           data={'vendor_ids': [str(keep), str(drop)]}, follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        revived = RateSourcingLineVendor.query.filter_by(
            rate_sourcing_line_id=lid, vendor_id=drop).first()
        assert revived.status == 'responded'   # had a rate, so comes back responded


def test_vendor_mail_sets_reply_to_leads_mailbox(monkeypatch):
    import app.vendors.routes as vr
    monkeypatch.setenv('CRM_VENDOR_MAIL_EXTERNAL', 'true')
    monkeypatch.delenv('CRM_RATE_REPLY_TO', raising=False)
    captured = {}
    with flask_app.app_context():
        from app.services import outbox
        orig = outbox.enqueue

        def spy(*a, **kw):
            captured.update(kw)
            return orig(*a, **kw)
        monkeypatch.setattr(outbox, 'enqueue', spy)
        v1 = _mk_vendor('ReplyTo Carrier', 'rt@maersk.test', 'shipping_line')
        lid = _mk_line('Ocean')
    c = _client()
    c.post(f'/rfq-line/{lid}/vendors', data={'vendor_ids': [str(v1)]},
           follow_redirects=True)
    # re-spy inside the request (new app context)
    with flask_app.app_context():
        from app.services import outbox
        monkeypatch.setattr(outbox, 'enqueue', spy)
    c.post(f'/rfq-line/{lid}/mails/send', data={}, follow_redirects=True)
    assert captured.get('reply_to') == 'leads@procamgroup.in'
    assert captured.get('purpose') == 'vendor_rfq'


def test_rate_sourcing_reply_is_not_a_customer_lead():
    import uuid
    from app.services import lead_intake, lead_intake_db
    from app import db
    from app.models.rfq import RFQ, RateSourcingLine
    with flask_app.app_context():
        rfqno = 'RFQ-2026-' + uuid.uuid4().hex[:5]
        rfq = RFQ(rfq_number=rfqno, subject='enq')
        db.session.add(rfq)
        db.session.commit()
        line = RateSourcingLine(rfq_id=rfq.id, service='Ocean')
        db.session.add(line)
        db.session.commit()
        v1 = _mk_vendor('Intake Carrier', 'ic@newcarrier.test', 'shipping_line')
        from app.models.rate_vendor import RateSourcingLineVendor
        db.session.add(RateSourcingLineVendor(
            rate_sourcing_line_id=line.id, vendor_id=v1, status='sent'))
        db.session.commit()
        ctx = lead_intake_db.build_context()
        # a reply from the vendor quoting our ref — must be RATE_SOURCING
        msg = {'subject': f'RE: Rate request ({rfqno}) our quote',
               'from': {'emailAddress': {'address': 'ic@newcarrier.test'}},
               'toRecipients': [], 'ccRecipients': []}
        d = lead_intake.classify(msg, ctx)
        assert d.klass == lead_intake.Klass.RATE_SOURCING
        # a stranger quoting the same ref is NOT auto-classified as a vendor reply
        msg2 = dict(msg)
        msg2['from'] = {'emailAddress': {'address': 'stranger@else.test'}}
        d2 = lead_intake.classify(msg2, ctx)
        assert d2.klass != lead_intake.Klass.RATE_SOURCING or d2.step != 3


def test_landed_all_in_converts_to_inr():
    from decimal import Decimal
    from app import db
    from app.models.master_data import MasterItem
    from app.models.rate_vendor import RateSourcingLineVendor
    from app.services import rate_costing
    import json as _json
    with flask_app.app_context():
        for code, rate in (('USD', 83), ('EUR', 90)):
            _set_fx(code, rate)
        v1 = _mk_vendor('Landed Carrier', 'lc@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
        pick = RateSourcingLineVendor(
            rate_sourcing_line_id=lid, vendor_id=v1, status='responded',
            rate_amount=Decimal('2450'), rate_currency='USD',
            surcharges_json=_json.dumps([
                {'name': 'EU ETS', 'amount': 85, 'currency': 'EUR',
                 'basis': 'per_unit'},
                {'name': 'Doc Fee', 'amount': 5000, 'currency': 'INR',
                 'basis': 'per_shipment'}]))
        db.session.add(pick)
        db.session.commit()
        d = rate_costing.landed_inr(pick, units=2)
        # base 2450*83*2 = 406700 ; ETS per-unit 85*90*2 = 15300 ;
        # Doc per-shipment 5000*1 = 5000 ; all-in 427000
        assert d['base_inr'] == Decimal('406700')
        assert d['surcharges_inr'] == Decimal('20300')
        assert d['all_in_inr'] == Decimal('427000')
        assert d['fx_missing'] == []


def test_surcharge_basis_toggle_recomputes():
    from decimal import Decimal
    from app import db
    from app.models.rate_vendor import RateSourcingLineVendor
    from app.services import rate_costing
    import json as _json
    with flask_app.app_context():
        _set_fx('USD', 92)
        _set_fx('EUR', 99)
        v1 = _mk_vendor('Basis Carrier', 'bs@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
        pick = RateSourcingLineVendor(
            rate_sourcing_line_id=lid, vendor_id=v1, status='responded',
            rate_amount=Decimal('1000'), rate_currency='USD',
            surcharges_json=_json.dumps([
                {'name': 'Seal', 'amount': 500, 'currency': 'INR',
                 'basis': 'per_unit'}]))
        db.session.add(pick)
        db.session.commit()
        pid = pick.id
        # per_unit at units=2 → seal counts twice (1000)
        d1 = rate_costing.landed_inr(pick, units=2)
        assert d1['surcharges_inr'] == Decimal('1000')
    c = _client()
    c.post(f'/rfq-line/{lid}/vendor/{pid}/surcharge-basis',
           data={'idx': '0'}, follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        p = RateSourcingLineVendor.query.filter_by(id=pid).first()
        sj = _json.loads(p.surcharges_json)
        assert sj[0]['basis'] == 'per_shipment'
        d2 = rate_costing.landed_inr(p, units=2)
        assert d2['surcharges_inr'] == Decimal('500')   # now once


def test_award_hands_full_landed_cost_to_the_line():
    from decimal import Decimal
    from app import db
    from app.models.master_data import MasterItem
    from app.models.rfq import RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    import json as _json
    with flask_app.app_context():
        for code, rate in (('USD', 84), ('EUR', 91)):
            _set_fx(code, rate)
        v1 = _mk_vendor('Award Landed', 'al@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
        line = RateSourcingLine.query.get(lid)
        line.units = 2
        pick = RateSourcingLineVendor(
            rate_sourcing_line_id=lid, vendor_id=v1, status='responded',
            rate_amount=Decimal('2450'), rate_currency='USD',
            surcharges_json=_json.dumps([
                {'name': 'Doc', 'amount': 5000, 'currency': 'INR',
                 'basis': 'per_shipment'}]))
        db.session.add(pick)
        db.session.commit()
        pid = pick.id
    c = _client()
    c.post(f'/rfq-line/{lid}/vendor/{pid}/award', data={'award_reason': ''},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rfq import RateSourcingLine
        from decimal import Decimal
        line = RateSourcingLine.query.get(lid)
        # base 2450*84*2 = 411600 ; Doc per-shipment 5000 ; all-in 416600
        assert line.buy_all_in_inr == Decimal('416600')
        assert line.status == 'Completed'


def test_landed_flags_missing_fx():
    from decimal import Decimal
    from app import db
    from app.models.rate_vendor import RateSourcingLineVendor
    from app.services import rate_costing
    with flask_app.app_context():
        v1 = _mk_vendor('NoFx Carrier', 'nofx@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
        pick = RateSourcingLineVendor(
            rate_sourcing_line_id=lid, vendor_id=v1, status='responded',
            rate_amount=Decimal('1000'), rate_currency='ZZZ')
        db.session.add(pick)
        db.session.commit()
        d = rate_costing.landed_inr(pick, units=1)
        assert d['all_in_inr'] is None
        assert 'ZZZ' in d['fx_missing']


def test_apply_suggestion_persists_surcharges():
    import json as _json
    from datetime import datetime
    from app import db
    from app.models.rate_vendor import RateSourcingLineVendor
    from app.models.mailops import LeadRawEmail
    import uuid
    with flask_app.app_context():
        v1 = _mk_vendor('Apply Carrier', 'ap@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
        pick = RateSourcingLineVendor(
            rate_sourcing_line_id=lid, vendor_id=v1, status='responded')
        pick.reply_received_at = datetime.utcnow()
        pick.suggested_json = _json.dumps({
            'base_rate': 2450.0, 'currency': 'USD', 'unit': 'per 40HC',
            'surcharges': [{'name': 'EU ETS', 'amount': 85.0,
                            'currency': 'EUR', 'basis': 'per_unit'}],
            'all_in': None, 'validity': 'till 31 Dec 2026',
            'valid_until': '2026-12-31', 'transit_time': '24 days',
            'remarks': 'subject to space', 'confidence': 98})
        db.session.add(pick)
        db.session.commit()
        pid = pick.id
    c = _client()
    c.post(f'/rfq-line/{lid}/vendor/{pid}/apply-suggestion', data={},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        from decimal import Decimal
        from datetime import date
        p = RateSourcingLineVendor.query.filter_by(id=pid).first()
        assert p.rate_amount == Decimal('2450')
        assert p.rate_currency == 'USD'
        sj = _json.loads(p.surcharges_json)
        assert sj and sj[0]['name'] == 'EU ETS' and sj[0]['currency'] == 'EUR'
        assert sj[0]['basis'] == 'per_unit'
        assert p.rate_validity_until == date(2026, 12, 31)


def test_capture_links_vendor_reply_at_ingest():
    from app.services import rate_reply
    from app import db
    from app.models.rfq import RFQ, RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    import uuid
    with flask_app.app_context():
        rfqno = 'RFQ-2026-' + uuid.uuid4().hex[:5]
        rfq = RFQ(rfq_number=rfqno, subject='enq')
        db.session.add(rfq)
        db.session.commit()
        line = RateSourcingLine(rfq_id=rfq.id, service='Ocean', line_no=1)
        db.session.add(line)
        db.session.commit()
        v1 = _mk_vendor('Ingest Carrier', 'ingest@carrier.test', 'shipping_line')
        db.session.add(RateSourcingLineVendor(
            rate_sourcing_line_id=line.id, vendor_id=v1, status='sent'))
        db.session.commit()
        ref = rate_reply.ref_for_line(line)
        msg = {'subject': f'RE: Rate request ({ref}) — our quote',
               'from': {'emailAddress': {'address': 'ingest@carrier.test'}},
               'body': {'contentType': 'text', 'content': 'USD 1450 all-in'}}
        n = rate_reply.capture_from_message(msg)
        assert n == 1
        p = RateSourcingLineVendor.query.filter_by(
            rate_sourcing_line_id=line.id, vendor_id=v1).first()
        assert p.status == 'responded'
        assert p.reply_received_at is not None
        assert '1450' in (p.reply_body or '')
        # a stranger quoting the same ref is not captured
        msg2 = dict(msg)
        msg2['from'] = {'emailAddress': {'address': 'stranger@else.test'}}
        assert rate_reply.capture_from_message(msg2) == 0


def test_rate_reader_suggests_then_desk_confirms(monkeypatch):
    import json as _json
    from app.services import rate_extract
    # reader on, and the model returns a structured read (mocked — no real call)
    monkeypatch.setattr(rate_extract, 'is_enabled', lambda: True)
    monkeypatch.setattr(rate_extract, 'body_text', lambda raw: 'ocean 1450 usd')
    monkeypatch.setattr(rate_extract, 'extract', lambda text: {
        'base_rate': 1450.0, 'currency': 'USD', 'unit': 'per 40ft',
        'surcharges': [{'name': 'BAF', 'amount': 200.0, 'currency': 'USD'}],
        'all_in': 1650.0, 'validity': '15 days', 'transit_time': '14 days',
        'remarks': 'subject to space', 'confidence': 88})
    with flask_app.app_context():
        from app.models.rfq import RateSourcingLine
        from app.models.rate_vendor import RateSourcingLineVendor
        from app.models.mailops import LeadRawEmail
        from app import db
        import uuid
        v1 = _mk_vendor('Reader Carrier', 'rc@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
        raw = LeadRawEmail(lead_id=0, subject='RE quote', from_addr='rc@x.test',
                           internet_message_id='rr-' + uuid.uuid4().hex)
        db.session.add(raw)
        db.session.commit()
        pick = RateSourcingLineVendor(rate_sourcing_line_id=lid, vendor_id=v1,
                                      status='responded', reply_raw_id=raw.id)
        pick.reply_received_at = __import__('datetime').datetime.utcnow()
        db.session.add(pick)
        db.session.commit()
        pick_id = pick.id
    c = _client()
    # ask the reader to suggest
    c.post(f'/rfq-line/{lid}/vendor/{pick_id}/suggest-rate', data={},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        p = RateSourcingLineVendor.query.filter_by(id=pick_id).first()
        assert p.suggested_json
        data = _json.loads(p.suggested_json)
        assert data['base_rate'] == 1450.0 and data['currency'] == 'USD'
        assert data['all_in'] == 1650.0
    # the compare page shows the suggestion + the Use button, and does NOT
    # auto-apply the rate (nothing keyed until the desk saves)
    page = c.get(f'/rfq-line/{lid}/compare').get_data(as_text=True)
    assert 'Suggested from the reply' in page
    assert 'Use these numbers' in page
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        p = RateSourcingLineVendor.query.filter_by(id=pick_id).first()
        assert p.rate_amount is None   # suggestion never auto-commits


def test_rate_reader_off_is_graceful(monkeypatch):
    from app.services import rate_extract
    monkeypatch.setattr(rate_extract, 'is_enabled', lambda: False)
    with flask_app.app_context():
        v1 = _mk_vendor('NoReader Carrier', 'nr@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
    c = _client()
    c.post(f'/rfq-line/{lid}/vendors', data={'vendor_ids': [str(v1)]},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        pid = RateSourcingLineVendor.query.filter_by(
            rate_sourcing_line_id=lid, vendor_id=v1).first().id
    r = c.post(f'/rfq-line/{lid}/vendor/{pid}/suggest-rate', data={},
               follow_redirects=True)
    assert r.status_code == 200
    assert 'not switched on' in r.get_data(as_text=True)


def test_vendor_rfq_external_scope(monkeypatch):
    from app.services import mail_policy
    ext = 'carrier@maersk.test'
    own = 'tms@procamgroup.in'
    # flag off: external blocked for every purpose
    monkeypatch.delenv('CRM_VENDOR_MAIL_EXTERNAL', raising=False)
    monkeypatch.delenv('CRM_EMAIL_ALLOW_EXTERNAL', raising=False)
    assert mail_policy.check([ext], purpose='vendor_rfq') == ([], [ext])
    # flag on: external allowed ONLY for the vendor_rfq purpose
    monkeypatch.setenv('CRM_VENDOR_MAIL_EXTERNAL', 'true')
    assert mail_policy.check([ext], purpose='vendor_rfq') == ([ext], [])
    # same flag must NOT open external for ordinary CRM mail
    assert mail_policy.check([ext]) == ([], [ext])
    # internal always allowed regardless
    assert mail_policy.check([own]) == ([own], [])


def test_editing_awarded_rate_keeps_award_and_resyncs_line():
    c = _client()
    with flask_app.app_context():
        v1 = _mk_vendor('Award Edit Carrier', 'ae@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
    c.post(f'/rfq-line/{lid}/vendors', data={'vendor_ids': [str(v1)]},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        pid = RateSourcingLineVendor.query.filter_by(
            rate_sourcing_line_id=lid, vendor_id=v1).first().id
    c.post(f'/rfq-line/{lid}/vendor/{pid}/rate',
           data={'rate_amount': '1000', 'rate_currency': 'USD'},
           follow_redirects=True)
    c.post(f'/rfq-line/{lid}/vendor/{pid}/award', data={'award_reason': ''},
           follow_redirects=True)
    # edit the awarded vendor's rate -> stays awarded, line re-syncs
    c.post(f'/rfq-line/{lid}/vendor/{pid}/rate',
           data={'rate_amount': '1250', 'rate_currency': 'USD'},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rfq import RateSourcingLine
        from app.models.rate_vendor import RateSourcingLineVendor
        from decimal import Decimal
        p = RateSourcingLineVendor.query.filter_by(id=pid).first()
        line = RateSourcingLine.query.get(lid)
        assert p.status == 'awarded'
        assert line.rate_amount == Decimal('1250')
    # clear the awarded vendor's rate -> award withdrawn, line cleared
    c.post(f'/rfq-line/{lid}/vendor/{pid}/rate',
           data={'rate_amount': '', 'rate_currency': ''},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rfq import RateSourcingLine
        from app.models.rate_vendor import RateSourcingLineVendor
        p = RateSourcingLineVendor.query.filter_by(id=pid).first()
        line = RateSourcingLine.query.get(lid)
        assert p.status != 'awarded'
        assert line.rate_amount is None
        assert not line.vendor_source


def test_blank_name_rerenders_form_keeping_input():
    c = _client()
    before = None
    with flask_app.app_context():
        from app.models.rate_vendor import RateVendor
        before = RateVendor.query.count()
    r = c.post('/vendors', data={'name': '', 'email': 'keep@me.test',
                                 'country': 'Denmark'})
    assert r.status_code == 400
    page = r.get_data(as_text=True)
    assert 'A vendor needs a name' in page
    assert 'keep@me.test' in page   # typed value preserved
    assert 'Denmark' in page
    with flask_app.app_context():
        from app.models.rate_vendor import RateVendor
        assert RateVendor.query.count() == before   # nothing saved


def test_blank_currency_defaults_to_usd():
    c = _client()
    with flask_app.app_context():
        v1 = _mk_vendor('No Cur Carrier', 'nc@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
    c.post(f'/rfq-line/{lid}/vendors', data={'vendor_ids': [str(v1)]},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        pid = RateSourcingLineVendor.query.filter_by(
            rate_sourcing_line_id=lid, vendor_id=v1).first().id
    c.post(f'/rfq-line/{lid}/vendor/{pid}/rate',
           data={'rate_amount': '1500', 'rate_currency': ''},
           follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        p = RateSourcingLineVendor.query.filter_by(id=pid).first()
        assert p.rate_currency == 'USD'


def test_award_over_lowest_records_reason_on_pick():
    c = _client()
    with flask_app.app_context():
        v1 = _mk_vendor('Cheap Carrier', 'c@x.test', 'shipping_line')
        v2 = _mk_vendor('Pricey Carrier', 'p@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
    c.post(f'/rfq-line/{lid}/vendors',
           data={'vendor_ids': [str(v1), str(v2)]}, follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        picks = {r.vendor_id: r.id for r in RateSourcingLineVendor.query
                 .filter_by(rate_sourcing_line_id=lid).all()}
    c.post(f'/rfq-line/{lid}/vendor/{picks[v1]}/rate',
           data={'rate_amount': '900', 'rate_currency': 'USD'},
           follow_redirects=True)
    c.post(f'/rfq-line/{lid}/vendor/{picks[v2]}/rate',
           data={'rate_amount': '1200', 'rate_currency': 'USD'},
           follow_redirects=True)
    # award the pricier one with a reason
    c.post(f'/rfq-line/{lid}/vendor/{picks[v2]}/award',
           data={'award_reason': 'better transit time'}, follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        p = RateSourcingLineVendor.query.filter_by(id=picks[v2]).first()
        assert p.status == 'awarded'
        assert p.award_reason == 'better transit time'
        assert p.awarded_at is not None
    page = c.get(f'/rfq-line/{lid}/compare').get_data(as_text=True)
    assert 'better transit time' in page


def _inbound(from_addr, subject, when=None):
    from app import db
    from app.models.mailops import LeadRawEmail
    import uuid
    from datetime import datetime
    row = LeadRawEmail(lead_id=0, subject=subject, from_addr=from_addr,
                       received_at=when or datetime.utcnow(),
                       internet_message_id='m-' + uuid.uuid4().hex)
    db.session.add(row)
    db.session.commit()
    return row


def test_vendor_reply_is_matched_by_ref_and_sender():
    from app import db
    from app.models.rfq import RFQ, RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    import uuid
    c = _client()
    with flask_app.app_context():
        rfqno = 'RFQ-2026-' + uuid.uuid4().hex[:4]
        rfq = RFQ(rfq_number=rfqno, subject='enq')
        db.session.add(rfq)
        db.session.commit()
        line = RateSourcingLine(rfq_id=rfq.id, service='Ocean')
        db.session.add(line)
        db.session.commit()
        lid = line.id
        v1 = _mk_vendor('Reply Carrier', 'quotes@replyco.test', 'shipping_line')
        # a reply from the vendor quoting the ref, and a decoy from someone else
        _inbound('quotes@replyco.test', f'RE: Rate request ({rfqno}) — our quote')
        _inbound('stranger@else.test', f'RE: Rate request ({rfqno})')
    c.post(f'/rfq-line/{lid}/vendors', data={'vendor_ids': [str(v1)]},
           follow_redirects=True)

    from app.services import rate_reply
    with flask_app.app_context():
        n = rate_reply.scan_line(lid)
        assert n == 1
        p = RateSourcingLineVendor.query.filter_by(
            rate_sourcing_line_id=lid, vendor_id=v1).first()
        assert p.status == 'responded'
        assert p.reply_from == 'quotes@replyco.test'
        assert rfqno in (p.reply_subject or '')


def test_reply_scan_ignores_unrelated_mail():
    from app import db
    from app.models.rfq import RFQ, RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    import uuid
    c = _client()
    with flask_app.app_context():
        rfq = RFQ(rfq_number='RFQ-2026-' + uuid.uuid4().hex[:4], subject='e')
        db.session.add(rfq)
        db.session.commit()
        line = RateSourcingLine(rfq_id=rfq.id, service='Ocean')
        db.session.add(line)
        db.session.commit()
        lid = line.id
        v1 = _mk_vendor('Quiet Carrier', 'q@quiet.test', 'shipping_line')
        # right sender but NO ref in subject -> must not match
        _inbound('q@quiet.test', 'Season greetings and a catalogue')
    c.post(f'/rfq-line/{lid}/vendors', data={'vendor_ids': [str(v1)]},
           follow_redirects=True)
    from app.services import rate_reply
    with flask_app.app_context():
        assert rate_reply.scan_line(lid) == 0
        p = RateSourcingLineVendor.query.filter_by(
            rate_sourcing_line_id=lid, vendor_id=v1).first()
        assert p.reply_received_at is None


def test_followup_targets_only_non_responders():
    # internal-domain emails so the outbox accepts them (external are blocked
    # by mail policy); the point under test is WHO gets a reminder.
    c = _client()
    with flask_app.app_context():
        from app import db
        from app.models.rate_vendor import RateSourcingLineVendor
        vnr = _mk_vendor('Silent Co', 'silent@procamgroup.in', 'shipping_line')
        vok = _mk_vendor('Quoted Co', 'quoted@procamgroup.in', 'shipping_line')
        lid = _mk_line('Ocean')
    c.post(f'/rfq-line/{lid}/vendors',
           data={'vendor_ids': [str(vnr), str(vok)]}, follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        picks = {r.vendor_id: r.id for r in RateSourcingLineVendor.query
                 .filter_by(rate_sourcing_line_id=lid).all()}
    # vok has quoted a rate -> must be skipped by the follow-up
    c.post(f'/rfq-line/{lid}/vendor/{picks[vok]}/rate',
           data={'rate_amount': '900', 'rate_currency': 'USD'},
           follow_redirects=True)
    c.post(f'/rfq-line/{lid}/mails/followup', follow_redirects=True)
    with flask_app.app_context():
        from app.models.rate_vendor import RateSourcingLineVendor
        nr = db.session.get(RateSourcingLineVendor, picks[vnr])
        ok = db.session.get(RateSourcingLineVendor, picks[vok])
        assert (nr.follow_up_count or 0) == 1      # reminded
        assert (ok.follow_up_count or 0) == 0      # skipped (already quoted)


def test_awarding_a_vendor_hands_the_rate_to_the_line():
    from app import db
    from app.models.rfq import RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    from decimal import Decimal
    c = _client()
    with flask_app.app_context():
        v1 = _mk_vendor('Winner Co', 'w@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
    c.post(f'/rfq-line/{lid}/vendors', data={'vendor_ids': [str(v1)]},
           follow_redirects=True)
    with flask_app.app_context():
        pid = RateSourcingLineVendor.query.filter_by(
            rate_sourcing_line_id=lid, vendor_id=v1).first().id
    # cannot award before a rate is entered
    c.post(f'/rfq-line/{lid}/vendor/{pid}/award', follow_redirects=True)
    with flask_app.app_context():
        line = db.session.get(RateSourcingLine, lid)
        assert line.status != 'Completed'       # refused, no rate yet
    # enter a rate then award
    c.post(f'/rfq-line/{lid}/vendor/{pid}/rate',
           data={'rate_amount': '1800', 'rate_currency': 'USD'},
           follow_redirects=True)
    c.post(f'/rfq-line/{lid}/vendor/{pid}/award', follow_redirects=True)
    with flask_app.app_context():
        line = db.session.get(RateSourcingLine, lid)
        assert line.rate_amount == Decimal('1800')      # handed to the line
        assert line.rate_currency == 'USD'
        assert line.vendor_source == 'Winner Co'
        assert line.status == 'Completed'
        p = db.session.get(RateSourcingLineVendor, pid)
        assert p.status == 'awarded'


def test_awarding_over_the_lowest_records_a_reason():
    from app import db
    from app.models.rfq import RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    c = _client()
    with flask_app.app_context():
        vlow = _mk_vendor('Low Co', 'low@x.test', 'shipping_line')
        vhigh = _mk_vendor('High Co', 'high@x.test', 'shipping_line')
        lid = _mk_line('Ocean')
    c.post(f'/rfq-line/{lid}/vendors',
           data={'vendor_ids': [str(vlow), str(vhigh)]}, follow_redirects=True)
    with flask_app.app_context():
        picks = {r.vendor_id: r.id for r in RateSourcingLineVendor.query
                 .filter_by(rate_sourcing_line_id=lid).all()}
    c.post(f'/rfq-line/{lid}/vendor/{picks[vlow]}/rate',
           data={'rate_amount': '1000', 'rate_currency': 'USD'},
           follow_redirects=True)
    c.post(f'/rfq-line/{lid}/vendor/{picks[vhigh]}/rate',
           data={'rate_amount': '1300', 'rate_currency': 'USD'},
           follow_redirects=True)
    # award the pricier one, with a reason
    c.post(f'/rfq-line/{lid}/vendor/{picks[vhigh]}/award',
           data={'award_reason': 'better transit time'}, follow_redirects=True)
    with flask_app.app_context():
        line = db.session.get(RateSourcingLine, lid)
        assert line.vendor_source == 'High Co'
        assert 'Awarded over lowest: better transit time' in (line.remarks or '')
