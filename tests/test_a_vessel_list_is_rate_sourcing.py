"""CRM-MAIL-FIX-27NOV Part 4.1: a carrier's vessel openings or special
offer is rate sourcing, not a customer lead; an RFQ that mentions a
sailing schedule in its body is still an enquiry."""
from tests.test_lead_intake_classifier import li, msg, ctx


def test_vessel_openings_are_rate_sourcing():
    d = li.classify(msg('BREAKBULK VESSEL OPENINGS EX CHENNAI TO DJIBOUTI '
                        '/ DURBAN / TEMA // XLLENT MARINE LINE',
                        frm='ops@xllent-marine.example'), ctx())
    assert d.klass == li.Klass.RATE_SOURCING


def test_a_special_offer_rate_is_rate_sourcing():
    d = li.classify(msg('Special offer rate Nhava Sheva - Jebel Ali',
                        frm='sales@some-nvocc.example'), ctx())
    assert d.klass == li.Klass.RATE_SOURCING


def test_an_rfq_asking_for_the_sailing_schedule_stays_an_enquiry():
    d = li.classify(msg('RFQ: 2x40HC Mundra to Hamburg',
                        body='Please quote and advise sailing schedule.',
                        frm='buyer@customer.example'), ctx())
    assert d.klass != li.Klass.RATE_SOURCING
