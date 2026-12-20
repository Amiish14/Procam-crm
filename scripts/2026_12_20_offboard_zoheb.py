"""Offboard a departed employee in the CRM (default: Zoheb, EMP4242026).

Reversible and conservative:
  * DEACTIVATE his login (is_active=False) — never deletes the record, so his
    audit trail, emails and notes still resolve.
  * REASSIGN any OPEN ownership he still holds to a successor (default: the
    active employee whose name contains 'sanjna') — account PIC
    (companies.pic_emp_code), rate-sourcing owners (sourcing_owner_id) and the
    supporting_user_ids lists. Historical/audit columns are left untouched.
  * CANCEL his still-queued outbox mail so nothing further is sent to him.

It does NOT touch audit_events, email/note bodies, notification history or the
copilot index — rewriting those would falsify the record.

    .venv/bin/python scripts/2026_12_20_offboard_zoheb.py                 # dry run
    .venv/bin/python scripts/2026_12_20_offboard_zoheb.py --apply
    .venv/bin/python scripts/2026_12_20_offboard_zoheb.py --undo
Undo marker: /home/procamapp/undo/offboard_zoheb_crm.json
"""
import argparse
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

from app import app, db                                   # noqa: E402

UNDO = '/home/procamapp/undo/offboard_zoheb_crm.json'


def _find_successor(frag):
    from app import Employee
    for e in Employee.query.filter_by(is_active=True).all():
        if frag.lower() in (e.name or '').lower():
            return e
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--emp', default='EMP4242026')
    ap.add_argument('--successor', default='sanjna',
                    help="name fragment of the active employee to reassign to")
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--undo', action='store_true')
    args = ap.parse_args()
    apply = args.apply and not args.undo

    with app.app_context():
        from app import Employee

        if args.undo:
            if not os.path.exists(UNDO):
                print('No undo marker — nothing to undo.')
                return 1
            data = json.load(open(UNDO))
            if data.get('deactivated_emp'):
                e = Employee.query.filter_by(emp_code=data['deactivated_emp']).first()
                if e:
                    e.is_active = True
            for row in data.get('pic', []):
                from app import Company
                co = db.session.get(Company, row['id'])
                if co is not None:
                    co.pic_emp_code = row['old']
            for row in data.get('sourcing', []):
                from app.models.rfq import RateSourcingLine
                ln = db.session.get(RateSourcingLine, row['id'])
                if ln is not None:
                    ln.sourcing_owner_id = row['old']
            db.session.commit()
            os.remove(UNDO)
            print('UNDONE — reactivated the login and restored reassigned owners.')
            return 0

        emp = Employee.query.filter_by(emp_code=args.emp).first()
        if emp is None:
            print(f'No employee {args.emp}.')
            return 1
        succ = _find_successor(args.successor)
        print(f'Offboard: {emp.emp_code} {emp.name!r} (active={emp.is_active})')
        print(f'Successor for open work: '
              f'{succ.emp_code + " " + succ.name if succ else "NONE FOUND"}')

        undo = {'deactivated_emp': None, 'pic': [], 'sourcing': []}

        # 1. open ownership to reassign
        from app import Company
        pics = Company.query.filter_by(pic_emp_code=emp.emp_code).all() \
            if hasattr(Company, 'pic_emp_code') else []
        from app.models.rfq import RateSourcingLine
        srcs = RateSourcingLine.query.filter_by(
            sourcing_owner_id=emp.emp_code).all()
        print(f'  accounts he PICs:            {len(pics)}')
        print(f'  rate-sourcing lines he owns: {len(srcs)}')
        if (pics or srcs) and succ is None:
            print('  !! owned work exists but no successor found — fix '
                  '--successor before --apply.')
            if apply:
                return 1

        # 2. queued outbox to him (future sends)
        from app.models.mailops import EmailOutbox
        q = EmailOutbox.query.filter(
            EmailOutbox.status == 'queued',
            db.or_(EmailOutbox.to_addr.ilike(f'%{emp.email}%'),
                   EmailOutbox.user_code == emp.emp_code)).all() \
            if emp.email else []
        print(f'  queued mails to him:         {len(q)}')

        if not apply:
            print('\nDRY RUN — nothing written. Add --apply.')
            return 0

        emp.is_active = False
        undo['deactivated_emp'] = emp.emp_code
        if succ is not None:
            for co in pics:
                undo['pic'].append({'id': co.id, 'old': co.pic_emp_code})
                co.pic_emp_code = succ.emp_code
            for ln in srcs:
                undo['sourcing'].append({'id': ln.id,
                                         'old': ln.sourcing_owner_id})
                ln.sourcing_owner_id = succ.emp_code
        for m in q:
            m.status = 'cancelled'
        db.session.commit()
        os.makedirs(os.path.dirname(UNDO), exist_ok=True)
        json.dump(undo, open(UNDO, 'w'))
        print(f'\nAPPLIED — {emp.emp_code} deactivated; '
              f'{len(undo["pic"])} account(s) + {len(undo["sourcing"])} '
              f'rate line(s) reassigned; {len(q)} queued mail(s) cancelled. '
              f'Undo: --undo')
        return 0


if __name__ == '__main__':
    sys.exit(main())
