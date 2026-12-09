"""Fold leads that one enquiry was split into, through the reversible merge.

CRM-MAIL-FIX-27NOV Part 3.5. Named pairs from the 27 Nov UAT (a
forwarder's file number, reverse-auction freight mails and their bid
alerts, re-sent RFQs) each made two leads. The reading that made them
two is fixed in `lead_intake.enquiry_references`; this folds the pairs
that already exist.

    .venv/bin/python scripts/2026_11_27_merge_split_leads.py --pairs 12790:12792,12813:12812,12814:12815 --check
    .venv/bin/python scripts/2026_11_27_merge_split_leads.py --pairs 12790:12792,12813:12812,12814:12815 --apply --actor <EMP>

LOSER:SURVIVOR. The survivor keeps its number; the loser's mails,
notes, tasks and activities move onto it and the loser reads
"duplicate of #survivor". It goes through `lead_merge.merge`, which
records every repointed row by id in `lead_merges`, so each merge can
be undone from the lead's own screen (Unmerge) or with
`lead_merge.unmerge`. Nothing is deleted.

--check prints both leads of each pair side by side (company, stage,
owner, account, created, subject) and anything that would block the
merge. Check that the survivor is the one with the RFQ content.
"""
from __future__ import annotations

import argparse
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

from app import Lead, app, db                                # noqa: E402


def _pairs(text):
    out = []
    for part in (text or '').split(','):
        if ':' in part:
            a, b = part.split(':', 1)
            if a.strip().isdigit() and b.strip().isdigit():
                out.append((int(a), int(b)))
    return out


def _line(lead):
    return (f'#{lead.id} {(lead.company or "")[:34]:<34} {lead.stage or "":<18} '
            f'owner {lead.assigned_to or "-":<10} acct {lead.company_id or "-":<6} '
            f'{str(lead.created_at)[:16]}  '
            f'{(lead.original_email_subject or "")[:50]!r}')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--pairs', default='')
    ap.add_argument('--check', action='store_true')
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--actor', default='')
    args = ap.parse_args(argv)

    with app.app_context():
        from app.services import lead_merge
        pairs = _pairs(args.pairs)
        if not pairs:
            print('REFUSED: say --pairs LOSER:SURVIVOR,...')
            return 1
        plan = []
        for loser_id, keep_id in pairs:
            loser = db.session.get(Lead, loser_id)
            keep = db.session.get(Lead, keep_id)
            print('-' * 100)
            if loser is None or keep is None:
                print(f'{loser_id}:{keep_id}  SKIPPED -- lead not found')
                continue
            print('  fold   ' + _line(loser))
            print('  into   ' + _line(keep))
            why = lead_merge.blockers(loser, keep)
            if why:
                print(f'  BLOCKED: {why}')
                continue
            plan.append((loser, keep))
        print('-' * 100)
        print(f'{len(plan)} merge(s) ready, {len(pairs) - len(plan)} skipped.')
        if not args.apply:
            print('dry run -- nothing written. Add --apply --actor <EMP>.')
            return 0
        if not args.actor.strip():
            print('REFUSED: say --actor <employee code>.')
            return 1
        for loser, keep in plan:
            ok, detail = lead_merge.merge(
                loser, keep, actor=args.actor,
                reason='one enquiry split into two leads (UAT 27 Nov)')
            if ok:
                db.session.commit()
                print(f'  #{loser.id} -> #{keep.id}: merged')
            else:
                db.session.rollback()
                print(f'  #{loser.id} -> #{keep.id}: refused -- {detail}')
        return 0


if __name__ == '__main__':
    sys.exit(main())
