"""Read a vendor's free-form rate reply into structured fields (CRM-RSA-01).

A carrier can reply in any shape — a sentence, a table, a forwarded quote,
with the rate inline or buried under surcharges. Rules cannot cope with "any
format", so this is where a model reads the text and PROPOSES the numbers:
base rate, currency, all-in, surcharges, validity, transit, remarks.

Hard rules, like the rest of the rate-sourcing design:
  * This NEVER decides anything. It returns a suggestion the desk confirms
    or edits on the Compare screen; nothing it produces is applied to a
    client quote without a person.
  * Routing (which RFQ/vendor a reply belongs to) is NOT its job — that stays
    deterministic in rate_reply, on the RFQ reference and the sender address.
  * Failure is not an error: no key, no flag, a timeout, malformed JSON — all
    return None and the desk keys the rate by hand, exactly as before.

Off unless RATE_EXTRACT_AI is on AND a key exists. Mirrors the lead-intake
model plumbing (Groq first, then Anthropic); no vendor name ever reaches a
screen (the caller shows the fields under neutral wording).
"""
from __future__ import annotations

import json
import os
import re

_TIMEOUT = float(os.environ.get('RATE_EXTRACT_AI_TIMEOUT', '20'))
# Enough for a full structured read — base + many surcharges (each with a
# basis) + validity + transit + remarks — to finish without being cut off.
# A truncated answer drops the last surcharges and the confidence field.
_MAX_TOKENS = 1200
_MAX_BODY = 6000

_PROMPT = """You read one email that a freight/shipping vendor sent in reply \
to a rate request, and pull out the commercial numbers.

The email can be in ANY format — prose, a table, bullet points, a forwarded \
quote. Extract only what is actually stated; never invent a figure.

Answer with JSON only, exactly these keys:
{
  "base_rate": number or null,          // the main quoted rate, number only
  "currency": "USD"/"EUR"/"INR"/... or null,
  "unit": "per container"/"per 20ft"/"per 40ft"/"per shipment"/"lumpsum"/... or null,
  "surcharges": [ {"name": "BAF", "amount": number, "currency": "USD",
                   "basis": "per_unit" or "per_shipment"} ],  // [] if none
  "all_in": number or null,             // total incl. surcharges if the vendor gives one
  "validity": "as written, e.g. 15 days / till 31 Dec" or null,
  "valid_until": "YYYY-MM-DD" or null,  // the LAST day the rate is valid, ONLY if a concrete date is given (not '15 days')
  "transit_time": "as written, e.g. 14 days" or null,
  "remarks": "anything important in under 20 words" or null,
  "confidence": 0-100                   // how sure you are of base_rate + currency
}

For each surcharge, set "basis": "per_unit" when it is charged per container / per \
vehicle / per unit (THC, BAF, ISPS and most line charges usually are), or \
"per_shipment" when it is charged once per booking / BL (documentation, BL fee, \
seal, courier). If unsure, use "per_unit".

If the email quotes no rate at all, set base_rate null and confidence low."""


def is_enabled():
    """Off unless switched on and a key exists."""
    if (os.environ.get('RATE_EXTRACT_AI') or 'off').lower() not in (
            'on', 'true', '1', 'yes'):
        return False
    return bool(os.environ.get('GROQ_API_KEY')
                or os.environ.get('ANTHROPIC_API_KEY'))


def body_text(raw_email):
    """Plain text of a stored inbound email, or '' — guarded. Reads the .eml
    at storage_path and prefers the text/plain part, falling back to a crude
    de-tag of text/html."""
    try:
        path = getattr(raw_email, 'storage_path', None)
        if not path or not os.path.exists(path):
            return ''
        import email
        from email import policy
        with open(path, 'rb') as fh:
            msg = email.message_from_binary_file(fh, policy=policy.default)
        text = ''
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == 'text/plain':
                    text = part.get_content()
                    break
            if not text:
                for part in msg.walk():
                    if part.get_content_type() == 'text/html':
                        text = _strip_html(part.get_content())
                        break
        else:
            raw = msg.get_content()
            text = (_strip_html(raw)
                    if msg.get_content_type() == 'text/html' else raw)
        return (text or '')[:_MAX_BODY]
    except Exception:
        return ''


def _strip_html(html):
    text = re.sub(r'(?is)<(script|style).*?</\1>', ' ', html or '')
    text = re.sub(r'(?s)<[^>]+>', ' ', text)
    text = re.sub(r'&nbsp;', ' ', text)
    return re.sub(r'\s+\n', '\n', text).strip()


def extract(text):
    """Structured reading of the reply, or None. Never raises."""
    if not is_enabled():
        return None
    body = (text or '').strip()
    if not body:
        return None
    try:
        raw, _model = _ask(body[:_MAX_BODY])
    except Exception:
        return None
    return _parse(raw)


def _parse(raw):
    m = re.search(r'\{[\s\S]*\}', raw or '')
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    def _num(v):
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return float(v)
        try:
            return float(str(v).replace(',', '').strip())
        except Exception:
            return None

    surch = []
    for s in (data.get('surcharges') or []):
        if isinstance(s, dict):
            basis = str(s.get('basis') or '').strip().lower()
            if basis not in ('per_unit', 'per_shipment'):
                basis = 'per_unit'
            surch.append({'name': str(s.get('name') or '')[:40],
                          'amount': _num(s.get('amount')),
                          'currency': str(s.get('currency') or '')[:8] or None,
                          'basis': basis})
    vu = str(data.get('valid_until') or '').strip()[:10]
    try:
        from datetime import datetime as _dt
        vu = _dt.strptime(vu, '%Y-%m-%d').date().isoformat() if vu else None
    except ValueError:
        vu = None
    out = {
        'base_rate': _num(data.get('base_rate')),
        'currency': (str(data.get('currency') or '').strip().upper()[:8]
                     or None),
        'unit': (str(data.get('unit') or '').strip()[:40] or None),
        'surcharges': surch,
        'all_in': _num(data.get('all_in')),
        'validity': (str(data.get('validity') or '').strip()[:80] or None),
        'valid_until': vu,
        'transit_time': (str(data.get('transit_time') or '').strip()[:60]
                         or None),
        'remarks': (str(data.get('remarks') or '').strip()[:200] or None),
    }
    try:
        out['confidence'] = max(0, min(100, int(data.get('confidence') or 0)))
    except Exception:
        out['confidence'] = 0
    return out


def _ask(text):
    if os.environ.get('GROQ_API_KEY'):
        return _ask_groq(text)
    return _ask_anthropic(text)


def _ask_groq(text):
    from openai import OpenAI
    model = (os.environ.get('RATE_EXTRACT_AI_MODEL')
             or os.environ.get('EMAIL_AI_MODEL_GROQ')
             or 'llama-3.3-70b-versatile')
    client = OpenAI(api_key=os.environ['GROQ_API_KEY'],
                    base_url='https://api.groq.com/openai/v1',
                    timeout=_TIMEOUT)

    def call(strict):
        kw = {'response_format': {'type': 'json_object'}} if strict else {}
        resp = client.chat.completions.create(
            model=model, temperature=0, max_tokens=_MAX_TOKENS,
            messages=[{'role': 'system', 'content': _PROMPT},
                      {'role': 'user', 'content': text}],
            **kw)
        _record_spend(getattr(getattr(resp, 'usage', None),
                              'total_tokens', 0))
        choice = resp.choices[0]
        # A cut-off answer gives incomplete JSON (missing surcharges and the
        # confidence field). Treat it as a failed read, not a partial one.
        if getattr(choice, 'finish_reason', None) == 'length':
            raise RuntimeError('rate_extract: truncated response')
        return choice.message.content

    try:
        return call(strict=True), model
    except Exception as exc:
        if 'json_validate_failed' not in str(exc):
            raise
        return call(strict=False), model


def _ask_anthropic(text):
    import anthropic
    model = (os.environ.get('RATE_EXTRACT_AI_MODEL')
             or 'claude-haiku-4-5-20251001')
    client = anthropic.Anthropic(api_key=os.environ['ANTHROPIC_API_KEY'],
                                 timeout=_TIMEOUT)
    msg = client.messages.create(
        model=model, max_tokens=_MAX_TOKENS, temperature=0,
        system=_PROMPT, messages=[{'role': 'user', 'content': text}])
    if getattr(msg, 'stop_reason', None) == 'max_tokens':
        raise RuntimeError('rate_extract: truncated response')
    out = ''.join(b.text for b in msg.content if hasattr(b, 'text'))
    usage = getattr(msg, 'usage', None)
    _record_spend((getattr(usage, 'input_tokens', 0) or 0)
                  + (getattr(usage, 'output_tokens', 0) or 0))
    return out, model


def _record_spend(tokens):
    try:
        from email_ingest import ai_budget
        ai_budget.record(int(tokens or 0))
    except Exception:
        pass
