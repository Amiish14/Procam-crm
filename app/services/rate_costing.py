"""Landed cost of a vendor's quote in INR, so vendors quoting in different
currencies compare like-for-like (CRM-RSA-01).

all-in (INR) = base rate x line units, converted to INR
             + each confirmed surcharge, converted to INR
Conversion uses the CRM's Exchange Rates master (lead_value.fx_rate). A
currency with no rate set cannot be converted; it is reported so the desk
knows the all-in is incomplete rather than wrong. The base rate is per unit
(the vendor quotes per container); surcharges are taken as quoted.
"""
from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation


def _dec(v):
    try:
        return Decimal(str(v))
    except (InvalidOperation, TypeError, ValueError):
        return None


def surcharges_of(pick):
    """The confirmed structured surcharges on a pick, as a list of dicts."""
    try:
        data = json.loads(pick.surcharges_json or '[]')
        return data if isinstance(data, list) else []
    except Exception:
        return []


def landed_inr(pick, units=1):
    """Return a dict: base_inr, surcharges_inr, all_in_inr (Decimal or None),
    and fx_missing (currencies with no rate). None all_in means it could not
    be fully converted."""
    from app.services import lead_value
    units = units or 1
    out = {'base_inr': None, 'surcharges_inr': Decimal('0'),
           'all_in_inr': None, 'fx_missing': []}
    missing = []

    base = _dec(pick.rate_amount)
    base_inr = None
    if base is not None:
        fx = lead_value.fx_rate(pick.rate_currency or 'INR')
        if fx is None:
            missing.append((pick.rate_currency or '').upper() or '?')
        else:
            base_inr = base * fx * Decimal(int(units))
    out['base_inr'] = base_inr

    surch_total = Decimal('0')
    surch_ok = True
    for s in surcharges_of(pick):
        amt = _dec(s.get('amount'))
        if amt is None:
            continue
        cur = (s.get('currency') or '').upper() or 'INR'
        fx = lead_value.fx_rate(cur)
        if fx is None:
            surch_ok = False
            if cur not in missing:
                missing.append(cur)
            continue
        # A per-container/per-unit surcharge is multiplied by the line units;
        # a per-shipment one is charged once. Default to per_unit.
        mult = Decimal(int(units)) if (s.get('basis') or 'per_unit') \
            == 'per_unit' else Decimal('1')
        surch_total += amt * fx * mult
    out['surcharges_inr'] = surch_total

    # An all-in is only honest when every piece converted.
    if base_inr is not None and surch_ok:
        out['all_in_inr'] = base_inr + surch_total
    out['fx_missing'] = missing
    return out
