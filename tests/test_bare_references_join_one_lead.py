"""CRM-MAIL-FIX-27NOV Part 3.1/3.2: reference numbers without "RFQ No."
in front are read; a portal RA number only counts on the same account."""
from tests.test_lead_intake_classifier import li


def _keys(text):
    return [k for _raw, k in li.enquiry_references(text)]


def test_an_ra_number_is_read_from_both_mails():
    assert 'RA57993' in _keys('Freight Charges RA-57993 Indo Tech')
    assert 'RA57993' in _keys('BID ALERT NOTIFICATION : RA-57993')


def test_file_and_tender_codes_are_read():
    assert 'SE2612030' in _keys('SE2612030 PROCAM // Destination New Inquiry')
    assert '2767FEO2026' in _keys('Require rates - 2767FEO2026')
    assert 'TTLHLINMTD2026017' in _keys('Must Win:: TTL-HL-IN-MTD-2026-017')


def test_a_portal_number_needs_the_same_account():
    assert li.weak_reference('RA57992')
    assert not li.weak_reference('SE2612030')


def test_ordinary_text_gives_no_reference():
    assert _keys('Please find attached our requirement for next week') == []


def test_a_revised_rfq_this_week_reaches_the_join_threshold():
    W = li.DUPLICATE_WEIGHTS
    assert (W['same_account_and_route'] + W['same_account_in_window']
            + W['same_account_route_this_week']) >= 70
