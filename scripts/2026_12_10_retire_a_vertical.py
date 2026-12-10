"""Take a vertical out of every picker, and put its leads on real ones.

CRM-MAIL-FIX-27NOV Part 6.5 (UAT 10 Dec). "Other" had a row on
Admin > Vertical heads, so New Lead, the Overview filter and Account
link offered it as a vertical. Retiring it switches that row off
(active = False; nothing deleted) and moves each of its leads to the
vertical you name for it:

    .venv/bin/python scripts/2026_12_10_retire_a_vertical.py --name Other --check
    .venv/bin/python scripts/2026_12_10_retire_a_vertical.py --name Other --apply --actor <EMP> \
        --move "12001=Heavy Transport,12002=Project Freight"
    .venv/bin/python scripts/2026_12_10_retire_a_vertical.py --undo --batch VRETIRE-<stamp> --apply --actor <EMP>

--check lists the head row and every lead on the vertical (open and
closed). --apply refuses unless every lead has a --move target that is
a managed vertical. Audit row per change; undo CSV written first.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

from app import Lead, app, db              # noqa: E402

UNDO_DIR = os.path.expanduser('~/undo')


def leads_on(name):
    return (Lead.query
            .filter(db.func.lower(db.func.trim(Lead.procam_vertical))
                    == name.strip().lower())
            .order_by(Lead.id).all())


def parse_moves(text):
    out = {}
    for part in (text or '').split(','):
        if '=' not in part:
            continue
        lid, vert = part.split('=', 1)
        if lid.strip().lstrip('#').isdigit() and vert.strip():
            out[int(lid.strip().lstrip('#'))] = vert.strip()
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--name', default='')
    ap.add_argument('--check', action='store_true')
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--actor', default='')
    ap.add_argument('--move', default='')
    ap.add_argument('--rest-blank', action='store_true',
                    help='leads without a --move target get a blank '
                         'vertical, for the head or admin to set')
    ap.add_argument('--undo', action='store_true')
    ap.add_argument('--verbose', action='store_true')
    ap.add_argument('--batch', default='')
    args = ap.parse_args(argv)

    with app.app_context():
        from app.models.email_admin import VerticalHead
        from app.services import audit, vertical_heads as vh

        if args.undo:
            path = os.path.join(UNDO_DIR, f'{args.batch}.csv')
            with open(path, newline='') as fh:
                rows = list(csv.DictReader(fh))
            print(f'{len(rows)} change(s) to put back')
            if not args.apply:
                print('dry run -- nothing written.')
                return 0
            for row in rows:
                if row['kind'] == 'head':
                    head = db.session.get(VerticalHead, int(row['id']))
                    head.active = True
                    audit.record('vertical.reactivated', 'vertical_head',
                                 row['id'], old={'active': False},
                                 new={'active': True},
                                 actor=args.actor, reason=args.batch)
                else:
                    lead = db.session.get(Lead, int(row['id']))
                    lead.procam_vertical = row['old']
                    audit.record('lead.vertical_retire_undone', 'lead',
                                 row['id'], old={'procam_vertical': row['new']},
                                 new={'procam_vertical': row['old']},
                                 actor=args.actor, reason=args.batch)
            db.session.commit()
            vh.cache_clear()
            print('undone.')
            return 0

        name = args.name.strip()
        if not name:
            print('REFUSED: say --name <vertical>.')
            return 1
        head = VerticalHead.query.filter(
            db.func.lower(VerticalHead.vertical) == name.lower()).first()
        leads = leads_on(name)
        moves = parse_moves(args.move)
        if args.rest_blank:
            for l in leads:
                moves.setdefault(l.id, '')
        managed = set(vh.managed()) - {head.vertical if head else name}
        print(f'head row: {"#%d active=%s head=%s" % (head.id, head.active, head.head_emp_code) if head else "none"}')
        print(f'{len(leads)} lead(s) on {name!r}:')
        for l in leads:
            to = moves.get(l.id, '?')
            if args.rest_blank and not args.verbose and moves.get(l.id) == '':
                continue
            print(f'  #{l.id:<6} {(l.stage or ""):<18} {(l.company or "")[:34]:<34} '
                  f'{(l.project or "")[:40]:<40} -> {to or "(blank)"}')
        bad = [lid for lid, v in moves.items() if v and v not in managed]
        missing = [l.id for l in leads if l.id not in moves]
        blank = [l for l in leads if moves.get(l.id) == '']
        if blank:
            from collections import Counter
            by = Counter('open' if (l.stage or '') not in ('Lost', 'Won')
                         else 'closed' for l in blank)
            print(f'{len(blank)} more lead(s) -> (blank): {by["open"]} open, '
                  f'{by["closed"]} closed (--verbose lists them)')
        if bad:
            print('NOT A MANAGED VERTICAL: ' + ', '.join(f'#{i}={moves[i]}' for i in bad))
        if missing:
            print('NO --move TARGET: ' + ', '.join(f'#{i}' for i in missing))
        print('managed verticals: ' + ', '.join(sorted(managed)))
        if not args.apply:
            print('\ndry run -- nothing written.')
            return 0
        if not args.actor.strip():
            print('REFUSED: say --actor <employee code>.')
            return 1
        if bad or missing:
            print('REFUSED: every lead needs a managed --move target.')
            return 1
        batch = f'VRETIRE-{datetime.now():%Y%m%d-%H%M%S}'
        os.makedirs(UNDO_DIR, exist_ok=True)
        path = os.path.join(UNDO_DIR, f'{batch}.csv')
        with open(path, 'w', newline='') as fh:
            w = csv.writer(fh)
            w.writerow(['kind', 'id', 'old', 'new'])
            if head and head.active is not False:
                w.writerow(['head', head.id, 'active', 'inactive'])
            for l in leads:
                w.writerow(['lead', l.id, l.procam_vertical, moves[l.id]])
        if head and head.active is not False:
            head.active = False
            audit.record('vertical.retired', 'vertical_head', str(head.id),
                         old={'active': True}, new={'active': False},
                         actor=args.actor, reason=batch)
        for l in leads:
            old = l.procam_vertical
            l.procam_vertical = moves[l.id]
            audit.record('lead.vertical_retired', 'lead', str(l.id),
                         old={'procam_vertical': old},
                         new={'procam_vertical': moves[l.id]},
                         actor=args.actor, reason=batch)
        db.session.commit()
        vh.cache_clear()
        print(f'applied {batch} ({len(leads)} lead(s)); undo file {path}')
        return 0


if __name__ == '__main__':
    sys.exit(main())
