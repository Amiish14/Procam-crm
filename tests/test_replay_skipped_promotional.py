"""Part 1.5: the replay script's verdict on rows already skipped."""
import importlib.util
import os
import types

from tests.test_final_13nov import flask_app  # noqa: F401,E402

_P = os.path.join(os.path.dirname(__file__), '..', 'scripts',
                  '2026_11_27_replay_skipped_promotional.py')
_S = importlib.util.spec_from_file_location('replay_promo', _P)
replay = importlib.util.module_from_spec(_S)
_S.loader.exec_module(replay)


def _row(subject, sender, emp=None):
    return types.SimpleNamespace(subject=subject, from_addr=sender,
                                 forwarded_by_emp=emp)


def test_a_forwarded_rfq_is_replayed():
    with flask_app.app_context():
        v, _why = replay.verdict(_row(
            'FW: Must Win:: TTL-HL-IN-MTD-2026-017 : Transportation of 2 Nos',
            'procamadmin@procamgroup.in'))
        assert v == 'REPLAY'


def test_anything_our_mailbox_forwarded_is_replayed():
    with flask_app.app_context():
        v, _ = replay.verdict(_row('FW: catch up', 'procamadmin@procamgroup.in'))
        assert v == 'REPLAY'


def test_a_real_newsletter_stays():
    with flask_app.app_context():
        v, _ = replay.verdict(_row('Black Friday deals', 'news@mkt.shop.com'))
        assert v == 'STAYS'
