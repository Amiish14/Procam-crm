"""Match inbound emails to a rate-sourcing vendor pick (CRM-RSA-01).

When a vendor replies to a rate request, the reply keeps the RFQ reference in
its subject and comes from the vendor's own address. This matches such a reply
to the right (line, vendor) pick and flags it so the desk reads it and keys the
rate. It deliberately does NOT parse a rate out of free text — a wrong number
quoted to a customer is worse than one typed by a person.

It reads the inbound emails the CRM already captures (LeadRawEmail); it does
not touch the lead-classifier pipeline.
"""
import re
from datetime import datetime, timedelta, timezone


def ref_for_line(line):
    """The reference that goes in the rate-request subject for a line — the
    RFQ number (or its vendor CRN), which a reply will quote back."""
    rfq = None
    try:
        from app.models.rfq import RFQ
        rfq = RFQ.query.get(line.rfq_id)
    except Exception:                                      # noqa: BLE001
        rfq = None
    if rfq is not None:
        return (getattr(rfq, 'vendor_crn', None)
                or getattr(rfq, 'rfq_number', None)
                or f'RFQ-{line.rfq_id}')
    return f'RFQ-{line.rfq_id}'


def _norm(addr):
    return (addr or '').strip().lower()


def _subject_has_ref(subject, ref):
    if not subject or not ref:
        return False
    # match the ref ignoring surrounding punctuation/whitespace
    return re.search(re.escape(ref), subject, re.IGNORECASE) is not None


def scan_line(line_id, *, lookback_days=30):
    """Match recent inbound emails to this line's vendor picks. For each pick
    whose vendor address sent an email quoting the line's reference, record the
    reply (newest wins) and mark the pick 'responded'. Returns the count newly
    matched. Read-only except for the pick rows it flags."""
    from app import db
    from app.models.rfq import RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    from app.models.mailops import LeadRawEmail

    line = RateSourcingLine.query.get(line_id)
    if line is None:
        return 0
    ref = ref_for_line(line)
    picks = (RateSourcingLineVendor.query
             .filter(RateSourcingLineVendor.rate_sourcing_line_id == line_id,
                     RateSourcingLineVendor.status != 'removed').all())
    by_addr = {}
    for p in picks:
        if p.vendor and (p.vendor.email or '').strip():
            by_addr.setdefault(_norm(p.vendor.email), p)
    if not by_addr:
        return 0

    since = datetime.utcnow() - timedelta(days=lookback_days)
    candidates = (LeadRawEmail.query
                  .filter(LeadRawEmail.received_at >= since)
                  .order_by(LeadRawEmail.received_at.desc()).all())
    matched = 0
    for mail in candidates:
        p = by_addr.get(_norm(mail.from_addr))
        if p is None:
            continue
        if not _subject_has_ref(mail.subject, ref):
            continue
        # newest reply wins; skip if we already recorded one at least as new
        if (p.reply_received_at and mail.received_at
                and p.reply_received_at >= mail.received_at):
            continue
        is_new = p.reply_received_at is None
        p.reply_received_at = mail.received_at or datetime.utcnow()
        p.reply_subject = (mail.subject or '')[:500]
        p.reply_from = (mail.from_addr or '')[:320]
        p.reply_raw_id = mail.id
        # a fresh reply supersedes any earlier rate reading
        p.suggested_json = None
        p.suggested_at = None
        if p.status in ('selected', 'sent'):
            p.status = 'responded'
        if is_new:
            matched += 1
    db.session.commit()
    return matched


def capture_from_message(msg):
    """Link a just-ingested vendor reply to its rate-sourcing pick, there and
    then — so a rate reply is attached the moment it arrives, with no manual
    scan and even when it never became a lead. Matches on the RFQ reference in
    the subject AND the sender being a vendor we asked. Returns how many picks
    it updated. Never raises for the caller to worry about."""
    from app import db
    from app.models.rate_vendor import RateVendor, RateSourcingLineVendor
    from app.models.rfq import RateSourcingLine
    from app.services import lead_intake as li
    subject = (msg.get('subject') or '')
    sender = _norm(li.sender(msg) or '')
    if not sender or not subject:
        return 0
    vids = [v.id for v in db.session.query(RateVendor.id)
            .filter(db.func.lower(RateVendor.email) == sender).all()]
    if not vids:
        return 0
    picks = (RateSourcingLineVendor.query
             .filter(RateSourcingLineVendor.vendor_id.in_(vids),
                     RateSourcingLineVendor.status != 'removed').all())
    if not picks:
        return 0
    body = (li.body_text(msg) or '')
    n = 0
    for p in picks:
        line = RateSourcingLine.query.get(p.rate_sourcing_line_id)
        if line is None:
            continue
        if not _subject_has_ref(subject, ref_for_line(line)):
            continue
        # Don't re-capture the same reply on a repeat scan — that would wipe
        # a rate the desk already keyed or a suggestion already read.
        if (p.reply_received_at is not None
                and _norm(p.reply_from) == sender
                and (p.reply_subject or '') == subject[:500]):
            continue
        p.reply_received_at = datetime.utcnow()
        p.reply_subject = subject[:500]
        p.reply_from = sender[:320]
        p.reply_body = body[:8000] or None
        p.suggested_json = None
        p.suggested_at = None
        if p.status in ('selected', 'sent'):
            p.status = 'responded'
        n += 1
    if n:
        db.session.commit()
    return n


def fetch_from_mailbox(line_id=None, *, hours=120):
    """Go to the leads@ mailbox via Graph and capture vendor rate replies
    directly — independent of the webhook, so a reply the webhook skipped or
    never delivered is still recovered. Returns (captured, note). Guarded: if
    Graph is not available here (no client/key), returns (0, reason) rather
    than raising, and the caller falls back to the stored inbound."""
    try:
        from email_ingest.graph_client import GraphClient
        from email_ingest import service as mail_service
    except Exception as exc:                                   # noqa: BLE001
        return 0, 'mailbox fetch unavailable (%s)' % exc.__class__.__name__
    try:
        mailbox = mail_service.crm_inbox_email()
        if not mailbox:
            return 0, 'no mailbox configured'
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        graph = GraphClient()
        n = 0
        for msg in graph.list_messages(mailbox=mailbox, since_utc=since,
                                       top=100):
            try:
                n += capture_from_message(msg)
            except Exception:                                  # noqa: BLE001
                continue
        return n, None
    except Exception as exc:                                   # noqa: BLE001
        return 0, 'mailbox fetch failed (%s)' % exc.__class__.__name__


def diagnose(line_id, *, lookback_days=30):
    """What the scan can actually see, so '0 matched' is explainable:
    how many inbound mails are in the store, the newest one's time, how many
    came from this line's vendors, and how many quote the line's reference.
    Read-only."""
    from app.models.rfq import RateSourcingLine
    from app.models.rate_vendor import RateSourcingLineVendor
    from app.models.mailops import LeadRawEmail
    out = {'recent_total': 0, 'newest_at': None, 'from_vendor': 0,
           'with_ref': 0, 'ref': None, 'vendor_count': 0}
    line = RateSourcingLine.query.get(line_id)
    if line is None:
        return out
    ref = ref_for_line(line)
    out['ref'] = ref
    addrs = set()
    for p in (RateSourcingLineVendor.query
              .filter(RateSourcingLineVendor.rate_sourcing_line_id == line_id,
                      RateSourcingLineVendor.status != 'removed').all()):
        if p.vendor and (p.vendor.email or '').strip():
            addrs.add(_norm(p.vendor.email))
    out['vendor_count'] = len(addrs)
    since = datetime.utcnow() - timedelta(days=lookback_days)
    rows = (LeadRawEmail.query
            .filter(LeadRawEmail.received_at >= since)
            .order_by(LeadRawEmail.received_at.desc()).all())
    out['recent_total'] = len(rows)
    if rows:
        out['newest_at'] = rows[0].received_at
    for m in rows:
        if _norm(m.from_addr) in addrs:
            out['from_vendor'] += 1
        if _subject_has_ref(m.subject, ref):
            out['with_ref'] += 1
    return out
