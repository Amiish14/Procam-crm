"""CRM-MAIL-FIX-27NOV Part 6: only a managed vertical (or blank) lands."""
import importlib.util
import os

import pytest

from tests.test_lead_account import flask_app, db, Lead  # noqa: E402
from app.models.email_admin import VerticalAlias, VerticalHead  # noqa: E402
from app.services import vertical_heads as vh  # noqa: E402

_P = os.path.join(os.path.dirname(__file__), '..', 'scripts',
                  '2026_11_27_remap_legacy_verticals.py')
_S = importlib.util.spec_from_file_location('remap_v', _P)
remap = importlib.util.module_from_spec(_S)
_S.loader.exec_module(remap)


@pytest.fixture()
def heads():
    with flask_app.app_context():
        db.create_all()
        saved_h = [(h.vertical, h.head_emp_code, h.active)
                   for h in VerticalHead.query.all()]
        saved_a = [(a.alias, a.vertical) for a in VerticalAlias.query.all()]
        VerticalAlias.query.delete()
        VerticalHead.query.delete()
        for v in ('ZV Heavy Transport', 'ZV Project Freight'):
            db.session.add(VerticalHead(vertical=v, head_emp_code='ZH',
                                        active=True))
        db.session.add(VerticalAlias(alias='zv heavy cargo',
                                     vertical='ZV Heavy Transport'))
        db.session.add(VerticalAlias(alias='zv air freight',
                                     vertical='ZV Project Freight'))
        db.session.commit()
        vh.cache_clear()
        yield
        Lead.query.filter(Lead.company.like('ZV %')).delete(
            synchronize_session=False)
        VerticalAlias.query.delete()
        VerticalHead.query.delete()
        for v, code, active in saved_h:
            db.session.add(VerticalHead(vertical=v, head_emp_code=code,
                                        active=active))
        for alias, v in saved_a:
            db.session.add(VerticalAlias(alias=alias, vertical=v))
        db.session.commit()
        vh.cache_clear()


def test_official_maps_aliases_and_blanks_the_unknown(heads):
    with flask_app.app_context():
        assert vh.official('ZV Heavy Cargo') == 'ZV Heavy Transport'
        assert vh.official('zv air freight') == 'ZV Project Freight'
        assert vh.official('ZV Project Freight') == 'ZV Project Freight'
        assert vh.official('Other') == ''
        assert vh.official('') == ''


def test_the_remap_script_dry_run_then_apply_then_undo(heads, tmp_path,
                                                      monkeypatch):
    monkeypatch.setattr(remap, 'UNDO_DIR', str(tmp_path))
    with flask_app.app_context():
        a = Lead(company='ZV A', stage='New Opportunity',
                 procam_vertical='ZV Heavy Cargo')
        b = Lead(company='ZV B', stage='New Opportunity',
                 procam_vertical='Other')
        c = Lead(company='ZV C', stage='Lost', procam_vertical='ZV Heavy Cargo')
        db.session.add_all([a, b, c])
        db.session.commit()
        assert remap.main(['--check']) == 0
        db.session.refresh(a)
        assert a.procam_vertical == 'ZV Heavy Cargo'
        assert remap.main(['--apply', '--actor', 'TESTER']) == 0
        db.session.refresh(a); db.session.refresh(b); db.session.refresh(c)
        assert a.procam_vertical == 'ZV Heavy Transport'
        assert b.procam_vertical == ''
        assert c.procam_vertical == 'ZV Heavy Cargo'       # closed: untouched
        batch = [f for f in os.listdir(tmp_path)][0][:-4]
        assert remap.main(['--undo', '--batch', batch, '--apply',
                           '--actor', 'TESTER']) == 0
        db.session.refresh(a)
        assert a.procam_vertical == 'ZV Heavy Cargo'


def test_managed_lists_only_the_headed_verticals(heads):
    with flask_app.app_context():
        assert vh.managed() == ['ZV Heavy Transport', 'ZV Project Freight']


def test_the_mode_follows_freight_forwarding_to_its_managed_name(heads):
    from app.services import lead_mode
    from app.models.email_admin import VerticalAlias
    with flask_app.app_context():
        db.session.add(VerticalAlias(alias='freight forwarding',
                                     vertical='ZV Project Freight'))
        db.session.commit()
        vh.cache_clear()
        managed = vh.official('Freight Forwarding')
        assert managed == 'ZV Project Freight'
        assert lead_mode.applies_to('Freight Forwarding')
        assert lead_mode.applies_to(managed)
        assert lead_mode.screen_vertical() == managed
        assert not lead_mode.applies_to('')


def test_every_options_feed_serves_the_managed_mode_vertical():
    # UAT 10 Dec: /api/dashboard/options still served the old name, so
    # the Edit form hid Mode on Project Freight leads.
    src = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), 'app.py')).read()
    assert "_lead_mode_mod().VERTICAL" not in src
    assert src.count("'mode_vertical': _lead_mode_mod().screen_vertical()") == 2
