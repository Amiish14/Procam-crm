"""CRM-SCAN-03 G: the saved-card clean-up proposes, applies, undoes."""
import importlib.util
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import Company, Contact, app, db  # noqa: E402


def _script():
    path = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), 'scripts', '2026_12_11_fix_saved_cards.py')
    spec = importlib.util.spec_from_file_location('fix_cards', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_logo_fragments_are_cleaned_and_undone():
    from app.models.business_card import BusinessCardImport
    from app.services import bulk_log

    with app.app_context():
        db.create_all()
        acct = Company(name='Zzdemo Shipping GmbH ae ne')
        db.session.add(acct); db.session.flush()
        cnt = Contact(name='MAR Zzdemo J. Boerger', company=acct.name,
                      email='zz@zzdemo-ship.example')
        db.session.add(cnt); db.session.flush()
        card = BusinessCardImport(uploaded_by_id='T1', status='Saved',
                                  extracted_json={'website': 'zzdemo-ship.example'},
                                  created_contact_id=cnt.id,
                                  created_account_id=acct.id)
        db.session.add(card); db.session.commit()

        mod = _script()
        _cards, changes, _review = mod.plan()
        mine = {(type(o).__name__, f): n for cid, o, f, _old, n in changes
                if cid == card.id}
        assert mine[('Contact', 'name')] == 'Zzdemo J. Boerger'
        assert mine[('Company', 'name')] == 'Zzdemo Shipping GmbH'

        with bulk_log.batch(mod.BATCH, actor='T1') as log:
            for cid, o, f, _old, n in changes:
                if cid == card.id:
                    log.set(o, f, n)
            name = log.name
        db.session.commit()
        assert db.session.get(Contact, cnt.id).name == 'Zzdemo J. Boerger'

        bulk_log.undo(name, actor='T1')
        db.session.commit()
        assert db.session.get(Contact, cnt.id).name == 'MAR Zzdemo J. Boerger'
        assert db.session.get(Company, acct.id).name == 'Zzdemo Shipping GmbH ae ne'
