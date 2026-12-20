"""READ-ONLY inventory of a departed employee across the CRM (default: Zoheb).

Finds the employee record, then scans every text column of every table for his
emp_code (exact) and his email (substring), reporting where and how many. Writes
NOTHING — it is the "what would be touched" step before any offboarding.

    .venv/bin/python scripts/2026_12_20_find_zoheb.py
    .venv/bin/python scripts/2026_12_20_find_zoheb.py --name zohaib
"""
import argparse
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

from app import app, db                                   # noqa: E402
from sqlalchemy import func, select, String, Text         # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--name', default='zoheb',
                    help="name fragment to find (default zoheb; also tries zohaib)")
    args = ap.parse_args()
    frags = {args.name.lower(), 'zoheb', 'zohaib'}

    with app.app_context():
        from app import Employee
        # 1. the person
        emps = []
        for e in Employee.query.all():
            blob = f'{e.name or ""} {e.email or ""} {e.emp_code or ""}'.lower()
            if any(f in blob for f in frags):
                emps.append(e)
        if not emps:
            print('No employee matched. Try --name <fragment>.')
            return 0
        print('MATCHED EMPLOYEE(S):')
        codes, emails = set(), set()
        for e in emps:
            print(f'  emp_code={e.emp_code}  name={e.name!r}  email={e.email!r} '
                  f' active={e.is_active}  dept={e.department}  vertical={e.vertical}'
                  f'  role={e.role}  super_admin={getattr(e, "is_super_admin", False)}')
            if e.emp_code:
                codes.add(e.emp_code)
            if e.email:
                emails.add(e.email.lower())

        # 2. every text column holding the emp_code (exact) or email (substring)
        print('\nREFERENCES (table.column -> count):')
        insp = db.inspect(db.engine)
        total = 0
        for table in db.metadata.sorted_tables:
            for col in table.columns:
                if not isinstance(col.type, (String, Text)):
                    continue
                try:
                    conds = []
                    for code in codes:
                        conds.append(col == code)
                    for em in emails:
                        conds.append(func.lower(col).like(f'%{em}%'))
                    if not conds:
                        continue
                    from sqlalchemy import or_ as _or
                    n = db.session.execute(
                        select(func.count()).select_from(table)
                        .where(_or(*conds))).scalar() or 0
                    if n:
                        print(f'  {table.name}.{col.name:28s} {n}')
                        total += n
                except Exception as exc:                   # noqa: BLE001
                    # a column type that cannot be compared this way — skip
                    continue
        print(f'\nTotal references found: {total}')
        print('\nNothing was changed. This is the footprint to offboard.')
        return 0


if __name__ == '__main__':
    sys.exit(main())
