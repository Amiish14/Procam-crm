"""CRM-MAIL-FIX-27NOV Part 8: More > Change account on the lead panel did
nothing (it switched to the tab already open)."""
import os

from tests.test_lead_popup_v2 import (  # noqa: F401
    flask_app, db, _flag, _lead, _client, _clean)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _panel():
    with flask_app.app_context():
        _flag('FEATURE_LEAD_POPUP_V2', True)
        lead = _lead()
        db.session.commit()
        lid = lead.id
    return lid, _client().get(f'/leads/{lid}/panel').get_data(as_text=True)


def test_change_account_goes_to_the_picker():
    lid, body = _panel()
    assert 'onclick="lfChangeAccount()"' in body
    assert 'id="lfAcct"' in body
    assert "/account/suggest?q=" in body
    assert "/account/link'" in body
    assert "prompt('Link this lead" not in body, 'the reason is asked in the box'
    assert 'id="lfAcctWhy"' in body


def test_change_owner_opens_a_picker_on_the_panel():
    lid, body = _panel()
    assert 'onclick="lfChangeOwner()"' in body
    assert "function lfChangeOwner(){ lfPickOpen('owner'); }" in body
    assert 'reassignment_reason: why' in body
    assert "location.href = crmUrl('/app?lead=' + LEAD_ID);" not in body
    assert "lfAct('tab','summary')\">\n          Change account" not in body


def test_the_main_screen_opens_the_picker_when_asked():
    page = open(os.path.join(_ROOT, 'templates', 'app.html')).read()
    assert "q.get('then') === 'account'" in page
    assert 'laChangeAccount();' in page
