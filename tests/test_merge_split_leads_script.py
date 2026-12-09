"""CRM-MAIL-FIX-27NOV Part 3.5: the split-lead merge script folds named
pairs through the reversible merge; --check writes nothing."""
import importlib.util
import os

from tests.test_lead_merge import flask_app, _clean, _lead, _account  # noqa: F401
from app import Lead, db  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_S = importlib.util.spec_from_file_location(
    'merge_split', os.path.join(_ROOT, 'scripts', '2026_11_27_merge_split_leads.py'))
script = importlib.util.module_from_spec(_S)
_S.loader.exec_module(script)


def test_check_writes_nothing_and_apply_merges():
    with flask_app.app_context():
        acct = _account()
        a = _lead('Freight Charges RA-57993', account=acct)
        b = _lead('BID ALERT NOTIFICATION RA-57993', account=acct)
        db.session.commit()
        pair = f'{b.id}:{a.id}'
        assert script.main(['--pairs', pair, '--check']) == 0
        db.session.refresh(b)
        assert b.merged_into_id is None
        assert script.main(['--pairs', pair, '--apply', '--actor', 'TESTER']) == 0
        db.session.refresh(b)
        assert b.merged_into_id == a.id


def test_a_bad_pair_is_refused():
    with flask_app.app_context():
        assert script.main(['--pairs', 'x:y', '--check']) == 1
