"""Close open leads nobody has touched since the live-lead cut-off.

Standing rule (Nilesh, Oct 2026): keep only live leads -- created in
the last 4 months; older open leads are closed as Lost "No response",
never deleted. UAT 10 Dec: once My Leads and the Overview counted every
source, ~100 old imported leads showed up "Under Negotiation" (In
negotiation 66 -> 167) with no stage move on record.

A lead is closed only when ALL hold:
  * open (not Won/Lost/terminal), not archived, not junk
  * created before the cut-off
  * no stage move, activity or mail on or after the cut-off

    .venv/bin/python scripts/2026_12_10_close_stale_open_leads.py --check [--csv /path]
    .venv/bin/python scripts/2026_12_10_close_stale_open_leads.py --apply --actor <EMP>
    .venv/bin/python scripts/undo_batch.py --batch stale_open.close.<date> --apply

--before YYYY-MM-DD overrides the cut-off (default: 4 months ago).
--exclude 123,456 keeps named leads open. Every write goes through the
reversible log; one command puts it back.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import Counter
from datetime import datetime, timedelta

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

from app import (Lead, LeadActivity, LeadEmail, LeadStageHistory,  # noqa: E402
                 STAGES_TERMINAL, app, db)

BATCH = 'stale_open.close'
LOST_REASON = 'No response'


def cutoff_default(today=None):
    today = today or datetime.utcnow()
    return today - timedelta(days=122)          # about 4 months


def plan(cutoff, exclude=()):
    q = (Lead.query
         .filter(~Lead.stage.in_(STAGES_TERMINAL),
                 Lead.is_archived.isnot(True),
                 Lead.junk_deleted.isnot(True),
                 Lead.created_at < cutoff))
    if exclude:
        q = q.filter(~Lead.id.in_(list(exclude)))
    out = []
    for lead in q.order_by(Lead.id).all():
        moved = (db.session.query(LeadStageHistory.id)
                 .filter(LeadStageHistory.lead_id == lead.id,
                         LeadStageHistory.changed_at >= cutoff).first())
        acted = (db.session.query(LeadActivity.id)
                 .filter(LeadActivity.lead_id == lead.id,
                         LeadActivity.occurred_at >= cutoff).first())
        mailed = (db.session.query(LeadEmail.id)
                  .filter(LeadEmail.lead_id == lead.id,
                          LeadEmail.sent_or_received_at >= cutoff).first())
        if moved or acted or mailed:
            continue
        out.append(lead)
    return out


def source_of(lead):
    return 'mail' if (lead.source == 'email' and lead.email_message_id) \
        else (lead.source or 'other')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--check', action='store_true')
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--actor', default='')
    ap.add_argument('--before', default='')
    ap.add_argument('--exclude', default='')
    ap.add_argument('--csv', default='')
    args = ap.parse_args(argv)

    cutoff = (datetime.strptime(args.before, '%Y-%m-%d') if args.before
              else cutoff_default())
    exclude = {int(x) for x in args.exclude.replace('#', '').split(',')
               if x.strip().isdigit()}

    with app.app_context():
        rows = plan(cutoff, exclude)
        print(f'cut-off: created before {cutoff:%d %b %Y}, untouched since')
        print(f'{len(rows)} open lead(s) to close as Lost "{LOST_REASON}"')
        for (stage, src), n in sorted(Counter(
                (l.stage, source_of(l)) for l in rows).items()):
            print(f'  {n:>5}  {stage:<22} source {src}')
        if args.csv:
            with open(args.csv, 'w', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['lead_id', 'stage', 'source', 'created',
                            'company', 'project', 'owner', 'vertical'])
                for l in rows:
                    w.writerow([l.id, l.stage, source_of(l),
                                f'{l.created_at:%Y-%m-%d}' if l.created_at else '',
                                l.company or '', (l.project or '')[:120],
                                l.assigned_to or '', l.procam_vertical or ''])
            print(f'list written to {args.csv}')
        if not args.apply:
            print('\ndry run -- nothing written.')
            return 0
        if not args.actor.strip():
            print('REFUSED: say --actor <employee code>.')
            return 1

        from app.services import audit, bulk_log
        note = (f'Live-lead cut-off: created before {cutoff:%d %b %Y}, '
                f'no stage move, activity or mail since')
        with bulk_log.batch(BATCH, note=note, actor=args.actor) as log:
            for lead in rows:
                old = lead.stage
                log.set(lead, 'stage', 'Lost')
                log.set(lead, 'lost_reason', LOST_REASON)
                log.set(lead, 'followup_date', None)
                audit.record('lead.closed_stale', 'lead', lead.id,
                             old={'stage': old},
                             new={'stage': 'Lost', 'lost_reason': LOST_REASON},
                             actor=args.actor, reason=note, commit=False)
            name = log.name
        db.session.commit()
        print(f'applied {name} ({len(rows)} lead(s)); undo: '
              f'.venv/bin/python scripts/undo_batch.py --batch {name} --apply')
        return 0


if __name__ == '__main__':
    sys.exit(main())
