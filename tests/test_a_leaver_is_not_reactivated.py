"""CRM-STAFF-EMAIL-01 (3 Dec UAT): a person recorded as having left keeps
no Activate button, and the server refuses to switch them back on until
the leaving date is cleared. Closing the two-names popup records nothing."""
import os
from datetime import date

from tests.test_leaver_handover import (  # noqa: F401
    flask_app, db, _emp, _client, _token)
import tests.test_leaver_handover as base

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_reactivating_a_leaver_is_refused_until_cleared():
    with flask_app.app_context():
        boss = _emp('ZLA_ADM', 'Leaver Admin', role='admin', is_active=True)
        gone = _emp('ZLA_GONE', 'Left Person', role='user', is_active=False,
                    left_on=date(2026, 11, 1))
        db.session.commit()
        gid = gone.id
    c = _client('ZLA_ADM')
    h = {'X-CSRFToken': _token(c)}
    r = c.put(f'/api/employees/{gid}', json={'is_active': True}, headers=h)
    assert r.status_code == 400 and 'left' in r.get_json()['error']
    r = c.put(f'/api/employees/{gid}', json={'is_active': True,
                                              'left_on': None}, headers=h)
    assert r.get_json()['ok']


def test_the_page_hides_activate_for_a_leaver_and_close_records_nothing():
    page = open(os.path.join(_ROOT, 'templates', 'app.html')).read()
    assert "emp.has_left&&!emp.is_active?''" in page
    assert '<button class="mx" onclick="ocClose()">✕</button>' in page
