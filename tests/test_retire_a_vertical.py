"""CRM-MAIL-FIX-27NOV Part 6.5: retire "Other" -- head row off, leads moved."""
import importlib.util
import os

from tests.test_legacy_verticals_map_to_managed import (  # noqa: F401
    heads, flask_app, db, Lead, VerticalHead, vh)

_P = os.path.join(os.path.dirname(__file__), '..', 'scripts',
                  '2026_12_10_retire_a_vertical.py')
_S = importlib.util.spec_from_file_location('retire_v', _P)
retire = importlib.util.module_from_spec(_S)
_S.loader.exec_module(retire)


def test_retire_refuses_without_targets_then_applies_and_undoes(
        heads, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(retire, 'UNDO_DIR', str(tmp_path))
    with flask_app.app_context():
        db.session.add(VerticalHead(vertical='ZV Other', head_emp_code='ZH',
                                    active=True))
        a = Lead(company='ZV one', procam_vertical='ZV Other', stage='New')
        b = Lead(company='ZV two', procam_vertical='ZV Other', stage='Lost')
        db.session.add_all([a, b])
        db.session.commit()
        vh.cache_clear()
        ids = (a.id, b.id)
        assert 'ZV Other' in vh.managed()
    base = ['--name', 'ZV Other', '--actor', 'ZACT']
    assert retire.main(base + ['--apply', '--move', f'{ids[0]}=ZV Heavy Transport']) == 1
    assert retire.main(base + ['--apply', '--move',
                               f'{ids[0]}=ZV Heavy Transport,{ids[1]}=Nowhere']) == 1
    assert retire.main(base + ['--apply', '--move',
                               f'{ids[0]}=ZV Heavy Transport,{ids[1]}=ZV Project Freight']) == 0
    with flask_app.app_context():
        vh.cache_clear()
        assert 'ZV Other' not in vh.managed()
        assert db.session.get(Lead, ids[0]).procam_vertical == 'ZV Heavy Transport'
        assert db.session.get(Lead, ids[1]).procam_vertical == 'ZV Project Freight'
    batch = [f for f in os.listdir(tmp_path)][0][:-4]
    assert retire.main(['--undo', '--batch', batch, '--apply', '--actor', 'ZACT']) == 0
    with flask_app.app_context():
        vh.cache_clear()
        assert 'ZV Other' in vh.managed()
        assert db.session.get(Lead, ids[0]).procam_vertical == 'ZV Other'


def test_rest_blank_sends_the_unnamed_leads_to_blank(heads, tmp_path,
                                                     monkeypatch):
    monkeypatch.setattr(retire, 'UNDO_DIR', str(tmp_path))
    with flask_app.app_context():
        db.session.add(VerticalHead(vertical='ZV Other', head_emp_code='ZH',
                                    active=True))
        a = Lead(company='ZV three', procam_vertical='ZV Other', stage='New')
        b = Lead(company='ZV four', procam_vertical='ZV Other', stage='Lost')
        db.session.add_all([a, b])
        db.session.commit()
        vh.cache_clear()
        ids = (a.id, b.id)
    assert retire.main(['--name', 'ZV Other', '--actor', 'ZACT', '--apply',
                        '--rest-blank', '--move',
                        f'{ids[0]}=ZV Heavy Transport']) == 0
    with flask_app.app_context():
        assert db.session.get(Lead, ids[0]).procam_vertical == 'ZV Heavy Transport'
        assert db.session.get(Lead, ids[1]).procam_vertical == ''
