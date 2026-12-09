"""CRM-MAIL-FIX-27NOV Part 2: a blocked client's duplicates and domain are
caught after the register entry is widened; leaked leads close, and undo
puts everything back."""
import importlib.util
import os

from tests.test_blocked_client_leaks import (  # noqa: F401
    world, flask_app, db, Company, Lead, restrictions, _block, _ROOT)
from app.models.restriction import SCOPE_GROUP  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    'block_everywhere',
    os.path.join(_ROOT, 'scripts', '2026_11_27_block_a_client_everywhere.py'))
widen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(widen)


def _setup():
    entry = _block('WALCHANDNAGAR INDUSTRIES LIMITED', aliases=())
    dup = Company(name='Walchand')
    db.session.add(dup)
    db.session.commit()
    lead = Lead(company='Walchand', company_id=dup.id,
                email='buyer@walchand.example', stage='New Opportunity')
    db.session.add(lead)
    db.session.commit()
    restrictions.cache_clear()
    return entry, dup, lead


def test_the_check_shows_the_leak_and_writes_nothing(world, capsys, tmp_path,
                                                    monkeypatch):
    with flask_app.app_context():
        entry, _dup, lead = _setup()
        assert widen.main(['--name', 'walchand', '--check']) == 0
        out = capsys.readouterr().out
        assert 'LEAKS' in out
        assert 'walchand.example' in out
        db.session.refresh(lead)
        assert lead.stage == 'New Opportunity'


def test_apply_widens_the_block_and_closes_the_lead(world, tmp_path,
                                                   monkeypatch):
    monkeypatch.setattr(widen, 'UNDO_DIR', str(tmp_path))
    with flask_app.app_context():
        entry, _dup, lead = _setup()
        assert widen.main(['--name', 'walchand', '--apply',
                           '--actor', 'TESTER']) == 0
        db.session.refresh(entry)
        db.session.refresh(lead)
        assert entry.scope == SCOPE_GROUP
        assert 'walchand.example' in entry.domains
        assert 'Walchand' in entry.aliases
        assert lead.stage == 'Lost'
        restrictions.cache_clear()
        assert restrictions.check(company_name='Walchand').blocked
        assert restrictions.check(email='new.person@walchand.example').blocked

        batch = os.listdir(tmp_path)[0][:-4]
        assert widen.main(['--undo', '--batch', batch, '--apply',
                           '--actor', 'TESTER']) == 0
        db.session.refresh(entry)
        db.session.refresh(lead)
        assert lead.stage == 'New Opportunity'
        assert entry.domains == []
