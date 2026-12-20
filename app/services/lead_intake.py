"""
Lead intake classification — is this email a new enquiry, or noise?

The mailbox creates a lead per email that looks vaguely like logistics.
Employees keep leads@procamgroup.in in CC while corresponding with
customers and vendors, so replies, forwards, rate requests to shipping
lines and our own quotations all arrive there and all become leads.

This module decides what an email *is* before anything is created.

Shape
    classify(msg, ctx) -> Decision

    `msg` is the Graph message dict as the pipeline already has it.
    `ctx` is a Context of lookups the caller supplies — thread matching,
    duplicate scoring, vendor checks. Everything that touches the
    database lives behind that, so the decision tree itself is pure and
    can be tested against a dict.

Ordering is the design
    The cheap deterministic checks run before the expensive ambiguous
    ones, and the two rules that must never be overridden — a thread
    match and Account Master ownership — sit above anything scored. When
    a classification is wrong, the step that decided it is in the
    Decision, so it can be argued with.
"""
from __future__ import annotations

import re


#: Where a lead created from an inbound mail starts, unless the
#: decision says otherwise.
DEFAULT_NEW_STAGE = 'New Opportunity'


# ─── the classes ─────────────────────────────────────────────────────────
class Klass:
    NEW_LEAD      = 'A_new_lead'
    EXISTING      = 'B_existing_lead_comm'
    INTERNAL      = 'C_internal'
    DUPLICATE     = 'D_duplicate'
    REPLY         = 'E_reply'
    FORWARD       = 'F_forward_existing'
    RATE_SOURCING = 'G_rate_sourcing'
    QUOTE         = 'H_quote_submission'
    NON_BUSINESS  = 'I_non_business'
    REVIEW        = 'J_needs_review'
    #: A colleague forwarding our own offer back in, or a client's
    #: answer to one. Neither a new enquiry nor a known thread, so it
    #: matched nothing and was dropped as a reply — which is how the
    #: BrahMos offer reached the CRM as nothing at all.
    QUOTE_OR_REPLY = 'Q_quote_or_reply'

    #: The only class that creates a lead.
    CREATES_LEAD = (NEW_LEAD,)

    #: Classes that attach to an existing lead rather than standing alone.
    ATTACHES = (EXISTING, REPLY, FORWARD, DUPLICATE, RATE_SOURCING, QUOTE,
                QUOTE_OR_REPLY)

    LABELS = {
        NEW_LEAD:      'New Lead / RFQ',
        EXISTING:      'Existing Lead Communication',
        INTERNAL:      'Internal Communication',
        DUPLICATE:     'Duplicate',
        REPLY:         'Reply / Follow-up',
        FORWARD:       'Forward of Existing',
        RATE_SOURCING: 'Vendor / Rate Sourcing',
        QUOTE:         'Quote Submission',
        NON_BUSINESS:  'Non-business',
        REVIEW:        'Needs Admin Review',
        QUOTE_OR_REPLY: 'Forwarded Offer / Client Reply',
    }


#: Tags that sit in FRONT of a real subject. A mail gateway stamps
#: "[EXT]" or "EXT:" on anything from outside; a colleague relaying a
#: daily status report prefixes "DSR //". None of them is part of the
#: thread, and none of them is a reply prefix — but they occupy the
#: place one would, so every anchored `^Re:` test fails and the
#: normalised subject no longer matches the thread's.
#:
#: CRM-MAIL-2026-11-11 §3+§5: a GE Vernova reminder arrived as
#: "DSR // EXT: Re: RFQ for Sea Freight …". The `Re:` was four
#: characters too late to be seen, so the message was not a reply, the
#: thread key was a different key, and the chase became a second lead.
LEAD_TAGS = (
    'ext', 'external', 'ext mail', 'extmail', 'external email',
    'external sender', 'external mail', 'caution', 'spam',
    'suspected spam', 'bulk', 'encrypt', 'encrypted', 'secure',
    'dsr', 'daily status', 'internal',
)

#: Either bracketed — "[EXT]" — or a word with a separator after it —
#: "EXT:", "DSR //", "EXT |". The separator is required for the bare
#: form: a subject that simply starts with the word "External" is a
#: subject, not a tag, and stripping it would change what the thread
#: is called.
_LEAD_TAG = re.compile(
    r'^\s*(?:'
    r'\[\s*(?:' + '|'.join(LEAD_TAGS) + r')\s*\]'
    r'|(?:' + '|'.join(LEAD_TAGS) + r')\s*(?:::|//|:|\|)'
    r')\s*', re.I)


def strip_lead_tags(subject):
    """"DSR // EXT: Re: Sea freight" → "Re: Sea freight".

    Only the gateway and relay tags, and only from the front. The
    reply prefix is left exactly where it is, because `subject_kind`
    has to see it — removing both here is how a reply would stop
    looking like one.
    """
    s = (subject or '').strip()
    for _ in range(6):              # they stack: "[EXT] DSR // Re: …"
        trimmed = _LEAD_TAG.sub('', s)
        if trimmed == s:
            break
        s = trimmed
    return s.strip()


_REPLY_PREFIX = re.compile(
    r'^\s*(?:(?:re|aw|antw|sv|vs|res|odp)\s*(?:\[\d+\])?\s*:\s*)+', re.I)
_FWD_PREFIX = re.compile(
    r'^\s*(?:(?:fw|fwd|wg|tr|rv|enc)\s*(?:\[\d+\])?\s*:\s*)+', re.I)

#: A quotation being sent out, not an enquiry coming in.
_QUOTE_PHRASES = (
    'quotation attached', 'please find our quote', 'please find attached our quotation',
    'please find attached our quote', 'our offer', 'commercial offer',
    'quote submitted', 'proposal attached', 'find our offer',
    'as per your enquiry please find', 'we are pleased to quote',
    'our best offer', 'revised quotation', 'attached quotation',
    'quote as below', 'our quotation for',
)

#: Asking a vendor for a rate, rather than a customer asking us.
_RATE_REQUEST_PHRASES = (
    'please provide your best rate', 'please quote your best rate',
    'need trailer rate', 'please give ocean freight', 'request shipping line rate',
    'need transporter quote', 'kindly share your rate', 'share your best rate',
    'please share rates', 'requesting rates for', 'your lowest rate',
    'pls quote your best', 'need your best rate',
)

#: Words in a domain that mark a counterparty as a supplier, used only as
#: a hint — the learned vendor_domains table is the real source.
_VENDOR_DOMAIN_HINTS = (
    'shipping', 'liner', 'lines', 'maersk', 'msc', 'cma-cgm', 'hapag',
    'oocl', 'evergreen', 'cosco', 'transport', 'transporter', 'roadways',
    'carriers', 'logistics', 'freight', 'forwarder', 'cha', 'customs',
    'airlines', 'cargo', 'container', 'trailer', 'crane',
    # Carriers and global forwarders the list did not name. A coverage
    # run over a year of real mail found DHL, Hapag-Lloyd and Nippon
    # Express scoring as fresh customer enquiries, because 'hapag'
    # matched but 'hlag' — the domain they actually send from — did not.
    'hlag', 'dhl', 'kuehne', 'kuehne-nagel', 'dsv', 'panalpina',
    'expeditors', 'db-schenker', 'schenker', 'nipponexpress',
    'yusen', 'kintetsu', 'ceva', 'agility', 'geodis', 'bollore',
    'wanhai', 'yangming', 'zim', 'pilship', 'one-line', 'apl',
    'hyundai-mm', 'sealand', 'safmarine',
)


class Context:
    """Everything the tree needs to look up, supplied by the caller.

    Defaults make every lookup a miss, so the tree can be exercised
    without a database.
    """

    def __init__(self, *, internal_domains=(), find_by_thread=None,
                 find_by_subject=None, duplicate_score=None,
                 is_vendor_domain=None, has_logistics_content=None,
                 quote_reference=None, ai_opinion=None,
                 duplicate_details=None, rate_sourcing_reply=None):
        self.internal_domains = {d.lower().lstrip('@')
                                 for d in (internal_domains or ())}
        self.find_by_thread = find_by_thread or (lambda **kw: None)
        self.find_by_subject = find_by_subject or (lambda **kw: None)
        self.duplicate_score = duplicate_score or (lambda **kw: (0, None))
        # The same lookup with its reasons. A caller that supplies only
        # duplicate_score still works: its (score, lead_id) is read as a
        # breakdown with no reasons.
        self.duplicate_details = duplicate_details or (
            lambda **kw: duplicate_details_from_score(
                self.duplicate_score(**kw)))
        # A reply to one of our own rate-sourcing requests, recognised by
        # the RFQ reference in the subject and the vendor's own address.
        # Returns the RFQ's lead_id (0 = matched but no lead to attach),
        # or None for no match. Default miss keeps the tree pure.
        self.rate_sourcing_reply = rate_sourcing_reply or (
            lambda **kw: None)
        self.is_vendor_domain = is_vendor_domain or (lambda d: False)
        self.has_logistics_content = has_logistics_content or (lambda m: True)
        self.quote_reference = quote_reference or (lambda text: None)
        # Phase 4. Behind the Context like every other lookup, so the
        # tree stays pure and a model is never reached in a test that
        # did not ask for one.
        self.ai_opinion = ai_opinion


class Decision:
    """What the email is, why, and what to do about it."""

    def __init__(self, klass, *, step, reason, lead_id=None, confidence=None,
                 duplicate_score=0, needs_review=False, extra=None):
        self.klass = klass
        self.step = step                  # which rule decided
        self.reason = reason              # in words, for the audit log
        self.lead_id = lead_id            # what it attaches to
        self.confidence = confidence      # 0-100, None when deterministic
        self.duplicate_score = duplicate_score
        self.needs_review = needs_review
        self.extra = extra or {}

    @property
    def creates_lead(self):
        """Does this decision make a new lead?

        `Q_quote_or_reply` is the one class that depends on the
        lookup: a forwarded offer that matches an existing lead
        attaches to it, and one that matches nothing becomes a lead
        of its own at Quoted — because the quote has already gone to
        the customer and a CRM that does not know about it cannot
        chase it.
        """
        if self.klass in Klass.CREATES_LEAD:
            return True
        return self.klass == Klass.QUOTE_OR_REPLY and not self.lead_id

    @property
    def create_stage(self):
        """The stage a lead created from this should start at."""
        return self.extra.get('create_stage') or DEFAULT_NEW_STAGE

    @property
    def label(self):
        return Klass.LABELS.get(self.klass, self.klass)

    def to_dict(self):
        return {
            'classification': self.klass,
            'label': self.label,
            'step': self.step,
            'reason': self.reason,
            'lead_id': self.lead_id,
            'confidence': self.confidence,
            'duplicate_score': self.duplicate_score,
            'needs_review': self.needs_review,
            'creates_lead': self.creates_lead,
            **self.extra,
        }

    def __repr__(self):
        return (f'<Decision {self.klass} step={self.step} '
                f'lead={self.lead_id} conf={self.confidence}>')


# ─── small readers over the Graph message shape ──────────────────────────

def _forwarded_offer(msg, ctx, sender_is_internal, stripped, from_addr):
    """Our own offer forwarded back in, or a client's reply to one.

    Returns a Decision, or None to let the tree carry on.

    Only for an internal forwarder: a quote arriving from outside is
    somebody quoting *us*, which step 7 already handles. The match
    order is the spec's — thread, then subject with the external
    parties, then subject alone — and a miss creates the lead at
    Quoted rather than dropping it, because the customer is already
    holding a price.

    Behind FEATURE_QUOTE_REPLY_CLASS. Off, this returns None and the
    tree behaves exactly as it did.
    """
    try:
        from app.services import flags
        if not flags.on('FEATURE_QUOTE_REPLY_CLASS'):
            return None
    except Exception:
        return None
    if not sender_is_internal:
        return None

    try:
        from app.services import mail_signals
    except Exception:
        return None

    chain = _chain_addresses(msg)
    names = attachment_names(msg)
    if not mail_signals.looks_like_quote(subject=msg.get('subject') or '',
                                         body=body_text(msg),
                                         filenames=names,
                                         chain_froms=chain):
        return None

    why = mail_signals.quote_signals(subject=msg.get('subject') or '',
                                     body=body_text(msg), filenames=names,
                                     chain_froms=chain)
    outsiders = mail_signals.external_parties(chain)

    match = ctx.find_by_thread(**thread_keys(msg))
    if not match and outsiders:
        match = ctx.find_by_subject(subject=stripped,
                                    counterparties=outsiders)
    if not match:
        match = ctx.find_by_subject(subject=stripped,
                                    counterparties=[from_addr])
    if match:
        return Decision(Klass.QUOTE_OR_REPLY, step=7.5, lead_id=match,
                        extra={'quote_signals': why,
                               'external_parties': outsiders[:5]},
                        reason=f'a forwarded offer against an existing '
                               f'enquiry ({why})')

    return Decision(
        Klass.QUOTE_OR_REPLY, step=7.5,
        extra={'create_stage': 'Quoted',
               'quote_signals': why,
               'external_parties': outsiders[:5],
               'vertical': mail_signals.vertical_for(
                   subject=msg.get('subject') or '', body=body_text(msg),
                   filenames=names)},
        reason=f'a forwarded offer matching no existing lead ({why})')


def _chain_addresses(msg):
    """Every address that appears in the message or its quoted chain.

    The From, the recipients, and anything that looks like an address
    in the body — a forwarded mail carries its original headers as
    text, which is the only place the real sender survives.
    """
    found = []
    try:
        found.append(sender(msg))
        found += recipients(msg, 'toRecipients')
        found += recipients(msg, 'ccRecipients')
    except Exception:
        pass
    try:
        found += re.findall(r'[\w.+-]+@[\w-]+\.[\w.-]+', body_text(msg))
    except Exception:
        pass
    out = []
    for a in found:
        a = (a or '').strip()
        if a and a.lower() not in [x.lower() for x in out]:
            out.append(a)
    return out[:40]


def sender(msg):
    addr = ((msg.get('from') or {}).get('emailAddress') or {})
    return (addr.get('address') or '').strip().lower()


def recipients(msg, key='toRecipients'):
    out = []
    for r in (msg.get(key) or []):
        a = ((r or {}).get('emailAddress') or {}).get('address')
        if a:
            out.append(a.strip().lower())
    return out


def effective_sender(msg):
    """Who the email is really from.

    On a forward the parser has unwrapped, `from` is the Procam employee
    who relayed it and the customer is inside the body. Every judgement
    after that — is this internal, is it a vendor, is it a duplicate —
    has to be made about the customer, not the forwarder.
    """
    return (msg.get('_resolved_sender') or '').strip().lower() or sender(msg)


def domain_of(address):
    return (address or '').rsplit('@', 1)[-1].strip().lower() \
        if '@' in (address or '') else ''


def domain_and_parents(domain):
    """"mail.eu.maersk.com" → ["mail.eu.maersk.com", "eu.maersk.com",
    "maersk.com"].

    Whole labels only, which is the point: a registered maersk.com must
    cover the subdomains a company actually sends from, and must never
    cover notmaersk.com, which merely ends in the same letters. The bare
    top-level label is left off — nothing registers "com".
    """
    labels = [l for l in (domain or '').strip().lower().strip('.').split('.')
              if l]
    return ['.'.join(labels[i:]) for i in range(len(labels) - 1)]


def headers(msg):
    """RFC-822 headers as a lowercase dict.

    Graph returns internetMessageHeaders as a list of {name, value}, and
    only when it is asked for — which it was not until Phase 0.
    """
    out = {}
    for h in (msg.get('internetMessageHeaders') or []):
        name = (h or {}).get('name')
        if name:
            out[name.strip().lower()] = (h.get('value') or '').strip()
    return out


def thread_keys(msg):
    """Everything that identifies this message's conversation.

    `thread_key` is the stored, indexed form — Exchange's conversation
    id where there is one, otherwise the normalised subject and the
    sender's domain. It is what `leads.thread_key` holds, and it is
    how a reply is recognised after a mail client has stripped the
    `Re:` that the subject rules depend on. Pure string work, like
    everything else here: no lookup, no database.
    """
    hdr = headers(msg)
    refs = hdr.get('references', '')
    from app.services.lead_merge import thread_key as _key
    resolved = (msg.get('_resolved_sender') or '').strip()
    return {
        'conversation_id': (msg.get('conversationId') or '').strip() or None,
        'in_reply_to': (hdr.get('in-reply-to') or '').strip() or None,
        'references': refs or None,
        'reference_ids': re.findall(r'<[^>]+>', refs) if refs else [],
        'message_id': (msg.get('internetMessageId') or '').strip() or None,
        'thread_key': _key(
            conversation_id=(msg.get('conversationId') or '').strip(),
            subject=(msg.get('subject') or ''),
            # The customer's own address where the parser resolved a
            # forward, not the colleague who relayed it — otherwise
            # every relayed enquiry keys on the relayer's domain and
            # two unrelated forwards become one thread.
            domain=domain_of(resolved or effective_sender(msg))) or None,
    }


#: 15 characters: 2-digit state code, 10-character PAN, entity digit,
#: a literal Z, then a checksum. The shape alone matches too much —
#: order references and container numbers pass it — so the checksum is
#: verified before anything is looked up.
_GSTIN = re.compile(r'\b(\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]Z[0-9A-Z])\b')
_GSTIN_ALPHABET = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'


def valid_gstin(candidate):
    """The official checksum, so a lookalike is not looked up.

    Each character is weighted alternately 1 and 2; a doubled value is
    folded (quotient plus remainder over 36); the check character makes
    the total a multiple of 36.
    """
    g = (candidate or '').strip().upper()
    if len(g) != 15 or any(c not in _GSTIN_ALPHABET for c in g):
        return False
    total = 0
    for i, char in enumerate(g[:14]):
        value = _GSTIN_ALPHABET.index(char) * (2 if i % 2 else 1)
        total += value // 36 + value % 36
    return _GSTIN_ALPHABET[(36 - total % 36) % 36] == g[14]


def gstins(text):
    """Every valid GSTIN in the text, in order, without repeats."""
    out = []
    for hit in _GSTIN.findall((text or '').upper()):
        if valid_gstin(hit) and hit not in out:
            out.append(hit)
    return out


def strip_prefixes(subject):
    """"RE: FW: RE: Transport requirement" → "Transport requirement".

    Gateway tags are taken off in the same loop rather than before it:
    they interleave with the prefixes — "[EXT] Re: FW: [EXT] …" — and
    a single pass over the front of the string leaves the second one
    behind.
    """
    s = (subject or '').strip()
    for _ in range(6):          # people stack them
        before = s
        s = strip_lead_tags(s)
        s = _REPLY_PREFIX.sub('', s)
        s = _FWD_PREFIX.sub('', s)
        if s == before:
            break
    return s.strip()


#: Words a colleague appends to a subject to say what became of the
#: enquiry, not to start a new one. "RFQ-DLI-26-0061 Breakbulk Airoli -
#: Not Quoted" is a chase on an enquiry we already hold; matched on the
#: raw subject it looks like a different thread and parks as Internal.
_ANNOTATIONS = (
    'not quoted', 'no quote', 'quoted', 'requoted', 're-quoted',
    'regret', 'regretted', 'declined', 'rejected', 'lost', 'won',
    'closed', 'cancelled', 'canceled', 'on hold', 'hold', 'dropped',
    'submitted', 'submission', 'pending', 'awaited', 'awaiting',
    'reminder', 'gentle reminder', 'follow up', 'follow-up', 'followup',
    'urgent', 'most urgent', 'important', 'fyi', 'for your information',
    'update', 'updated', 'revised', 'revision', 'final', 'draft',
    'approved', 'confirmed', 'completed', 'done', 'status',
    'no response', 'not received', 'received', 'nq',
)

#: A trailing "— Not Quoted", "| REGRET", "(follow up)", "- status:won".
#: Anchored to the end and to a separator, so "Not Quoted Pvt Ltd" in the
#: middle of a company name is untouched.
_ANNOTATION_TAIL = re.compile(
    r'[\s]*[\-–—|:/\[\(]+\s*(?:status\s*[:=]?\s*)?'
    r'(?:' + '|'.join(re.escape(a) for a in _ANNOTATIONS) + r')'
    r'\s*[\]\)]?\s*$',
    re.IGNORECASE)

#: Below this, stripping has eaten the subject rather than an annotation.
#: "Closed" on its own is the whole subject, not a note about one.
_MIN_SUBJECT = 8


def strip_annotations(subject):
    """Drop trailing status notes a colleague appended.

    Only from the end, only after a separator, and only while enough
    subject survives to still identify a thread. Stacked notes come off
    one at a time — "RFQ 41 - Not Quoted - Closed" loses both.
    """
    s = (subject or '').strip()
    for _ in range(4):
        trimmed = _ANNOTATION_TAIL.sub('', s).strip(' -–—|:/')
        if trimmed == s:
            break
        if len(trimmed) < _MIN_SUBJECT:
            # What is left could not identify a thread on its own, so
            # the words were the subject, not a note about it.
            break
        s = trimmed
    return s.strip()


def match_subject(subject):
    """The form used to find the thread this message belongs to.

    Prefixes and appended status notes both removed. Kept separate from
    strip_prefixes(), which decides reply/forward/fresh and must see the
    subject as it was written.
    """
    return strip_annotations(strip_prefixes(subject))


def subject_kind(subject):
    """'reply' | 'forward' | 'fresh' — from the prefix alone.

    The gateway tags come off first. With them in place a reminder
    stamped "DSR // EXT: Re: …" read as a fresh enquiry, which is
    how one thread became two leads (CRM-MAIL-2026-11-11 §3+§5).
    """
    s = strip_lead_tags((subject or '').strip())
    if _REPLY_PREFIX.match(s):
        return 'reply'
    if _FWD_PREFIX.match(s):
        return 'forward'
    return 'fresh'


def body_text(msg):
    body = msg.get('body') or {}
    return (body.get('content') or msg.get('bodyPreview') or '')


def attachment_names(msg):
    return [((a or {}).get('name') or '') for a in (msg.get('attachments') or [])]


def searchable_text(msg):
    """Subject, body and attachment filenames together.

    A body of "Please find attached" with RFQ_Heavy_Transport.xlsx beside
    it is an RFQ; scanning only the prose would miss every enquiry sent
    the way most enquiries are actually sent.
    """
    # Filename separators become spaces: "RFQ_Heavy_Transport.xlsx" has no
    # word boundary after RFQ, so \brfq\b would never match it.
    files = ' '.join(re.sub(r'[_\-.]+', ' ', n) for n in attachment_names(msg))
    # §20 — the requirement is often inside the attachment, not the body.
    # Supplied by the caller because reading a file is I/O and this
    # module stays pure; absent, the filenames still carry some signal.
    inside = msg.get('_attachment_text') or ''
    return '\n'.join(filter(None, [
        msg.get('subject') or '',
        body_text(msg),
        files,
        inside[:20000],
    ]))


def _contains_any(text, phrases):
    low = (text or '').lower()
    for p in phrases:
        if p in low:
            return p
    return None


def looks_like_a_quotation(msg, ctx):
    """Us sending a price out, rather than a customer asking for one."""
    text = searchable_text(msg)
    phrase = _contains_any(text, _QUOTE_PHRASES)
    if phrase:
        return phrase
    ref = ctx.quote_reference(text)
    if ref:
        return f'quote reference {ref}'
    for att in (msg.get('attachments') or []):
        name = ((att or {}).get('name') or '').lower()
        if 'quot' in name or 'offer' in name:
            return f'attachment {name}'
    return None


#: A carrier, NVOCC or broker offering us space or rates.
_VENDOR_OFFER_PHRASES = (
    'vessel opening', 'vessel openings', 'vessel position', 'position list',
    'open position', 'tonnage list', 'tonnage open', 'ship open',
    'special offer rate', 'special rate offer', 'rates for your reference',
    'rate for your reference', 'tariff circular', 'rate circular',
    'sailing schedule', 'space available', 'spot rates for',
    'gri notice', 'surcharge notice', 'bunker surcharge',
)


_VENDOR_OFFER_STRONG = ('vessel opening', 'vessel openings', 'position list',
                        'tonnage list', 'tonnage open')


def looks_like_a_vendor_offer(msg):
    """The phrase that makes this a supplier's offer, or None."""
    # The subject decides on any of these. The body only on the ones a
    # customer would never write -- "please advise sailing schedule" in
    # an RFQ body must stay an enquiry.
    subject = (msg.get('subject') or '')
    return (_contains_any(subject, _VENDOR_OFFER_PHRASES)
            or _contains_any(body_text(msg)[:1500], _VENDOR_OFFER_STRONG))


def looks_like_a_rate_request(msg):
    return _contains_any(searchable_text(msg), _RATE_REQUEST_PHRASES)


def vendor_domain_hint(domain):
    """A weak signal only. Plenty of real customers are logistics firms,
    so this never decides on its own — it raises the question."""
    d = (domain or '').lower()
    return any(h in d for h in _VENDOR_DOMAIN_HINTS)


# ─── the tree ────────────────────────────────────────────────────────────
def classify(msg, ctx=None):
    """Decide what this email is. Never raises."""
    ctx = ctx or Context()
    subject = (msg.get('subject') or '').strip()
    resolved = bool(msg.get('_forward_resolved'))
    from_addr = effective_sender(msg)
    from_domain = domain_of(from_addr)
    keys = thread_keys(msg)
    kind = subject_kind(subject)
    stripped = match_subject(subject)
    to_all = recipients(msg, 'toRecipients')
    cc_all = recipients(msg, 'ccRecipients')

    # A resolved forward is the customer's mail, relayed. Judging it by
    # the relayer's address makes every forwarded RFQ look internal.
    sender_is_internal = (from_domain in ctx.internal_domains
                          and not resolved)

    # ── 3. thread match — deterministic, final, outranks everything ──
    hit = ctx.find_by_thread(
        conversation_id=keys['conversation_id'],
        in_reply_to=keys['in_reply_to'],
        reference_ids=keys['reference_ids'],
        thread_key=keys.get('thread_key'))
    if hit:
        klass = (Klass.FORWARD if kind == 'forward'
                 else Klass.REPLY if kind == 'reply'
                 else Klass.EXISTING)
        return Decision(klass, step=3, lead_id=hit,
                        reason='thread matches an existing lead')

    # ── 3b. a vendor's reply to our own rate-sourcing request ──
    # Recognised by the RFQ reference we put in the request subject plus
    # the vendor's own address. A carrier replying with a rate must never
    # become a customer lead, whether or not its domain is registered in
    # the Vendor Master. The desk reads the reply and keys the rate.
    rs_lead = ctx.rate_sourcing_reply(subject=subject, from_addr=from_addr)
    if rs_lead is not None:
        return Decision(Klass.RATE_SOURCING, step=3,
                        lead_id=(rs_lead or None),
                        reason='reply to a rate-sourcing request '
                               '(RFQ ref + vendor address)')

    # ── 4. our own people ──
    if sender_is_internal:
        quote = looks_like_a_quotation(msg, ctx)
        if quote:
            match = ctx.find_by_subject(subject=stripped,
                                        counterparties=to_all + cc_all)
            if match:
                return Decision(Klass.QUOTE, step=4, lead_id=match,
                                reason=f'quotation sent out ({quote})',
                                extra={'quote_evidence': quote})
            # Our own offer, and no lead to attach it to. This used to
            # return a QUOTE decision with lead_id=None — a class that
            # attaches to nothing and creates nothing, so the message
            # produced no lead, no note and no row. That is exactly
            # what happened to the BrahMos offer on 23 September.
            forwarded = _forwarded_offer(msg, ctx, sender_is_internal,
                                         stripped, from_addr)
            if forwarded is not None:
                return forwarded
            return Decision(Klass.QUOTE, step=4, lead_id=None,
                            reason=f'quotation sent out ({quote})',
                            needs_review=True,
                            extra={'quote_evidence': quote})

        if looks_like_a_rate_request(msg):
            match = ctx.find_by_subject(subject=stripped,
                                        counterparties=to_all + cc_all)
            return Decision(Klass.RATE_SOURCING, step=4, lead_id=match,
                            reason='rate request sent to a supplier')

        match = ctx.find_by_subject(subject=stripped,
                                    counterparties=to_all + cc_all)
        if match:
            return Decision(Klass.EXISTING, step=4, lead_id=match,
                            reason='our own correspondence on a known enquiry')
        return Decision(
            Klass.INTERNAL, step=4,
            reason='sent by a Procam address with the mailbox only copied in')

    # ── 5. reply / forward prefix with no thread header ──
    # A forward the parser unwrapped to an external sender is skipped
    # here: the FW: is how the mail reached us, not evidence of a thread
    # we already hold. Treating it as one sent 327 of 501 real messages
    # to Admin Review — every client RFQ an employee had relayed in.
    if kind in ('reply', 'forward') and not (resolved and kind == 'forward'):
        match = ctx.find_by_subject(
            subject=stripped, counterparties=[from_addr] + to_all + cc_all)
        if match:
            return Decision(
                Klass.REPLY if kind == 'reply' else Klass.FORWARD,
                step=5, lead_id=match,
                reason=f'{kind} matched on subject and counterparty')
        # No match. It is either a new enquiry inside a forward, or a
        # thread we never captured. A person can tell in seconds; a rule
        # cannot, and guessing wrong either loses an RFQ or invents one.
        return Decision(
            Klass.REVIEW, step=5, needs_review=True,
            reason=f'{kind} with no matching lead — could be a new enquiry')

    # ── 6. vendor ──
    if ctx.is_vendor_domain(from_domain):
        match = ctx.find_by_subject(subject=stripped,
                                    counterparties=to_all + cc_all)
        return Decision(Klass.RATE_SOURCING, step=6, lead_id=match,
                        reason=f'{from_domain} is a known supplier')

    # ── 6b. a carrier's or broker's own offer ──
    # CRM-MAIL-FIX-27NOV Part 4.1: "BREAKBULK VESSEL OPENINGS EX
    # CHENNAI ... // XLLENT MARINE LINE" became a customer lead. A
    # vessel list, a position list, a tariff circular or a "special
    # offer rate" is a supplier offering us space -- rate sourcing,
    # whoever sends it, and never a customer enquiry.
    offer = looks_like_a_vendor_offer(msg)
    if offer:
        match = ctx.find_by_subject(subject=stripped,
                                    counterparties=[from_addr])
        return Decision(Klass.RATE_SOURCING, step=6, lead_id=match,
                        reason=f'a supplier offer ({offer}), not an enquiry')

    # ── 7. an inbound quotation (an agent quoting us) ──
    quote = looks_like_a_quotation(msg, ctx)
    if quote:
        match = ctx.find_by_subject(subject=stripped,
                                    counterparties=[from_addr])
        if match:
            return Decision(Klass.QUOTE, step=7, lead_id=match,
                            reason=f'quotation against a known enquiry ({quote})')

    # ── 7.5 a forwarded Procam offer, or a client answering one ──
    # Before the non-business rule, deliberately. The BrahMos mail
    # failed every test above it — the top message was the client's
    # two-word "Will revert asap", and our own offer was further down
    # the chain where nothing looked. It then fell to step 8 and was
    # dropped. A quote that has gone to a customer is the most
    # business a message can contain.
    forwarded = _forwarded_offer(msg, ctx, sender_is_internal, stripped,
                                 from_addr)
    if forwarded is not None:
        return forwarded

    # ── 8. is it logistics at all ──
    if not ctx.has_logistics_content(msg):
        return Decision(Klass.NON_BUSINESS, step=8,
                        reason='no cargo, RFQ, route or contact signal')

    # ── 9. duplicate ──
    dup = ctx.duplicate_details(msg=msg, subject=stripped,
                                from_addr=from_addr) or {}
    score, dup_of = int(dup.get('score') or 0), dup.get('lead_id')
    # Why the score is what it is, kept with the decision so the review
    # screen can show it. Only when something fired: an empty breakdown
    # on every new lead would be noise in the training set.
    dup_extra = ({'duplicate': duplicate_details(
        score, dup_of, dup.get('reasons'))} if score else {})
    if score >= 70:
        return Decision(Klass.DUPLICATE, step=9, lead_id=dup_of,
                        duplicate_score=score, extra=dict(dup_extra),
                        reason=f'duplicate of an existing enquiry ({score}%)')
    if score >= 31:
        return Decision(Klass.REVIEW, step=9, lead_id=dup_of,
                        duplicate_score=score, needs_review=True,
                        extra=dict(dup_extra),
                        reason=f'may duplicate an existing enquiry ({score}%)')

    # ── 10. confidence ──
    confidence = lead_confidence(msg, ctx,
                                 sender_is_internal=sender_is_internal,
                                 kind=kind, from_domain=from_domain)
    if confidence < 25:
        # Not a borderline call. A newsletter scoring 2 or 12 does not
        # need a person to look at it — and it is parked, not deleted,
        # so a mistake here is recoverable.
        return Decision(Klass.NON_BUSINESS, step=10, confidence=confidence,
                        duplicate_score=score, extra=dict(dup_extra),
                        reason=f'no sign of an enquiry ({confidence}%)')
    if confidence < 50:
        decided = Decision(Klass.REVIEW, step=10, confidence=confidence,
                           duplicate_score=score, needs_review=True,
                           extra=dict(dup_extra),
                           reason=f'low confidence ({confidence}%)')
    elif not has_substance(msg):
        # An email with nothing in it has told us nothing. The subject
        # can clear the bar on vocabulary alone: "Procam Group — India's
        # Integrated Logistics & Heavy-Lift Project Cargo Specialist"
        # scored 62 with an empty body — our own tagline, forwarded back
        # to us — and created a lead. There is no enquiry to be
        # confident about, so a person looks.
        decided = Decision(Klass.REVIEW, step=10, confidence=confidence,
                           duplicate_score=score, needs_review=True,
                           extra=dict(dup_extra),
                           reason=f'nothing in the message to judge — '
                                  f'{confidence}% came from the subject '
                                  f'line alone')
    else:
        decided = Decision(Klass.NEW_LEAD, step=10, confidence=confidence,
                           duplicate_score=score, extra=dict(dup_extra),
                           needs_review=confidence < 80,
                           reason=f'new enquiry ({confidence}% confidence)')

    # Phase 4 — a second opinion, and only here. Everything above this
    # point is a fact: a thread match, a Procam sender, a known supplier.
    # A model has nothing to add to those and could only make them
    # wrong. It is reached last, on the uncertain band alone, and the
    # rule's own answer is kept beside whatever it says.
    if ctx.ai_opinion is not None:
        try:
            decided = ctx.ai_opinion(msg, decided) or decided
        except Exception:
            pass                    # the rule already has an answer
    return decided


# ─── confidence ──────────────────────────────────────────────────────────
def has_substance(msg):
    """Whether there is anything here to judge.

    Deliberately generous: "Pls quote" is nine characters and is a real
    enquiry, so anything at all in the body counts, and so does an
    attachment — most enquiries arrive as "please find attached". What
    this rejects is the genuinely empty message, where every point of
    the score came from words in the subject.
    """
    if (body_text(msg) or '').strip():
        return True
    if msg.get('hasAttachments') or attachment_names(msg):
        return True
    return bool((msg.get('_attachment_text') or '').strip())


#: The words the scorer treats as evidence of an enquiry, extracted so
#: a correction can be learned from later. Kept in step with the
#: patterns in confidence_parts() — these are the same vocabulary, named.
_KEYWORD_PATTERNS = (
    ('rfq', r'\brfq\b'), ('rfp', r'\brfp\b'), ('rfi', r'\brfi\b'),
    ('tender', r'\btender\b'), ('quotation', r'\bquotation\b'),
    ('quote', r'\bquote\b'), ('enquiry', r'\b(enquiry|inquiry)\b'),
    ('cargo', r'\bcargo\b'), ('consignment', r'\bconsignment\b'),
    ('shipment', r'\bshipment\b'), ('container', r'\bcontainers?\b'),
    ('freight', r'\bfreight\b'), ('odc', r'\bodc\b'),
    ('breakbulk', r'\bbreak[\s-]?bulk\b'), ('trailer', r'\btrailers?\b'),
    ('vessel', r'\bvessel\b'), ('transport', r'\btransport(ation)?\b'),
    ('logistics', r'\blogistics\b'), ('clearance', r'\bclearance\b'),
    ('warehouse', r'\bwarehous\w*'), ('charter', r'\bcharter\w*'),
    ('rigging', r'\brigging\b'), ('axle', r'\baxles?\b'),
    ('heavy lift', r'\bheavy[\s-]?lift\b'), ('tonnes', r'\b(tonnes?|mts?)\b'),
)


def keywords(msg):
    """The enquiry vocabulary actually present in this message.

    Stored with every classification so the learning engine can ask
    which words keep appearing in mail that people correct — the
    "extracted keywords" the training dataset is meant to carry.
    """
    low = searchable_text(msg).lower()
    return [name for name, rx in _KEYWORD_PATTERNS if re.search(rx, low)]


def confidence_parts(msg, ctx=None, *, sender_is_internal=False,
                     kind='fresh', from_domain=''):
    """The score broken into named contributions.

    Returned rather than just summed so a threshold can be argued with:
    "this RFQ scored 45" is not actionable, "it scored 45 because a
    forward costs 10 and the body matched a quote phrase for 30" is.
    """
    ctx = ctx or Context()
    text = searchable_text(msg)
    low = text.lower()
    parts = [('base', 40)]

    if re.search(r'\b(rfq|rfp|rfi|tender|quotation|quote|enquiry|inquiry)\b', low):
        parts.append(('asks for a price', 25))
    if re.search(r'\b(cargo|consignment|shipment|container|freight|cbm|'
                 r'tonnes?|mts?|odc|breakbulk|trailer|vessel|awb|bl|'
                 r'transport|transportation|logistics|haulage|movement|'
                 r'clearance|warehous\w*|charter|rigging|axle)\b', low):
        parts.append(('logistics vocabulary', 15))
    if re.search(r'\b(from|ex|origin)\b.{0,40}\b(to|destination)\b', low) \
            or re.search(r'\b\w+\s*(?:–|-|→|to)\s*\w+\s*(?:port|icd|cfs)\b', low):
        parts.append(('a route', 10))
    if re.search(r'(\+?\d[\d\s\-()]{8,})', text):
        parts.append(('a phone number', 5))
    if msg.get('hasAttachments') or attachment_names(msg):
        parts.append(('an attachment', 5))
    if re.search(r'\b(rfq|enquiry|tender|quotation)[\s_\-/]*(no|number|ref|#)?'
                 r'[\s_\-/:]*[a-z0-9][a-z0-9\-/]{3,}', low):
        parts.append(('an enquiry reference', 10))

    if kind == 'reply':
        parts.append(('a reply', -30))
    elif kind == 'forward':
        # A forward is how most client mail reaches this mailbox, so it
        # is barely evidence against a new enquiry at all.
        parts.append(('a forward', -3))
    if sender_is_internal:
        parts.append(('sent by us', -25))
    if ctx.is_vendor_domain(from_domain) or vendor_domain_hint(from_domain):
        parts.append(('a supplier domain', -15))
    # Direction decides what these phrases mean. "our best offer" from
    # us is a quotation going out; from a customer it is them asking us
    # to quote, which is the definition of an enquiry. Penalising both
    # cost real RFQs 30 points each — "FOB Laem Chabang to ICD Dadri"
    # scored 27 on a body that was asking us for a price.
    if sender_is_internal:
        quote_phrase = _contains_any(text, _QUOTE_PHRASES)
        if quote_phrase:
            parts.append((f'we are quoting ({quote_phrase!r})', -30))
        rate_phrase = _contains_any(text, _RATE_REQUEST_PHRASES)
        if rate_phrase:
            parts.append((f'we are asking a supplier ({rate_phrase!r})', -20))
    else:
        # A customer using this wording is asking for a price.
        if _contains_any(text, _RATE_REQUEST_PHRASES):
            parts.append(('the customer is asking us to quote', +10))
    if re.search(r'\b(unsubscribe|newsletter|webinar|no longer wish)\b', low):
        parts.append(('newsletter wording', -40))

    return parts


def lead_confidence(msg, ctx=None, *, sender_is_internal=False, kind='fresh',
                    from_domain=''):
    """0-100. Extends the parser's score with the signals it cannot see.

    The parser's score at parser.py:940 only ever goes up, which is why a
    well-written reply from a real customer scores highly and becomes a
    lead. These weights can subtract.
    """
    total = sum(v for _name, v in confidence_parts(
        msg, ctx, sender_is_internal=sender_is_internal, kind=kind,
        from_domain=from_domain))
    return max(0, min(100, total))


# ─── duplicate scoring ───────────────────────────────────────────────────
#: Weights are configuration, not code — §06 of the design. Published here
#: so they can be tuned against the labelled sample rather than guessed at
#: twice.
DUPLICATE_WEIGHTS = {
    'same_thread': 100,
    'same_reference': 70,
    'same_sender_and_subject': 55,
    'same_account_and_route': 35,
    # Part 3.3: the same customer re-sending the same route within a
    # week is a revision of that RFQ (Truck -> LPT), not a new one.
    # With the two account signals this reaches the join threshold.
    'same_account_route_this_week': 15,
    'same_attachment_name': 30,
    'same_account_in_window': 20,
    'same_cargo': 15,
}


def duplicate_details_from_score(pair):
    """A plain (score, lead_id) lookup read as a breakdown."""
    score, lead_id = (tuple(pair or ()) + (0, None))[:2]
    return duplicate_details(score, lead_id)


def score_duplicate(signals):
    """Sum the weights of the signals that fired, capped at 100."""
    total = sum(DUPLICATE_WEIGHTS.get(k, 0)
                for k, fired in (signals or {}).items() if fired)
    return min(100, total)


def duplicate_details(score=0, lead_id=None, reasons=None):
    """The shape every duplicate lookup answers in.

    `reasons` is [{signal, weight, detail}], strongest first — what fired
    against the best-matching lead, in words, so the review screen can
    say why a message was held as a duplicate instead of just how much.
    """
    return {'score': int(score or 0), 'lead_id': lead_id,
            'reasons': list(reasons or [])}


# ─── duplicate evidence, read out of text ────────────────────────────────
# Pure helpers for the duplicate signals in lead_intake_db. Kept here,
# beside the weights, so each definition of "the same" can be tested
# against a string and argued with in one place.

#: An enquiry reference is a number a customer or a tender portal gave the
#: requirement: "RFQ No. NTPC/2026/1234", "Tender ref: MEC-TN-0098",
#: "RFQ-DLI-26-0061". The word before it is required, and so is a digit
#: in it — "RFQ from Mumbai" and "enquiry regarding" name no reference,
#: which is why confidence_parts' looser pattern, fine for scoring the
#: presence of one, cannot be reused to say which one.
_REFERENCE_RE = re.compile(
    r'\b(?:rfq|rfp|rfi|tender|enquiry|inquiry|nit|ref(?:erence)?)\b'
    r'(?:[\s.:#\-_/]*(?:no|nos|number|num|ref|id)\b)?'
    r'(?:[\s.:#\-_/]*(?:no|number)\b)?'
    r'[\s.:#\-_/]*'
    # The digit is required inside the pattern, not only checked after:
    # otherwise "Enquiry\nTender No. 123" spends the word "Tender" as the
    # enquiry's reference and the real one is never reached.
    r'(?=[a-z0-9\-/_.]*\d)'
    r'([a-z0-9](?:[a-z0-9]|[\-/_.](?=[a-z0-9])){3,40})',
    re.IGNORECASE)
_DATE_LIKE = re.compile(r'^\d{1,4}[\-/._]\d{1,2}[\-/._]\d{1,4}$')


#: References that carry no "RFQ No." in front of them (Part 3.1): a
#: reverse-auction number, a forwarder's file number, a project tender
#: code. Each was seen splitting one enquiry into two leads.
_BARE_REFERENCES = (
    re.compile(r'\b((?:RA|RFX|BID|AUC)[\s\-_#:]*\d{4,})\b', re.I),
    re.compile(r'\b([A-Z]{2}\d{7})\b'),                    # SE2612030
    re.compile(r'\b(\d{4}[A-Z]{3}\d{4})\b'),               # 2767FEO2026
    re.compile(r'\b([A-Z]{2,4}(?:-[A-Z]{2,4}){2,4}-\d{4}-\d{2,4})\b'),
)


def enquiry_references(text):
    """[(as written, comparison key)] for every enquiry reference.

    The key is upper case with separators removed, so "NTPC/2026/1234"
    and "ntpc-2026-1234" are one reference. Refused: anything without a
    digit, a bare year ("RFQ 2026"), and a date ("RFQ 12.09.2026") —
    each would make unrelated enquiries look identical.
    """
    out, seen = [], set()
    for m in _REFERENCE_RE.finditer(text or ''):
        raw = m.group(1).strip('.-/_')
        key = re.sub(r'[^A-Z0-9]', '', raw.upper())
        if len(key) < 4 or not re.search(r'\d', key):
            continue
        if re.fullmatch(r'(19|20)\d\d', key) or _DATE_LIKE.match(raw):
            continue
        if key not in seen:
            seen.add(key)
            out.append((raw.upper(), key))
    for pattern in _BARE_REFERENCES:
        for m in pattern.finditer(text or ''):
            raw = m.group(1).strip()
            key = re.sub(r'[^A-Z0-9]', '', raw.upper())
            if key and key not in seen and any(c.isdigit() for c in key):
                seen.add(key)
                out.append((raw.upper(), key))
    return out


def weak_reference(key):
    """A short or all-digit reference ("0061", "RFQ 4471") is only
    evidence within one account: two customers can both be on RFQ 4471,
    but they cannot both be on NTPC/2026/1234.

    A portal event number (RA-57992, RFX-..., BID-...) is weak too:
    CRM-MAIL-FIX-27NOV Part 3.2 -- Indo Tech's RA-57992 bid alert was
    attached to a BHEL lead. A portal number only joins a lead on the
    same account."""
    k = key or ''
    return (len(k) < 6 or k.isdigit()
            or bool(re.fullmatch(r'(?:RA|RFX|RFQ|BID|AUC)\d+', k)))


#: Words that make a filename say nothing about which enquiry it belongs
#: to. Inline images and signature logos arrive on every email a company
#: sends, and "RFQ.xlsx" arrives on every enquiry a customer sends, so
#: matching on them would call a customer's second enquiry a duplicate
#: of their first.
_GENERIC_FILE_WORDS = frozenset((
    'image', 'img', 'outlook', 'logo', 'banner', 'signature', 'sig', 'icon',
    'facebook', 'linkedin', 'twitter', 'instagram', 'youtube', 'whatsapp',
    'attachment', 'attachments', 'untitled', 'document', 'doc', 'docx',
    'file', 'scan', 'scanned', 'photo', 'picture', 'pic', 'screenshot',
    'rfq', 'rfp', 'rfi', 'enquiry', 'inquiry', 'quote', 'quotation',
    'request', 'requirement', 'details', 'detail', 'new', 'copy', 'final',
    'revised', 'mail', 'email', 'print', 'page', 'noname', 'part', 'pdf',
    'xls', 'xlsx', 'jpg', 'jpeg', 'png', 'gif', 'the', 'and', 'for', 'our',
))
#: Signed-mail and calendar parts carry no enquiry at all.
_IGNORED_FILE_EXTENSIONS = frozenset(('p7s', 'p7m', 'dat', 'ics', 'vcf'))


def meaningful_attachment(name):
    """The filename, normalised, when it could identify an enquiry;
    otherwise None.

    A name counts when, after removing its extension, digits and the
    generic words above, a word of three or more letters is left:
    "Transformer_Hazira_Dahej.xlsx" counts; "image001.png",
    "Outlook-2kx0w3dg.png", "Scan_20260901.pdf" and "RFQ.xlsx" do not.
    """
    n = re.sub(r'\s+', ' ', str(name or '').strip().lower())
    if not n:
        return None
    stem, dot, ext = n.rpartition('.')
    if not dot:
        stem, ext = n, ''
    if ext in _IGNORED_FILE_EXTENSIONS:
        return None
    words = [w for w in re.findall(r'[a-z]+', stem)
             if len(w) >= 3 and w not in _GENERIC_FILE_WORDS]
    return n if words else None


_WEIGHT_RE = re.compile(
    r'(\d+(?:[.,]\d+)?)\s*(metric\s+tons?|mts?|tonnes?|tons?|kgs?|'
    r'kilograms?)\b', re.IGNORECASE)


def cargo_weights(text):
    """Every stated weight, in tonnes, rounded to the kilogram."""
    out = set()
    for num, unit in _WEIGHT_RE.findall(text or ''):
        try:
            value = float(num.replace(',', '.') if num.count(',') == 1
                          and len(num.split(',')[1]) != 3
                          else num.replace(',', ''))
        except ValueError:
            continue
        if unit.lower().startswith(('kg', 'kilogram')):
            value /= 1000.0
        if value > 0:
            out.add(round(value, 3))
    return out


#: Words in a cargo description that say how it moves or how much of it
#: there is rather than what it is. "Heavy project cargo" describes half
#: the mailbox; "reactor" or "transformer" describes one enquiry.
_GENERIC_CARGO_WORDS = frozenset((
    'cargo', 'cargoes', 'goods', 'general', 'material', 'materials',
    'equipment', 'equipments', 'item', 'items', 'heavy', 'light', 'project',
    'consignment', 'consignments', 'shipment', 'shipments', 'load', 'loads',
    'package', 'packages', 'packing', 'unit', 'units', 'piece', 'pieces',
    'various', 'misc', 'miscellaneous', 'other', 'others', 'over',
    'dimensional', 'overdimensional', 'container', 'containers', 'transport',
    'movement', 'lift', 'with', 'from', 'each', 'total', 'approx', 'nos',
    'numbers', 'size', 'weight', 'tons', 'tonnes', 'metric', 'break', 'bulk',
    'breakbulk', 'dry', 'loose', 'standard', 'normal',
))


def distinctive_cargo_words(description):
    """The words in a cargo description that name the cargo itself."""
    return sorted({w for w in re.findall(r'[a-z]+', (description or '').lower())
                   if len(w) >= 4 and w not in _GENERIC_CARGO_WORDS})


def mentions_all(text, words):
    """Every word present as a whole word, a plural 's' allowed."""
    low = (text or '').lower()
    return bool(words) and all(
        re.search(r'\b' + re.escape(w) + r'(?:s|es)?\b', low) for w in words)


_PLACE_ALIASES = {
    'bengaluru': 'bangalore', 'bombay': 'mumbai', 'new delhi': 'delhi',
    'vizag': 'visakhapatnam', 'madras': 'chennai', 'calcutta': 'kolkata',
    'baroda': 'vadodara', 'nhava sheva': 'jnpt', 'navi mumbai': 'mumbai',
}
_PLACE_NOISE = frozenset(('port', 'icd', 'cfs', 'city', 'dist', 'district',
                          'plant', 'site', 'works', 'india'))


def place_key(value):
    """"Vadodara, Gujarat", "vadodara" and "Vadodara plant" → "vadodara".

    The city before the first comma, lower case, without the words that
    name a facility rather than a place. Good enough to say two routes
    are the same; not a gazetteer.
    """
    v = str(value or '').split(',')[0].lower()
    words = [w for w in re.findall(r'[a-z]+', v) if w not in _PLACE_NOISE]
    v = ' '.join(words)
    return _PLACE_ALIASES.get(v, v)
