"""CRM-MAIL-FIX-27NOV Part 3 (UAT 9 Dec): a merged lead showed no note."""
from tests.test_lead_popup_v2 import (  # noqa: F401
    flask_app, db, _flag, _lead, _client, _clean)


def test_both_ends_of_a_merge_say_so():
    with flask_app.app_context():
        _flag('FEATURE_LEAD_POPUP_V2', True)
        keep, gone = _lead(), _lead()
        db.session.flush()
        gone.merged_into_id = keep.id
        db.session.commit()
        k, g = keep.id, gone.id
    c = _client()
    body = c.get(f'/leads/{g}/panel').get_data(as_text=True)
    assert f'merged into <a href="/leads/{k}/panel">#{k}</a>' in body
    body = c.get(f'/leads/{k}/panel').get_data(as_text=True)
    assert 'Duplicates merged into this lead' in body and f'#{g}' in body
