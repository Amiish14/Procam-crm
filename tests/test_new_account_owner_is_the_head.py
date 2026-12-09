"""CRM-MAIL-FIX-27NOV Part 7: the inline new-account form starts on the
vertical head the server would choose, not the first name in the list."""
from tests.test_lead_account import (  # noqa: F401
    flask_app, _clean, _get, VERTICAL)


def test_the_head_endpoint_answers_the_servers_choice(monkeypatch):
    import app.lead_account.routes as routes
    monkeypatch.setattr(routes, '_default_owner',
                        lambda vertical: 'HEADX' if vertical else '')
    with flask_app.app_context():
        j = _get('/api/vertical-head?vertical=' + VERTICAL)
        assert j['emp_code'] == 'HEADX'
        assert j['vertical'] == VERTICAL


def test_no_vertical_no_head():
    with flask_app.app_context():
        j = _get('/api/vertical-head')
        assert j['emp_code'] == ''


def test_the_form_starts_on_automatic_not_the_first_name():
    import os
    page = open(os.path.join(os.path.dirname(__file__), '..', 'templates',
                             'app.html')).read()
    assert '<option value="">Vertical head (automatic)</option>' in page
    assert 'onchange="laDefaultOwner()"' in page
