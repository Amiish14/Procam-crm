"""CRM-MAIL-FIX-27NOV Part 5: manual New Lead -- duplicate gate with a
required reason, official verticals, errors under the field."""
import os

from tests.test_lead_account import (  # noqa: F401
    flask_app, db, Lead, _clean, _client, _post, ADMIN)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _body(**kw):
    b = {'company': 'ZD DEMO DUP TEST', 'source': 'manual',
         'procam_vertical': 'Warehousing', 'project': 'test cargo',
         'site_location': 'Pune',
         'email': 'a@zd-demo-dup.example', 'assigned_to': ADMIN,
         'check_duplicates': True}
    b.update(kw)
    return b


def _cleanup():
    Lead.query.filter(Lead.company.like('ZD DEMO%')).delete(
        synchronize_session=False)
    db.session.commit()


def test_a_second_open_lead_needs_a_reason():
    with flask_app.app_context():
        _cleanup()
    first = _post('/api/leads', _body()).get_json()
    assert first['ok'], first
    again = _post('/api/leads', _body(company='ZD Demo Dup Test Ltd'))
    assert again.status_code == 409
    j = again.get_json()
    assert j['needs'] == 'duplicate'
    assert j['duplicates'][0]['id'] == first['id']
    anyway = _post('/api/leads', _body(dup_reason='different project')).get_json()
    assert anyway['ok']
    with flask_app.app_context():
        _cleanup()


def test_the_same_company_domain_is_a_duplicate_too():
    with flask_app.app_context():
        _cleanup()
    assert _post('/api/leads', _body()).get_json()['ok']
    r = _post('/api/leads', _body(company='ZD Other Name',
                                  email='b@zd-demo-dup.example'))
    assert r.status_code == 409
    with flask_app.app_context():
        _cleanup()


def test_the_form_uses_the_master_list_and_stays_open():
    page = open(os.path.join(_ROOT, 'templates', 'app.html')).read()
    assert "options:[''].concat(VERTICAL_OPTIONS)" in page
    assert "'General Transport','Heavy Cargo'" not in page
    assert 'markMissing: function' in page
    assert "r.needs === 'duplicate'" in page
    assert 'check_duplicates: true' in page
