"""CRM-MAIL-FIX-27NOV Part 9.2: account search runs on the server over
name, alias, domain and GSTIN, not over the first 500 loaded."""
import pytest

from tests.test_lead_account import (  # noqa: E402,F401
    flask_app, db, Company, _client, ADMIN, _clean)


@pytest.fixture()
def acct():
    with flask_app.app_context():
        db.create_all()
        Company.query.filter(Company.name.like('ZQ %')).delete(
            synchronize_session=False)
        c = Company(name='ZQ Sangreenrenewables', is_active=True,
                    gstin='27ZQZQZ1234Z1Z5', aliases=['ZQ Sangreen'],
                    email_domains=['sangreen-zq.example'])
        db.session.add(c)
        db.session.commit()
        yield c.id
        Company.query.filter(Company.name.like('ZQ %')).delete(
            synchronize_session=False)
        db.session.commit()


@pytest.mark.parametrize('typed', ['sangreenrenew', 'ZQZQZ1234',
                                   'sangreen-zq.example', 'zq sangreen'])
def test_any_identifier_finds_the_account(acct, typed):
    r = _client(ADMIN, 'admin').get('/api/accounts?q=' + typed).get_json()
    assert any(a['id'] == acct for a in r['accounts']), typed
