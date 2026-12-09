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


def test_a_forwarded_newsletter_is_not_replayed():
    with flask_app.app_context():
        v, _ = replay.verdict(_row('FW: How Should You Buy Freight in 2027?',
                                   'procamadmin@procamgroup.in'))
        assert v == 'STAYS'


def test_a_real_newsletter_stays():
    with flask_app.app_context():
        v, _ = replay.verdict(_row('Black Friday deals', 'news@mkt.shop.com'))
        assert v == 'STAYS'


def test_the_ingest_log_counts_rfq_like_mail_skipped_as_promotional():
    from datetime import datetime
    from app import db
    from app.models.ingest_log import MailIngestLog
    from app.mailops.routes import _rfq_like_skipped_as_promotional
    from app.services import bulk_mail
    with flask_app.app_context():
        db.create_all()
        before = _rfq_like_skipped_as_promotional() or 0
        row = MailIngestLog(outcome='skipped', received_at=datetime.utcnow(),
                            from_addr='procamadmin@procamgroup.in',
                            subject='FW: Must Win:: Transportation of 2 Nos',
                            reason=bulk_mail.REASON + ' (auto-submitted)',
                            internet_message_id='<zz-p16@test>')
        db.session.add(row)
        db.session.commit()
        try:
            assert _rfq_like_skipped_as_promotional() == before + 1
        finally:
            db.session.delete(row)
            db.session.commit()
