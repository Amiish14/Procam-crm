"""A forward the CRM had already filed says "already on lead", not an error.

    "[CRM #12982] Not turned into a lead ... Why: B_existing_lead_comm:
     already classified"  -- "Anurag is facing this error"  --- 9 Dec
"""
from tests.test_mail_visibility import (  # noqa: F401
    world, _row, SANJEEV, EmailOutbox)


def _queued(row):
    from app.services import forward_receipt
    forward_receipt.send_for(row)
    return EmailOutbox.query.filter_by(
        dedupe_key=f'forward-receipt:{row.id}').first()


def test_an_already_classified_forward_reads_as_already_on_the_lead(world):
    row = _row(forwarded_by_emp=SANJEEV, outcome='skipped',
               lead_id=world['lost'],
               reason='B_existing_lead_comm: already classified')
    sent = _queued(row)
    assert 'Already on a lead' in sent.subject
    assert 'Not turned into a lead' not in sent.subject
    assert 'already read this mail' in sent.html
    assert 'Create a lead from it' not in sent.html
    assert 'B_existing_lead_comm' not in sent.html


def test_a_real_skip_is_unchanged(world):
    row = _row(forwarded_by_emp=SANJEEV, outcome='skipped',
               reason='Top message is a reply; no enquiry found')
    sent = _queued(row)
    assert 'Not turned into a lead' in sent.subject
    assert 'Create a lead from it' in sent.html
