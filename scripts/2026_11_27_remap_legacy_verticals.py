"""Open leads on a vertical nobody manages: put them on the managed one.

CRM-MAIL-FIX-27NOV Part 6.3. Mail intake wrote the classifier's words
(Heavy Cargo, Project Logistics, Air Freight, Sea Freight,
Transportation, General Transport, Customs, Freight Forwarding, Other)
onto leads, and the All Leads vertical filter and the heads' views read
only the managed verticals -- so these leads were in nobody's view.

The map is NOT written here. It is the alias table on Admin > Vertical
heads (the same one auto-assign reads), so what this script does and
what intake does from now on cannot disagree:

    .venv/bin/python scripts/2026_11_27_remap_legacy_verticals.py --check
    .venv/bin/python scripts/2026_11_27_remap_legacy_verticals.py --apply --actor <EMP>
    .venv/bin/python scripts/2026_11_27_remap_legacy_verticals.py --undo --batch VREMAP-<stamp> --apply --actor <EMP>

--check prints old -> new with counts, and every value the alias
table does not map yet (those become blank for the head to set). Add
the missing aliases on the admin screen first, then re-run --check.
Open leads only; closed leads keep their history. Audit row per lead,
undo CSV first, nothing deleted.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import Counter
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

from app import Lead, STAGES_TERMINAL, app, db              # noqa: E402

UNDO_DIR = os.path.expanduser('~/undo')


def plan(include_closed=False):
    """[(lead, old, new)] for leads whose vertical changes (open only
    unless include_closed: UAT 9 Dec found Lost/Won leads still on the
    old names in filters)."""
    from app.services import vertical_heads as vh
    vh.cache_clear()
    heads, _ = vh._load()
    out = []
    q = Lead.query.filter(Lead.procam_vertical.isnot(None),
                          Lead.procam_vertical != '')
    for lead in q.order_by(Lead.id.asc()).all():
        if not include_closed and ((lead.stage or '') in STAGES_TERMINAL
                                   or getattr(lead, 'is_archived', False)):
            continue
        old = (lead.procam_vertical or '').strip()
        if old in heads:
            continue
        new = vh.official(old)
        out.append((lead, old, new))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--check', action='store_true')
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--actor', default='')
    ap.add_argument('--undo', action='store_true')
    ap.add_argument('--batch', default='')
    ap.add_argument('--include-closed', action='store_true')
    args = ap.parse_args(argv)

    with app.app_context():
        from app.services import audit

        if args.undo:
            path = os.path.join(UNDO_DIR, f'{args.batch}.csv')
            with open(path, newline='') as fh:
                rows = list(csv.DictReader(fh))
            print(f'{len(rows)} lead(s) to put back')
            if args.apply:
                for row in rows:
                    lead = db.session.get(Lead, int(row['lead_id']))
                    lead.procam_vertical = row['old']
                    audit.record('lead.vertical_remap_undone', 'lead',
                                 str(lead.id), old={'procam_vertical': row['new']},
                                 new={'procam_vertical': row['old']},
                                 actor=args.actor, reason=args.batch)
                db.session.commit()
                print('undone.')
            return 0

        rows = plan(include_closed=args.include_closed)
        counts = Counter((old, new or '(blank)') for _l, old, new in rows)
        print(f'{len(rows)} open lead(s) on an unmanaged vertical:')
        for (old, new), n in counts.most_common():
            print(f'  {n:>5}  {old!r:<28} -> {new}')
        unmapped = sorted({old for _l, old, new in rows if not new})
        if unmapped:
            print('\nNOT MAPPED (would become blank): ' + ', '.join(unmapped))
            print('Add these on Admin > Vertical heads > aliases, then --check again.')
        if not args.apply:
            print('\ndry run -- nothing written.')
            return 0
        if not args.actor.strip():
            print('REFUSED: say --actor <employee code>.')
            return 1
        batch = f'VREMAP-{datetime.now():%Y%m%d-%H%M%S}'
        os.makedirs(UNDO_DIR, exist_ok=True)
        path = os.path.join(UNDO_DIR, f'{batch}.csv')
        with open(path, 'w', newline='') as fh:
            w = csv.writer(fh)
            w.writerow(['lead_id', 'old', 'new'])
            for lead, old, new in rows:
                w.writerow([lead.id, old, new])
        for lead, old, new in rows:
            lead.procam_vertical = new
            audit.record('lead.vertical_remapped', 'lead', str(lead.id),
                         old={'procam_vertical': old},
                         new={'procam_vertical': new},
                         actor=args.actor, reason=batch)
        db.session.commit()
        print(f'applied {batch} ({len(rows)} lead(s)); undo file {path}')
        return 0


if __name__ == '__main__':
    sys.exit(main())
