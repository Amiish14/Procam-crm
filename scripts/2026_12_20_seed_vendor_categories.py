"""Seed the `vendor_category` master-data list for the rate-sourcing vendor
master (CRM-RSA-01). Additive and idempotent — it creates the list and a
small STARTER set of categories the desk (Sanjna) then edits in Master Data.
No category is final here; these are only so the first vendors can be filed.

    .venv/bin/python scripts/2026_12_20_seed_vendor_categories.py --dry-run
    .venv/bin/python scripts/2026_12_20_seed_vendor_categories.py --apply
"""
import argparse
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

from app import app, db                                   # noqa: E402

LIST_KEY = 'vendor_category'
LIST_LABEL = 'Rate-sourcing vendor category'
STARTER = [
    ('shipping_line',   'Shipping Line'),
    ('nvocc',           'NVOCC / Consolidator'),
    ('air_line',        'Air Line'),
    ('air_console',     'Air Consolidator'),
    ('transporter',     'Transporter (road)'),
    ('cfs',             'CFS / Handling'),
    ('cha',             'Customs Broker (CHA)'),
    ('warehouse',       'Warehouse'),
    ('breakbulk',       'Breakbulk / Charter'),
    ('overseas_agent',  'Overseas Agent'),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()
    apply = args.apply and not args.dry_run

    with app.app_context():
        from app.models.master_data import MasterList, MasterItem

        would = []
        lst = MasterList.query.filter_by(key=LIST_KEY).first()
        if lst is None:
            would.append(f'create master list {LIST_KEY!r} ({LIST_LABEL})')

        existing = {i.code for i in
                    MasterItem.query.filter_by(list_key=LIST_KEY).all()}
        to_add = [(c, l) for c, l in STARTER if c not in existing]
        for c, l in to_add:
            would.append(f'add category {c} = {l}')

        if not would:
            print('Nothing to do — list and starter categories already present.')
            return 0

        print('Planned:')
        for w in would:
            print('  -', w)

        if not apply:
            print('\nDRY RUN — nothing written. Add --apply.')
            return 0

        if lst is None:
            db.session.add(MasterList(
                key=LIST_KEY, label=LIST_LABEL,
                description='Kinds of rate-sourcing vendor. Maintained by the desk.',
                is_system=False, sort_order=0))
        for n, (c, l) in enumerate(to_add):
            db.session.add(MasterItem(
                list_key=LIST_KEY, code=c, label=l,
                sort_order=n, is_active=True, created_by='DIR12010'))
        db.session.commit()
        print(f'\nAPPLIED — list ensured, {len(to_add)} categories added. '
              f'Edit them in Master Data.')
        return 0


if __name__ == '__main__':
    sys.exit(main())
