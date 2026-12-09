"""CRM-MAIL-FIX-27NOV Part 9.1: Lost leads can be found from All Leads, and
the search reaches every lead, not the newest 300 open ones."""
from tests.test_all_leads_list import (  # noqa: F401
    flask_app, db, _flag, _clean, _client, _lead, ADMIN, PREFIX)


def _rows(path):
    return [r for r in _client(ADMIN, 'admin').get(path).get_json()['rows']
            if r['account'].startswith(PREFIX)]


def test_stage_lost_finds_lost_leads():
    with flask_app.app_context():
        _flag(True)
        _lead('Stsinfracon', stage='Lost')
        _lead('Open one')
        db.session.commit()
    rows = _rows('/api/leads/list-v2?mine=0&stage=Lost')
    assert [r['stage'] for r in rows] == ['Lost']


def test_all_incl_closed_shows_both():
    with flask_app.app_context():
        _flag(True)
        _lead('Closed', stage='Lost')
        _lead('Open')
        db.session.commit()
    assert len(_rows('/api/leads/list-v2?mine=0&open=0')) == 2
    assert len(_rows('/api/leads/list-v2?mine=0')) == 1


def test_search_runs_on_the_server_by_name_or_number():
    with flask_app.app_context():
        _flag(True)
        target = _lead('Sangreenrenewables', stage='Lost')
        _lead('Someone else')
        db.session.commit()
        tid = target.id
    rows = _rows('/api/leads/list-v2?mine=0&open=0&q=sangreen')
    assert len(rows) == 1
    rows = _rows(f'/api/leads/list-v2?mine=0&open=0&q=%23{tid}')
    assert len(rows) == 1
