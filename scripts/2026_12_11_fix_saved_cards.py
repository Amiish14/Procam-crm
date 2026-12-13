"""CRM-SCAN-03 G: clean the contacts and accounts already saved from
business cards before the card guard existed.

UAT 27 Nov: of 8 real cards, 1 was clean. Logo fragments were saved in
names and company names ('MAR Philipp J. Boerger', 'SACO Shipping GmbH
ae ne'). This script runs the same `strip_noise` the scan screen now
runs, on every SAVED card's contact and account, and proposes the
cleaned value. What it cannot fix by itself -- a name that is garbled
throughout, a company of 'a', an email one letter off the website --
it lists for a person to correct on the record.

Only records the card CREATED are changed; a card that was linked to
an existing contact never rewrites that contact.

    .venv/bin/python scripts/2026_12_11_fix_saved_cards.py --check
    .venv/bin/python scripts/2026_12_11_fix_saved_cards.py --apply --actor DIR12010
    .venv/bin/python scripts/undo_batch.py --batch <name printed> --apply
"""
from __future__ import annotations

import argparse
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

from app import Company, Contact, app, db  # noqa: E402

BATCH = 'card_scan.clean'


def plan():
    from app.models.business_card import BusinessCardImport
    from app.services import card_guard

    changes, review = [], []
    cards = (BusinessCardImport.query
             .filter(BusinessCardImport.status == 'Saved')
             .order_by(BusinessCardImport.id).all())
    for card in cards:
        cnt = db.session.get(Contact, card.created_contact_id) \
            if card.created_contact_id else None
        acct = db.session.get(Company, card.created_account_id) \
            if card.created_account_id else None
        for obj, field, kind in ((cnt, 'name', 'name'),
                                 (cnt, 'company', 'company'),
                                 (acct, 'name', 'company')):
            if obj is None:
                continue
            old = (getattr(obj, field) or '').strip()
            if not old:
                continue
            new = card_guard.strip_noise(old, kind)
            if new and new != old:
                changes.append((card.id, obj, field, old, new))
        shown = {
            'name': (cnt.name if cnt else '') or '',
            'company': (acct.name if acct else (cnt.company if cnt else '')) or '',
            'email': (cnt.email if cnt else '') or '',
            'website': (card.extracted_json or {}).get('website') or '',
        }
        for c in changes:
            if c[0] == card.id:
                key = 'name' if (c[1] is cnt and c[2] == 'name') else 'company'
                shown[key] = c[4]
        for p in card_guard.problems(shown):
            where = (f'contact #{cnt.id}' if cnt else
                     f'account #{acct.id}' if acct else 'no record')
            review.append((card.id, where, p['message']))
    return cards, changes, review


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--check', action='store_true')
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--actor', default='')
    ap.add_argument('--cards', default='',
                    help='only these card ids, e.g. 4,7,8 (13-12: the cleaner '
                         'made 5, 9 and 11 worse, so those are fixed by hand)')
    args = ap.parse_args()
    if args.apply and not args.actor:
        print('--apply needs --actor')
        return 2
    with app.app_context():
        cards, changes, review = plan()
        if args.cards:
            only = {int(x) for x in args.cards.split(',') if x.strip().isdigit()}
            changes = [c for c in changes if c[0] in only]
            review = [r for r in review if r[0] in only]
            print(f'limited to card(s) {sorted(only)}')
        print(f'{len(cards)} saved card(s); {len(changes)} value(s) to clean; '
              f'{len(review)} item(s) for a person to correct')
        for card_id, obj, field, old, new in changes:
            print(f'  card {card_id}: {type(obj).__name__} #{obj.id} {field}: '
                  f'"{old}" -> "{new}"')
        if review:
            print('To correct by hand on the record:')
            for card_id, where, msg in review:
                print(f'  card {card_id} ({where}): {msg}')
        if not args.apply:
            print('dry run -- nothing written')
            return 0
        if not changes:
            print('nothing to apply')
            return 0
        from app.services import audit, bulk_log
        note = 'CRM-SCAN-03 G: logo fragments removed from saved cards'
        with bulk_log.batch(BATCH, note=note, actor=args.actor) as log:
            for card_id, obj, field, old, new in changes:
                log.set(obj, field, new)
                audit.record('card.cleaned', type(obj).__name__.lower(),
                             obj.id, old={field: old}, new={field: new},
                             actor=args.actor, reason=note, commit=False)
            name = log.name
        db.session.commit()
        print(f'applied {name} ({len(changes)} value(s)); undo: '
              f'.venv/bin/python scripts/undo_batch.py --batch {name} --apply')
        return 0


if __name__ == '__main__':
    sys.exit(main())
