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
