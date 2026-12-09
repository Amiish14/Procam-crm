"""Make a blocked client's block cover its duplicate accounts and its domain.

CRM-MAIL-FIX-27NOV Part 2. A client on the block register kept getting
leads after 25 Nov through duplicate accounts ("... Industries
Limited", a short-name account) and mail from its own domain. The
register matches an exact or normalised name, an identifier, or -- for
an entry whose scope is GROUP -- a listed domain. An entity entry with
no aliases and no domains therefore stops one spelling only.

    .venv/bin/python scripts/2026_11_27_block_a_client_everywhere.py --name walchand --check
    .venv/bin/python scripts/2026_11_27_block_a_client_everywhere.py --name walchand --apply --actor <EMP>
    .venv/bin/python scripts/2026_11_27_block_a_client_everywhere.py --undo --batch BLOCKWIDE-<stamp> --apply --actor <EMP>

--check (writes nothing) prints, for the BLOCKED register entry whose
name contains --name:
  * the entry: status, scope, aliases, domains, linked account;
  * every account whose name contains --name, with its open leads;
  * every open lead on those accounts or carrying the name, and the
    register's verdict for it today -- "would be refused" or "LEAKS";
  * the domains seen on those leads' emails (free mail left out).

--apply, in one transaction:
  1. the entry's aliases gain every duplicate account name, its
     domains gain every non-free-mail domain seen, and its scope
     becomes GROUP so those domains are read;
  2. every open lead found is closed as Lost "Others: client blocked",
     the way the Decide dialog closes one (stage history, activity,
     tasks cancelled), with an audit row each.
An undo CSV is written first; --undo --batch puts the entry and every
lead back exactly as they were. Nothing is deleted; accounts are not
merged here (use Accounts > Merge for that, which has its own trail).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _ROOT)

from app import (Company, Lead, LeadActivity, LeadStageHistory,  # noqa: E402
                 STAGES_TERMINAL, app, db)

REASON = 'Others: client blocked'
UNDO_DIR = os.path.expanduser('~/undo')


def _entry(name):
    from app.models.restriction import BLOCKED, ClientRestriction
    return (ClientRestriction.query
            .filter(ClientRestriction.status == BLOCKED,
                    ClientRestriction.company_name.ilike(f'%{name}%'))
            .order_by(ClientRestriction.id.asc()).first())


def _domain(email):
    email = (email or '').strip().lower()
    return email.rsplit('@', 1)[1] if email.count('@') == 1 else ''


def survey(name):
    """(entry, accounts, open_leads, domains). Read-only."""
    from app.services.account_match import is_free_mail
    entry = _entry(name)
    accounts = (Company.query.filter(Company.name.ilike(f'%{name}%'))
                .order_by(Company.id.asc()).all())
    ids = [a.id for a in accounts]
    q = Lead.query.filter(db.or_(Lead.company.ilike(f'%{name}%'),
                                 Lead.company_id.in_(ids or [-1])))
    leads = [l for l in q.order_by(Lead.id.asc()).all()
             if (l.stage or '') not in STAGES_TERMINAL
             and not getattr(l, 'is_archived', False)]
    domains = []
    for l in leads:
        d = _domain(getattr(l, 'email', ''))
        if d and not is_free_mail(d) and d not in domains:
            domains.append(d)
    return entry, accounts, leads, domains


def _verdict(lead):
    from app.services import client_restrictions as r
    r.cache_clear()
    v = r.check(company_name=lead.company, email=getattr(lead, 'email', ''),
                account_id=lead.company_id)
    return 'would be refused' if v.blocked else 'LEAKS'


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--name', default='')
    ap.add_argument('--check', action='store_true')
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--actor', default='')
    ap.add_argument('--undo', action='store_true')
    ap.add_argument('--batch', default='')
    args = ap.parse_args(argv)

    with app.app_context():
        from app.models.restriction import SCOPE_GROUP, ClientRestriction
        from app.services import audit, task_autoclose
        from app.services import client_restrictions as r

        if args.undo:
            path = os.path.join(UNDO_DIR, f'{args.batch}.csv')
            with open(path, newline='') as fh:
                rows = list(csv.DictReader(fh))
            for row in rows:
                if row['kind'] == 'entry':
                    e = db.session.get(ClientRestriction, int(row['id']))
                    print(f'entry #{e.id}: restore scope/aliases/domains')
                    if args.apply:
                        before = json.loads(row['before'])
                        e.scope = before['scope']
                        e.aliases_json = before['aliases_json']
                        e.domains_json = before['domains_json']
                else:
                    lead = db.session.get(Lead, int(row['id']))
                    before = json.loads(row['before'])
                    print(f'lead #{lead.id}: {lead.stage} -> {before["stage"]}')
                    if args.apply:
                        lead.stage = before['stage']
                        lead.lost_reason = before['lost_reason']
                        audit.record('lead.block_close_undone', 'lead',
                                     str(lead.id), old={'stage': 'Lost'},
                                     new=before, actor=args.actor,
                                     reason=f'undo {args.batch}')
            if args.apply:
                db.session.commit()
                r.cache_clear()
                print('undone.')
            else:
                print('dry run -- add --apply.')
            return 0

        if not args.name.strip():
            print('REFUSED: say --name <part of the client name>.')
            return 1
        entry, accounts, leads, domains = survey(args.name.strip())
        if entry is None:
            print(f'No BLOCKED register entry names {args.name!r}. Nothing to widen.')
            return 1
        print(f'database: {db.engine.url}')
        print(f'\nENTRY #{entry.id} {entry.company_name!r} | scope {entry.scope} '
              f'| approved {str(entry.approved_at)[:10]}')
        print(f'  aliases: {entry.aliases or "-"}')
        print(f'  domains: {entry.domains or "-"}')
        print(f'  linked account: {entry.linked_account_id or "-"}')
        print(f'\nACCOUNTS containing {args.name!r} ({len(accounts)}):')
        for a in accounts:
            print(f'  #{a.id:<6} {a.name}')
        print(f'\nOPEN LEADS ({len(leads)}):')
        for l in leads:
            print(f'  #{l.id:<6} {(l.company or "")[:40]:<40} {l.stage:<20} '
                  f'{str(l.created_at)[:10]}  {_verdict(l)}')
        new_aliases = [a.name for a in accounts
                       if a.name and r.normalise(a.name) != r.normalise(entry.company_name)
                       and a.name not in entry.aliases]
        new_domains = [d for d in domains if d not in entry.domains]
        print(f'\nWOULD ADD aliases: {new_aliases or "-"}')
        print(f'WOULD ADD domains: {new_domains or "-"}  (scope -> {SCOPE_GROUP})')
        print(f'WOULD CLOSE {len(leads)} open lead(s) as Lost {REASON!r}')

        if not args.apply:
            print('\ndry run -- nothing written. Add --apply --actor <EMP>.')
            return 0
        if not args.actor.strip():
            print('REFUSED: say --actor <employee code>.')
            return 1

        batch = f'BLOCKWIDE-{datetime.now():%Y%m%d-%H%M%S}'
        os.makedirs(UNDO_DIR, exist_ok=True)
        path = os.path.join(UNDO_DIR, f'{batch}.csv')
        with open(path, 'w', newline='') as fh:
            w = csv.DictWriter(fh, fieldnames=('kind', 'id', 'before'))
            w.writeheader()
            w.writerow({'kind': 'entry', 'id': entry.id, 'before': json.dumps({
                'scope': entry.scope, 'aliases_json': entry.aliases_json,
                'domains_json': entry.domains_json})})
            for l in leads:
                w.writerow({'kind': 'lead', 'id': l.id, 'before': json.dumps({
                    'stage': l.stage, 'lost_reason': l.lost_reason})})
        print(f'undo file: {path}')

        now = datetime.utcnow()
        note = (f'Closed: {entry.company_name} is blocked on the client '
                f'register ({batch}).')
        try:
            before = {'scope': entry.scope, 'aliases': entry.aliases,
                      'domains': entry.domains}
            entry.aliases = entry.aliases + new_aliases
            entry.domains = entry.domains + new_domains
            entry.scope = SCOPE_GROUP
            audit.record('restriction.widened', 'client_restriction',
                         str(entry.id), old=before,
                         new={'scope': entry.scope, 'aliases': entry.aliases,
                              'domains': entry.domains},
                         actor=args.actor, reason=batch)
            for lead in leads:
                was = lead.stage
                db.session.add(LeadStageHistory(
                    lead_id=lead.id, from_stage=was, to_stage='Lost',
                    changed_by=args.actor, note=note))
                db.session.add(LeadActivity(
                    lead_id=lead.id, kind='stage_change',
                    subject=f'{was or "-"} -> Lost', body=note,
                    performed_by=args.actor))
                lead.stage = 'Lost'
                lead.lost_reason = REASON
                lead.stage_entered_at = now
                lead.updated_at = now
                cancelled = task_autoclose.close_for_lead(lead, actor=args.actor)
                audit.record('lead.closed_blocked_client', 'lead', str(lead.id),
                             old={'stage': was}, new={'stage': 'Lost',
                                                      'lost_reason': REASON,
                                                      'tasks_cancelled': cancelled},
                             actor=args.actor, reason=batch)
            db.session.commit()
        except Exception as exc:                          # noqa: BLE001
            db.session.rollback()
            print(f'ROLLED BACK: {type(exc).__name__}: {str(exc)[:200]}')
            return 1
        r.cache_clear()
        print(f'applied {batch}: entry widened, {len(leads)} lead(s) closed.')
        return 0


if __name__ == '__main__':
    sys.exit(main())
