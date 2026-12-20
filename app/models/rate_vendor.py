"""The rate-sourcing vendor master (CRM-RSA-01, foundation).

The register of carriers, lines, transporters, CFS/handling agents and other
suppliers the rate-sourcing desk asks for rates. /CRM/vendors returned 404
because this did not exist; everything else the Rate Sourcing Agent does
(suggest which vendors to send an RFQ to, send one mail per vendor, read
replies back into rate lines) rests on it.

Email is the first line of contact — that is what an RFQ goes to — so it is the
field that matters and the one searched; phone is kept but secondary, revealed
only when needed (contact-data cost discipline). The CATEGORY values live in
the `vendor_category` master-data list, maintained by the desk (Sanjna owns
them), so adding a kind of vendor is a row, not a release, and no category is
named in this file's code.

Never hard-deleted: a vendor is archived with a reason and can be restored, so
an RFQ that named it still resolves.
"""
from datetime import datetime

from app import db


class RateVendor(db.Model):
    __tablename__ = 'rate_vendors'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False, index=True)

    #: First line of contact — the RFQ goes here. Searched; the one that
    #: must be right before a vendor is usable.
    email = db.Column(db.String(200), index=True)
    #: Secondary, revealed only when needed. Not required to save a vendor.
    phone = db.Column(db.String(60))

    #: `code` of a `vendor_category` master item (shipping line, air line,
    #: transporter, CFS, CHA, warehouse, charter…). The values are the desk's.
    category_code = db.Column(db.String(60), index=True)

    #: The services / modes this vendor quotes, free text for now
    #: (e.g. "Ocean FCL, LCL, breakbulk"). A controlled list can come later.
    services = db.Column(db.Text)
    #: Trade lanes / regions covered (e.g. "India–Europe, India–US East").
    lanes = db.Column(db.Text)
    country = db.Column(db.String(80))
    website = db.Column(db.String(200))

    #: Past relationship and business done with this vendor — the thing the
    #: desk wants to see before choosing whom to ask.
    relationship_notes = db.Column(db.Text)

    #: How this row entered the master (manual, imported, from an RFQ reply).
    source = db.Column(db.String(40), default='manual')

    #: Archive, never delete. A vendor an old RFQ named must still resolve.
    is_active = db.Column(db.Boolean, default=True, index=True)
    archived_at = db.Column(db.DateTime)
    archived_by = db.Column(db.String(20))
    archive_reason = db.Column(db.String(240))

    created_by = db.Column(db.String(20))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_by = db.Column(db.String(20))
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id, 'name': self.name,
            'email': self.email or '', 'phone': self.phone or '',
            'category_code': self.category_code or '',
            'services': self.services or '', 'lanes': self.lanes or '',
            'country': self.country or '', 'website': self.website or '',
            'relationship_notes': self.relationship_notes or '',
            'is_active': bool(self.is_active),
        }

    def __repr__(self):
        return f'<RateVendor {self.id} {self.name!r}>'


#: Which vendor categories a rate-sourcing line's service maps to, so the
#: screen suggests the right vendors. Keys match RateSourcingLine.service
#: (Ocean, Air, Transport, Customs, Warehouse, Heavy Lift, Rigging, Other);
#: an unmapped service suggests every active vendor rather than none.
SERVICE_TO_CATEGORIES = {
    'ocean':      ['shipping_line', 'nvocc', 'overseas_agent', 'container_line'],
    'sea':        ['shipping_line', 'nvocc', 'overseas_agent', 'container_line'],
    'air':        ['air_line', 'air_console', 'airline'],
    'transport':  ['transporter'],
    'customs':    ['cha'],
    'warehouse':  ['warehouse'],
    'heavy lift': ['breakbulk'],
    'rigging':    ['breakbulk'],
    'breakbulk':  ['breakbulk'],
}


def categories_for_service(service):
    """The vendor-category codes to suggest for a service. Empty list means
    'no category filter' — suggest every active vendor."""
    return SERVICE_TO_CATEGORIES.get((service or '').strip().lower(), [])


class RateSourcingLineVendor(db.Model):
    """Which vendors were picked to be asked for a rate on one sourcing line.

    The RFQ's own `vendor_source` was a single free-text field — one line, one
    source. The Rate Sourcing Agent asks MANY vendors per line and compares
    what comes back, so the chosen vendors live here, one row per
    (line, vendor). Rate/response fields come in a later increment; this is the
    pick.
    """
    __tablename__ = 'rate_sourcing_line_vendors'
    __table_args__ = (
        db.UniqueConstraint('rate_sourcing_line_id', 'vendor_id',
                            name='uq_rsl_vendor'),
    )

    id = db.Column(db.Integer, primary_key=True)
    rate_sourcing_line_id = db.Column(
        db.Integer, db.ForeignKey('rate_sourcing_lines.id', ondelete='CASCADE'),
        nullable=False, index=True)
    vendor_id = db.Column(
        db.Integer, db.ForeignKey('rate_vendors.id'), nullable=False,
        index=True)
    #: selected -> sent -> responded (later increments drive the rest).
    status = db.Column(db.String(16), default='selected')
    sent_at = db.Column(db.DateTime)

    #: The buy rate this vendor quoted, entered by the desk (or read from a
    #: reply in a later increment). The comparison ranks on rate_amount.
    rate_amount = db.Column(db.Numeric(15, 2))
    rate_currency = db.Column(db.String(6))
    rate_validity_until = db.Column(db.Date)
    rate_remarks = db.Column(db.Text)
    responded_at = db.Column(db.DateTime)

    #: When a matching inbound email from this vendor was detected (by the
    #: RFQ reference + the sender address), so the desk reads it and keys the
    #: rate. The CRM does not guess a rate out of free text.
    reply_received_at = db.Column(db.DateTime)
    reply_subject = db.Column(db.String(500))
    reply_from = db.Column(db.String(320))

    #: Reminders sent to a vendor who was asked but has not replied.
    follow_up_count = db.Column(db.Integer, default=0)
    last_followup_at = db.Column(db.DateTime)

    #: Why this vendor was awarded over a cheaper quote, and when — shown
    #: on the compare page and the RFQ line so the choice is auditable.
    award_reason = db.Column(db.String(400))
    awarded_at = db.Column(db.DateTime)

    #: The raw inbound email this vendor's reply was matched to, so the
    #: desk (and the rate reader) can go back to the exact message.
    reply_raw_id = db.Column(db.Integer)
    #: The reply's body text, captured at ingest so the rate reader has
    #: something to read even when the reply never became a lead (a vendor
    #: reply with no customer lead attached is not stored as a LeadRawEmail).
    reply_body = db.Column(db.Text)
    #: A read of the vendor's free-form reply into structured fields
    #: (rate, currency, all-in, surcharges, validity, transit, remarks)
    #: — a SUGGESTION the desk confirms, never auto-applied. JSON text.
    suggested_json = db.Column(db.Text)
    suggested_at = db.Column(db.DateTime)

    #: Confirmed structured surcharges on this vendor's quote, as a JSON list
    #: of {name, amount, currency}. Each converts to INR for the landed-cost
    #: all-in, so vendors in different currencies compare like-for-like.
    surcharges_json = db.Column(db.Text)

    created_by = db.Column(db.String(20))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    vendor = db.relationship('RateVendor')
