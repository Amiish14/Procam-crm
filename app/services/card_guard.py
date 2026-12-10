"""CRM-SCAN-03: no garbled card data is saved without somebody saying so.

UAT 27 Nov: of 8 real cards, 1 was clean. Saved silently were 'ERR ett
oo' as a name, 'im Hamburger Hafen' as a person, 'a' as a company on
three cards, logo text inside names ('MAR Philipp J. Boerger',
'SACO Shipping GmbH ae ne') and two email domains one letter off the
card's own website (pwi.de for pwl.de) -- mail to those bounces.

`problems(fields)` names what looks wrong, field by field. The save
refuses while there are problems unless the reviewer confirms, and the
review screen shows each one beside its field. `strip_noise` removes the
logo fragments before the reviewer sees the value.

Deliberately conservative: it flags, it does not rewrite a name.
"""
from __future__ import annotations

import re

#: Short words that are real in names and company names.
_KEEP_SHORT = {
    'dr', 'mr', 'ms', 'mrs', 'sr', 'jr', 'st', 'de', 'da', 'di', 'du',
    'la', 'le', 'van', 'von', 'der', 'den', 'al', 'el', 'bin', 'of',
    'and', 'the', 'co', 'ltd', 'llc', 'llp', 'inc', 'plc', 'pvt', 'gmbh',
    'ag', 'bv', 'nv', 'sa', 'srl', 'spa', 'oy', 'ab', 'as', 'kg', 'pte',
    'sdn', 'bhd', 'fze', 'fzco', 'wll', 'jsc', 'pt', 'cv', 'my', 'ii',
    'iii', 'iv', 'it', 'hr', 'ceo', 'cfo', 'coo', 'cto', 'gm', 'vp', 'avp',
    'md', 'om', 'ops', 'svp', 'evp', 'agm', 'dgm', 'sr.', 'dr.', 'mr.',
}
_VOWELS = set('aeiouyäöüåéèáíóúAEIOUYÄÖÜÅÉÈÁÍÓÚ')
_WORD = re.compile(r"[^\W\d_][^\W\d_'.\-]*\.?", re.UNICODE)

FIELDS = ('name', 'company', 'designation')


def _tokens(text):
    return [t for t in re.split(r'\s+', (text or '').strip()) if t]


def _is_noise(tok):
    """A fragment a logo leaves behind: 'ae', 'ne', 'c', 'fe)', 'OY eh'."""
    bare = tok.strip('.,;:()[]{}|/\\\'"-_*')
    if not bare:
        return True
    low = bare.lower()
    if low in _KEEP_SHORT:
        return False
    if len(bare) == 1:
        # An initial is a capital followed by a full stop: 'J.'
        return not (bare.isalpha() and bare.isupper() and tok.endswith('.'))
    if len(bare) == 2:
        return True
    if not any(ch in _VOWELS for ch in bare) and len(bare) <= 4:
        return True
    if not _WORD.fullmatch(bare + ('.' if tok.endswith('.') else '')):
        return True
    return False


def _titled(tok):
    bare = tok.strip('.,')
    return len(bare) > 1 and bare[0].isupper() and bare[1:].islower()


def _shout(tok):
    bare = tok.strip('.,')
    return bare.isalpha() and bare.isupper() and len(bare) >= 2


def strip_noise(text, field=None):
    """The value without logo fragments.

    Every field loses fragments at either end. A PERSON'S NAME also
    loses fragments inside it and an all-capitals word at either end
    when the rest is written as a name ('MAR Philipp J. Boerger',
    'Stephen Thanapaul A e MISSI'): logo lettering, not a name. An
    initial with its full stop ('J.') is kept.
    """
    toks = _tokens(text)
    while toks and _is_noise(toks[0]):
        toks.pop(0)
    while toks and _is_noise(toks[-1]):
        toks.pop()
    if field == 'name' and toks:
        toks = [t for t in toks if not _is_noise(t)]
        if any(_titled(t) for t in toks):
            while len(toks) > 1 and _shout(toks[0]) and toks[0].lower().strip('.') not in _KEEP_SHORT:
                toks.pop(0)
            while len(toks) > 1 and _shout(toks[-1]) and toks[-1].lower().strip('.') not in _KEEP_SHORT:
                toks.pop()
    return ' '.join(toks)


def _garbled(value, field=None):
    toks = _tokens(value)
    if not toks:
        return None
    noisy = [t for t in toks if _is_noise(t)]
    letters = sum(ch.isalpha() for ch in value)
    if letters < 3:
        return 'too short to be real'
    if len(noisy) * 2 >= len(toks):
        return 'mostly fragments, not words'
    if field == 'name':
        weak = [t for t in toks if _is_noise(t)
                or (len(t.strip('.,')) <= 3 and not _titled(t)
                    and not re.fullmatch(r'[A-Z]\.', t)
                    and t.lower().strip('.') not in _KEEP_SHORT)]
        if len(weak) * 2 >= len(toks):
            return 'does not read as a person\'s name'
        if strip_noise(value, 'name') != ' '.join(toks):
            return 'carries logo lettering or fragments'
    return None


def _domain(text):
    text = (text or '').strip().lower()
    text = re.sub(r'^https?://', '', text)
    text = text.split('/')[0]
    if text.startswith('www.'):
        text = text[4:]
    return text


def _one_or_two_apart(a, b):
    if a == b or abs(len(a) - len(b)) > 2:
        return False
    # Levenshtein, small strings only.
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
        prev = cur
    return 0 < prev[-1] <= 2


def email_problem(email, website, *, other_emails=()):
    """'pwi.de' on the email and 'pwl.de' on the website: one is misread."""
    email = (email or '').strip().lower()
    if '@' not in email:
        return None
    got = email.split('@', 1)[1]
    wants = {_domain(website)} | {e.split('@', 1)[1].lower()
                                  for e in other_emails if '@' in (e or '')}
    wants.discard('')
    for want in wants:
        if _one_or_two_apart(got, want):
            return (f'the email ends {got} but the card also shows {want}: '
                    f'one of them is misread, and mail to the wrong one bounces')
    return None


def problems(fields):
    """[{'field', 'message'}] -- empty when nothing looks wrong."""
    out = []
    for f in FIELDS:
        value = (fields.get(f) or '').strip()
        if not value:
            continue
        why = _garbled(value, f)
        if why:
            out.append({'field': f, 'message': f'{f.title()} "{value}" looks '
                                               f'misread ({why}).'})
    others = [fields.get('email2') or '']
    why = email_problem(fields.get('email'), fields.get('website'),
                        other_emails=others)
    if why:
        out.append({'field': 'email', 'message': 'Email: ' + why + '.'})
    # A field may appear twice (garbled and too short): one line each.
    seen, unique = set(), []
    for p in out:
        key = (p['field'], p['message'])
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique
