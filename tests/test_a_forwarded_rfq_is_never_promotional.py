"""CRM-MAIL-FIX-27NOV Part 1: real RFQs forwarded by procamadmin were
skipped as "promotional (auto-submitted: auto-generated)"."""
import pytest

from tests.test_final_13nov import flask_app, _bulk_msg, bulk_mail  # noqa: E402

FWD = {'Auto-Submitted': 'auto-generated'}
ADMIN = 'procamadmin@procamgroup.in'

LOST = [
    'FW: Must Win:: TTL-HL-IN-MTD-2026-017 : SOUTH : Transportation of '
    '2 Nos 25 MVA transformers to MRF Tyre, Chennai Plant',
    'FW: Must Win:: TTL-HL-IN-MTD-2026-016 : WEST : Transportation of '
    '1 unit of 125MVAR to TATA Power Kolshet GIS Project, Thane',
    'FW: Require rates basis Sea and Air mode - FCA Sao Paulo to '
    'Kolkata/Nhava Sheva - 2767FEO2026',
    'FW: indication request, 26 x cntrs, DAP 454 775 Pithampur, Dhar',
    'FW: Inq. Ref. No. - HPH/724843 - Kattupalli Port,IN/Haiphong,VN',
    'FW: 261125__1x 20 DV INDIA - CANADA__PROCAM',
    'FW: Pre-Survey : 129645/101074 : Ocean freight: NSA to Laem Chabang',
    'FW: SIEA IM SEA IN DOH Mesaieed Refinery - Last Lot 7X40OT & 1X40HC',
    'FW: Incoming rate required of Plates_Chhajed Steel, Mumbai to RENUKA',
]


@pytest.mark.parametrize('subject', LOST)
def test_a_forwarded_rfq_is_kept(subject):
    with flask_app.app_context():
        body = 'From: buyer@hitachienergy.com\nPlease see below.'
        msg = _bulk_msg(subject, body, sender=ADMIN, headers=FWD)
        promo, _why = bulk_mail.classify(msg, body)
        assert promo is False, subject


def test_the_forwards_own_header_decides_nothing():
    """No RFQ words at all, but forwarded by us from a customer: the
    forward's Auto-Submitted header must not make it promotional."""
    with flask_app.app_context():
        body = 'From: ravi@customer.example\nCall me tomorrow.'
        msg = _bulk_msg('FW: catch up', body, sender=ADMIN, headers=FWD)
        assert bulk_mail.classify(msg, body)[0] is False


def test_internal_ops_mail_is_not_promotional():
    with flask_app.app_context():
        body = 'From: ops@procamgroup.in\nVehicle needed tomorrow.'
        msg = _bulk_msg('FW: Vehicle requisition for job no. 261581', body,
                        sender=ADMIN, headers=FWD)
        assert bulk_mail.classify(msg, body)[0] is False


@pytest.mark.parametrize('subject', [
    'FW: Black Friday deals are here',
    'FW: Marine Insight Daily Newsletter',
    'FW: Meetup: networking evening'])
def test_a_forwarded_newsletter_is_still_promotional(subject):
    with flask_app.app_context():
        body = 'From: news@mkt.marineinsight.com\nRead today\'s stories.'
        msg = _bulk_msg(subject, body, sender=ADMIN, headers=FWD)
        promo, _why = bulk_mail.classify(msg, body)
        assert promo is True, subject


def test_a_direct_newsletter_is_unchanged():
    with flask_app.app_context():
        msg = _bulk_msg('Market update', 'Rates are firming.',
                        headers={'Auto-Submitted': 'auto-generated'})
        assert bulk_mail.classify(msg, 'Rates are firming.')[0] is True
