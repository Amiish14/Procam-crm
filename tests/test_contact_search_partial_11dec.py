"""CRM-SCAN-03 F: find a person by PART of an email or a phone,
typed in the Name box."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_contact_search_15nov import (  # noqa: E402,F401
    _account, _clean, _client, _contact, _lead, flask_app, ps)


def test_part_of_a_phone_across_a_dash_finds_the_contact():
    _contact(name='ZT Part Phone', email='pp@ztpart.example',
             mobile='98300-12345')
    for typed in ('300123', '300 1234', '+91 98300 12345', '98300-12'):
        found = ps.search(name=typed)
        assert 'ZT Part Phone' in [r['person'] for r in found['rows']], typed


def test_part_of_a_phone_finds_a_lead_pic():
    _lead(pic='ZT Part Pic', email='ppic@ztpart.example',
          phone='+91 (033) 4012-7788')
    assert ps.search(name='4012778')['total'] >= 1


def test_part_of_an_email_finds_the_contact():
    _contact(name='ZT Part Mail', email='someone.long@ztpartmail.example',
             mobile='9000011111')
    for typed in ('someone.long@', '@ztpartmail', 'ztpartmail.example'):
        found = ps.search(name=typed)
        assert [r['person'] for r in found['rows']] == ['ZT Part Mail'], typed


def test_a_plain_name_is_still_a_name():
    assert ps.query_kind('Ravi Kumar') == 'name'
    assert ps.query_kind('R.K. Singh') == 'name'
    assert ps.query_kind('ravi') == 'name'


def test_one_word_finds_the_email_domain_too():
    _contact(name='ZT Domain Person', email='dp@ztwalchandx.example',
             mobile='9000022222')
    found = ps.search(name='ztwalchandx')
    assert 'ZT Domain Person' in [r['person'] for r in found['rows']]


def test_the_owner_is_a_name_not_a_code(monkeypatch):
    from app.services import rfq_board
    monkeypatch.setattr(rfq_board, 'name_of', lambda c: 'Owner Name' if c else '')
    _contact(name='ZT Owned Person', email='op@ztowned.example',
             mobile='9000033333')
    for r in ps.search(name='ZT Owned Person')['rows']:
        assert not r['owner'] or r['owner'] == 'Owner Name'


def test_the_last_five_digits_are_a_phone_search():
    from app.services.people_search import query_kind
    assert query_kind('48203') == 'phone'
    assert query_kind('4820') == 'name'
