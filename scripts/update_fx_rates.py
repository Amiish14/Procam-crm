"""Fetch today's USD and EUR rates (INR per unit) and update the CRM's
Exchange Rates master. Meant to run daily so quotes convert at a current
rate. Leads/quotes already saved keep the rate they were converted at
(lead_value.set_rate records history), so refreshing never moves old figures.

    .venv/bin/python scripts/update_fx_rates.py            # fetch and apply
    .venv/bin/python scripts/update_fx_rates.py --check    # fetch and print only

Reads from public, no-key FX sources (ECB-based frankfurter.app, then
open.er-api.com as a fallback). If neither is reachable from this host
(egress allow-list), it writes nothing and says so — the last good rate
stays in place.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

from app import app                                          # noqa: E402

ACTOR = 'AUTO-FX'
TIMEOUT = 15

# Each entry: a URL builder for a currency, and how to pull INR-per-unit out.
SOURCES = [
    (lambda c: 'https://api.frankfurter.app/latest?from=%s&to=INR' % c,
     lambda j: (j.get('rates') or {}).get('INR')),
    (lambda c: 'https://open.er-api.com/v6/latest/%s' % c,
     lambda j: (j.get('rates') or {}).get('INR')),
]


def fetch_inr_per(currency):
    """INR per one unit of `currency` from the first source that answers."""
    import requests
    for build_url, pick in SOURCES:
        url = build_url(currency)
        try:
            resp = requests.get(url, timeout=TIMEOUT)
            resp.raise_for_status()
            val = pick(resp.json())
            if val and float(val) > 0:
                host = url.split('//', 1)[1].split('/', 1)[0]
                return float(val), host
        except Exception:
            continue
    return None, None


def main():
    apply = '--check' not in sys.argv
    print('Exchange Rates update — %s' % ('APPLY' if apply else 'CHECK only'))
    rc = 0
    with app.app_context():
        from app.services import lead_value
        for cur in ('USD', 'EUR'):
            rate, host = fetch_inr_per(cur)
            if rate is None:
                print('  %s: could not fetch — host not reachable from this '
                      'server (egress allow-list?). Left unchanged.' % cur)
                rc = 1
                continue
            print('  %s: INR %.4f  (source %s)' % (cur, rate, host))
            if apply:
                try:
                    lead_value.set_rate(cur, round(rate, 4), actor=ACTOR)
                except Exception as exc:                       # noqa: BLE001
                    print('     !! could not save: %s' % exc)
                    rc = 1
        if apply and rc == 0:
            print('Applied. Leads already saved keep the rate they were '
                  'converted at.')
        elif not apply:
            print('Dry run — nothing written.')
    return rc


if __name__ == '__main__':
    sys.exit(main())
