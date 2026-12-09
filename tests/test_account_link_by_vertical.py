"""CRM-MAIL-FIX-27NOV Part 10.4: a generic shared word is not a match."""
import importlib.util
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_S = importlib.util.spec_from_file_location(
    'link_script_p10', os.path.join(_ROOT, 'scripts', '2026_11_11_link_accounts.py'))


def _mod():
    from tests.test_uat01_14nov import flask_app  # noqa: F401  (app env)
    m = importlib.util.module_from_spec(_S)
    _S.loader.exec_module(m)
    return m


def test_logistics_alone_is_not_a_shared_word():
    m = _mod()
    assert not m.shares_a_real_word('Marwah-Logistics', 'PANDA LOGISTICS')
    assert not m.shares_a_real_word('ABC Shipping India Pvt Ltd',
                                    'XYZ Shipping India')


def test_a_distinctive_word_is():
    m = _mod()
    assert m.shares_a_real_word('GE Vernova T&D', 'GE VERNOVA INDIA')
    assert m.shares_a_real_word('Savas Engineering', 'SAVAS ENGINEERING CO')
