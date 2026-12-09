"""Mail skipped as "promotional" that was really an RFQ: list it, then replay it.

CRM-MAIL-FIX-27NOV Part 1.5. Every mail the procamadmin forwarding rule
relays carries `Auto-Submitted: auto-generated`, and the intake read
that header as "promotional, not a lead" -- so Hitachi Energy's "Must
Win" RFQs, FCA Sao Paulo rate requests, Kattupalli-Haiphong enquiries
and more were dropped with no lead. The rule is fixed in
`app/services/bulk_mail.py`; this finds what it already dropped.

    .venv/bin/python scripts/2026_11_27_replay_skipped_promotional.py --since 2026-11-01 --check
    .venv/bin/python scripts/2026_11_27_replay_skipped_promotional.py --since 2026-11-01 --check --csv
    .venv/bin/python scripts/2026_11_27_replay_skipped_promotional.py --apply --ids 101,102,105 --actor <EMP>
    .venv/bin/python scripts/2026_11_27_replay_skipped_promotional.py --since 2026-11-01 --apply --all-replay --actor <EMP>

--check lists every ingest row skipped as promotional since the date,
with what it would get now:

    REPLAY   reads as an enquiry -- the new rule keeps it, so a replay
             makes or joins a lead
    STAYS    still a newsletter / circular under the new rule

--csv also writes data/replay_promotional_<date>.csv (id, received,
from, forwarded by, subject, verdict, why) for management to tick.

--apply replays ONLY the ingest-row ids passed with --ids, through the
webhook's own `process_single_message(force=True)` -- the same path as
the Mail ingest screen's re-process button, idempotent, so a message
whose lead already exists joins it rather than making a second one.
Nothing is deleted; every replay writes its own ingest row.
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import os
import sys
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _ROOT)

from app import app, db                                    # noqa: E402


def verdict(row):
    """('REPLAY' | 'STAYS', why) for one skipped ingest row."""
    from app.services import bulk_mail

    sender = (row.from_addr or '').lower()
    intent = bulk_mail.enquiry_intent(row.subject or '', '')
    if intent:
        return 'REPLAY', f'reads as an enquiry ({intent})'
    return 'STAYS', 'no enquiry words (newsletter, offer or notice)'


def rows_since(since):
    from app.models.ingest_log import MailIngestLog
    from app.services import bulk_mail

    q = (MailIngestLog.query
         .filter(MailIngestLog.outcome == 'skipped',
                 MailIngestLog.reason.like(f'{bulk_mail.REASON}%')))
    if since:
        q = q.filter(db.or_(MailIngestLog.received_at >= since,
                            MailIngestLog.created_at >= since))
    return q.order_by(MailIngestLog.id.asc()).all()


def _reprocess_module():
    path = os.path.join(_HERE, '2026_11_14_reprocess_mail.py')
    spec = importlib.util.spec_from_file_location('reprocess_mail', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(argv=None):
    ask = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ask.add_argument('--since', default='2026-11-01')
    ask.add_argument('--check', action='store_true')
    ask.add_argument('--csv', action='store_true')
    ask.add_argument('--apply', action='store_true')
    ask.add_argument('--ids', default='')
    ask.add_argument('--all-replay', action='store_true',
                     help='with --apply: every REPLAY row since --since')
    ask.add_argument('--actor', default='')
    args = ask.parse_args(argv)

    with app.app_context():
        if args.apply:
            if not args.actor.strip():
                print('REFUSED: say --actor <employee code>.')
                return 1
            ids = [int(x) for x in args.ids.split(',') if x.strip().isdigit()]
            if args.all_replay:
                since = datetime.strptime(args.since, '%Y-%m-%d')
                ids = [r.id for r in rows_since(since)
                       if verdict(r)[0] == 'REPLAY']
            if not ids:
                print('REFUSED: say --ids <ingest row ids from the --check list>.')
                return 1
            from app.models.ingest_log import MailIngestLog
            picked = MailIngestLog.query.filter(MailIngestLog.id.in_(ids)).all()
            imids = [r.internet_message_id for r in picked
                     if r.internet_message_id]
            print(f'replaying {len(imids)} message(s) as {args.actor} ...')
            _reprocess_module().reprocess(imids)
            return 0

        since = datetime.strptime(args.since, '%Y-%m-%d')
        rows = rows_since(since)
        judged = [(r, *verdict(r)) for r in rows]
        replay = [j for j in judged if j[1] == 'REPLAY']
        print(f'{len(rows)} message(s) skipped as promotional since '
              f'{args.since}: {len(replay)} to REPLAY, '
              f'{len(rows) - len(replay)} STAY promotional.')
        print('\nREPLAY (id | received | from | subject):')
        for r, _v, _why in replay:
            print(f'  {r.id:>6} | {str(r.received_at or r.created_at)[:16]} | '
                  f'{(r.from_addr or "")[:30]:<30} | {(r.subject or "")[:70]}')
        if args.csv:
            out = os.path.join(_ROOT, 'data',
                               f'replay_promotional_{datetime.now():%Y%m%d_%H%M}.csv')
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with open(out, 'w', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['id', 'received', 'from', 'forwarded_by',
                            'subject', 'verdict', 'why', 'replay? (Y/N)'])
                for r, v, why in judged:
                    w.writerow([r.id, r.received_at or r.created_at,
                                r.from_addr, r.forwarded_by, r.subject,
                                v, why, ''])
            print(f'\nCSV: {out}')
        print('\ndry run -- nothing replayed. Then: --apply --ids <ids> '
              '--actor <EMP>')
        return 0


if __name__ == '__main__':
    sys.exit(main())
