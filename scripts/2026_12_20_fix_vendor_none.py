"""Clean the literal string 'None' out of rate_vendors text fields.

Early saves (before the None-coalesce fix) stored the Python string 'None'
in empty fields. This nulls those out. Reversible.

    .venv/bin/python scripts/2026_12_20_fix_vendor_none.py            # dry run
    .venv/bin/python scripts/2026_12_20_fix_vendor_none.py --apply
    .venv/bin/python scripts/2026_12_20_fix_vendor_none.py --undo
Undo marker: /home/procamapp/undo/fix_vendor_none.json
"""
import argparse
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

from app import app, db                                   # noqa: E402

UNDO = '/home/procamapp/undo/fix_vendor_none.json'
FIELDS = ('phone', 'category_code', 'services', 'lanes', 'country',
          'website', 'relationship_notes', 'email')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--undo', action='store_true')
    args = ap.parse_args()
    apply = args.apply and not args.undo

    with app.app_context():
        from app.models.rate_vendor import RateVendor

        if args.undo:
            if not os.path.exists(UNDO):
                print('No undo marker — nothing to undo.')
                return 1
            data = json.load(open(UNDO))
            for row in data:
                v = db.session.get(RateVendor, row['id'])
                if v is not None:
                    for f, old in row['fields'].items():
                        setattr(v, f, old)
            db.session.commit()
            os.remove(UNDO)
            print(f'UNDONE — restored {len(data)} vendor row(s).')
            return 0

        undo = []
        hits = 0
        for v in RateVendor.query.all():
            changed = {}
            for f in FIELDS:
                if (getattr(v, f) or '') == 'None':
                    changed[f] = getattr(v, f)
            if changed:
                hits += 1
                print(f'  vendor {v.id} {v.name!r}: {", ".join(changed)} → NULL')
                if apply:
                    undo.append({'id': v.id, 'fields': changed})
                    for f in changed:
                        setattr(v, f, None)
        print(f'\n{hits} vendor row(s) carry the literal "None".')
        if not apply:
            print('DRY RUN — nothing written. Add --apply.')
            return 0
        db.session.commit()
        os.makedirs(os.path.dirname(UNDO), exist_ok=True)
        json.dump(undo, open(UNDO, 'w'))
        print(f'APPLIED — cleaned {hits} row(s). Undo: --undo')
        return 0


if __name__ == '__main__':
    sys.exit(main())
