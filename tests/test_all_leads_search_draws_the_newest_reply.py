"""CRM-MAIL-FIX-27NOV Part 9 (UAT 9 Dec): the first keystroke after a
dropdown change did not filter; an older reply drew over it."""
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_only_the_newest_list_request_draws():
    page = open(os.path.join(_ROOT, 'templates', 'app.html')).read()
    i = page.index('window.rAll = async function')
    body = page[i:i + 2500]
    assert 'var mySeq = (window._rAllSeq' in body
    assert 'if (mySeq !== window._rAllSeq) return;' in body


def test_my_leads_draws_only_the_newest_reply():
    page = open(os.path.join(_ROOT, 'templates', 'app.html')).read()
    i = page.index('async function rLeads(){')
    assert 'if(mySeq!==window._rLeadsSeq)return;' in page[i:i + 1200]


def test_lists_read_every_lead_source():
    page = open(os.path.join(_ROOT, 'templates', 'app.html')).read()
    assert "CRM.dataScope = 'all';" in page
    assert "CRM.dataScope = 'mailbox';" not in page
