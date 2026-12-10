"""CRM-SCAN-03: the UAT 27 Nov cards that were saved garbled are flagged."""
from app.services import card_guard as g


def test_the_names_that_were_saved_garbled_are_flagged():
    for bad in ('ERR ett oo', 'MAR Philipp J. Boerger',
                'Stephen Thanapaul A e MISSI'):
        assert g.problems({'name': bad}), bad


def test_real_names_pass():
    for good in ('Jorn Hille', 'M. Jagannath', 'Dr. Sönke Briks',
                 'Philipp J. Boerger', 'SÖNKE BRIKS'):
        assert not g.problems({'name': good}), good


def test_logo_lettering_is_taken_off():
    assert g.strip_noise('MAR Philipp J. Boerger', 'name') == 'Philipp J. Boerger'
    assert g.strip_noise('Stephen Thanapaul A e MISSI', 'name') == 'Stephen Thanapaul'
    assert g.strip_noise('SACO Shipping GmbH ae ne', 'company') == 'SACO Shipping GmbH'
    assert g.strip_noise('Welfare Officer OY eh', 'designation') == 'Welfare Officer OY'


def test_a_one_letter_company_is_flagged():
    assert any(p['field'] == 'company' for p in g.problems({'company': 'a'}))


def test_an_email_one_letter_off_the_website_is_flagged():
    assert g.problems({'email': 'k@pwi.de', 'website': 'www.pwl.de'})
    assert g.problems({'email': 'v@gontracshipping.qa',
                       'website': 'qontracshipping.qa'})
    assert not g.problems({'email': 'k@pwl.de', 'website': 'www.pwl.de'})
