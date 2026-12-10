"""Live-lead cut-off: old untouched open leads close as Lost, reversibly."""
import importlib.util
import os
from datetime import datetime, timedelta

from tests.test_lead_account import flask_app, db, Lead  # noqa: E402

_P = os.path.join(os.path.dirname(__file__), '..', 'scripts',
                  '2026_12_10_close_stale_open_leads.py')
_S = importlib.util.spec_from_file_location('stale_v', _P)
stale = importlib.util.module_from_spec(_S)
_S.loader.exec_module(stale)


def test_only_old_untouched_open_leads_are_picked():
    from app import LeadActivity
    old = datetime.utcnow() - timedelta(days=200)
    cut = datetime.utcnow() - timedelta(days=122)
    with flask_app.app_context():
        db.create_all()
        a = Lead(company='ZS stale', stage='Under Negotiation', created_at=old)
        b = Lead(company='ZS touched', stage='Under Negotiation', created_at=old)
        c = Lead(company='ZS young', stage='Under Negotiation',
                 created_at=datetime.utcnow())
        d = Lead(company='ZS closed', stage='Lost', created_at=old)
        e = Lead(company='ZS kept', stage='Quoted', created_at=old)
        db.session.add_all([a, b, c, d, e])
        db.session.flush()
        db.session.add(LeadActivity(lead_id=b.id, kind='call', subject='x',
                                    occurred_at=datetime.utcnow()))
        db.session.commit()
        ids = {l.id for l in stale.plan(cut, exclude={e.id})}
        try:
            assert a.id in ids
            assert not ids & {b.id, c.id, d.id, e.id}
        finally:
            LeadActivity.query.filter_by(lead_id=b.id).delete()
            Lead.query.filter(Lead.company.like('ZS %')).delete(
                synchronize_session=False)
            db.session.commit()


def test_undo_puts_back_a_cleared_follow_up_date():
    from datetime import date
    from app.services import bulk_log
    with flask_app.app_context():
        db.create_all()
        lead = Lead(company='ZS undo', stage='Quoted',
                    followup_date=date(2026, 12, 7))
        db.session.add(lead)
        db.session.commit()
        with bulk_log.batch('zs.undo.test', actor='ZACT') as log:
            log.set(lead, 'stage', 'Lost')
            log.set(lead, 'followup_date', None)
            name = log.name
        db.session.commit()
        try:
            restored, skipped, problems = bulk_log.undo(name, actor='ZACT')
            db.session.commit()
            assert (restored, skipped) == (2, 0), problems
            back = db.session.get(Lead, lead.id)
            assert back.followup_date == date(2026, 12, 7)
            assert back.stage == 'Quoted'
        finally:
            from app.models.cockpit02 import BulkChangeLog
            BulkChangeLog.query.filter(BulkChangeLog.batch == name).delete()
            Lead.query.filter(Lead.company.like('ZS %')).delete(
                synchronize_session=False)
            db.session.commit()
