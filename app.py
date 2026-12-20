# ============================================================
#  PROCAM CRM — Flask Application
#  Version 3.0  |  Ready for Render / PRERNA-stack hosting
# ============================================================

from flask import (Flask, render_template, render_template_string, request,
                   jsonify, session, redirect, url_for, abort, g)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFError, CSRFProtect, generate_csrf
from werkzeug.exceptions import HTTPException, InternalServerError
from flask_talisman import Talisman
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy import UniqueConstraint, Index
from datetime import datetime, date, timedelta
import os, json, re, io, difflib, secrets, threading

# Load .env before any os.environ reads — ensures CLI scripts and gunicorn
# share the same DATABASE_URL / SECRET_KEY / ADMIN_INITIAL_PASSWORD etc.
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'))
except Exception:
    pass

# ─── Workflow stages (matches approved Opportunity workflow diagram) ────────
# New Opportunity → Qualified → Proposal Due → Negotiation Due →
# Decision Taken → Won  (Won triggers PM handoff)
# At any Decision point a deal can also go to Lost / On Hold / Not Interested.

# ProConnect Opportunity stages — used AFTER a Lead reaches
# 'RFQ Generated' and is converted into an Opportunity.
OPP_STAGES_PIPELINE = ['Qualification', 'Needs Analysis',
                        'Proposal Sent', 'Negotiation']
OPP_STAGES_TERMINAL = ['Closed Won', 'Closed Lost']
OPP_STAGES_ALL      = OPP_STAGES_PIPELINE + OPP_STAGES_TERMINAL
OPP_STAGE_NEXT = {
    'Qualification':   'Needs Analysis',
    'Needs Analysis':  'Proposal Sent',
    'Proposal Sent':   'Negotiation',
    'Negotiation':     'Closed Won',
}
# Common Indian states — used in the Company + Lead state dropdown.
STATE_LIST = [
    'Andhra Pradesh', 'Arunachal Pradesh', 'Assam', 'Bihar', 'Chhattisgarh',
    'Goa', 'Gujarat', 'Haryana', 'Himachal Pradesh', 'Jharkhand',
    'Karnataka', 'Kerala', 'Madhya Pradesh', 'Maharashtra', 'Manipur',
    'Meghalaya', 'Mizoram', 'Nagaland', 'Odisha', 'Punjab', 'Rajasthan',
    'Sikkim', 'Tamil Nadu', 'Telangana', 'Tripura', 'Uttar Pradesh',
    'Uttarakhand', 'West Bengal',
    'Delhi', 'Jammu and Kashmir', 'Ladakh', 'Chandigarh',
    'Puducherry', 'Andaman and Nicobar Islands', 'Dadra and Nagar Haveli',
    'Daman and Diu', 'Lakshadweep',
]
# Reasons captured when a Lead / Opportunity is Lost
# The reasons offered when a lead is lost (decision 21 Oct 2026, E3):
# five standard reasons plus Other with a written explanation. Older
# values stay on the records that carry them and in the dashboard
# filter (LOST_REASONS below); they are just no longer offered.
LOSS_REASONS = [
    'Price too high',
    'Lost to competitor',
    'Client dropped project',
    'No Response',
    'Scope not in our service',
    'Other',
]

app = Flask(__name__)
# ProxyFix honours X-Forwarded-Prefix set by nginx (see hub/nginx-procamlogitech.conf)
# so url_for() emits /CRM-prefixed URLs when we're proxied.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

# Belt-and-braces: even if ProxyFix's X-Forwarded-Prefix handling misfires,
# force SCRIPT_NAME from the URL_PREFIX env var so url_for() always emits
# the /CRM-prefixed URL. Without this, Flask redirects can end up bare-path
# ("/login") and nginx 404s them.
def _strip_url_prefix(path, prefix):
    """PATH_INFO with the proxy's own location prefix taken off.

    Only an exact match, or the prefix followed by "/", is stripped.
    `/crm2` is a real route that starts with the same four letters as
    `/CRM`, and taking a prefix off a path that merely begins with the
    same characters would route it to nothing.

    Case-sensitive, because the nginx `location /CRM/` that puts the
    prefix there is case-sensitive: a request for `/crm/` never
    reaches this application, so quietly accepting it here would
    answer for a URL that does not exist.
    """
    prefix = (prefix or '').rstrip('/')
    if not prefix or not path:
        return path
    if path == prefix:
        return '/'
    if path.startswith(prefix + '/'):
        return path[len(prefix):]
    return path


_url_prefix = (os.environ.get('URL_PREFIX') or '').rstrip('/')
if _url_prefix:
    _inner_app = app.wsgi_app

    # CRM-FINAL-CLOSEOUT-01 §8 — /CRM/ answered 404.
    #
    # SCRIPT_NAME is forced below so url_for() emits /CRM-prefixed
    # links, but Werkzeug routes on PATH_INFO. Where nginx passes the
    # request through without stripping its location prefix, PATH_INFO
    # arrives as "/CRM/" and there is no rule for it, so the one URL
    # printed on the hub tile, in the signature blocks and in every
    # release note was the one URL that did not work. Deeper paths
    # survived because people reach them from a link the app itself
    # rendered, which already carries the prefix twice over.
    #
    # Stripping here rather than in nginx because the app is the half
    # that knows its own routes, and a conf change is a separate
    # deploy on a box that serves the TMS from the same file.
    #
    def _force_script_name(environ, start_response):
        environ['SCRIPT_NAME'] = _url_prefix
        raw = environ.get('PATH_INFO') or ''
        fixed = _strip_url_prefix(raw, _url_prefix)
        if fixed != raw:
            environ['PATH_INFO'] = fixed
        return _inner_app(environ, start_response)
    app.wsgi_app = _force_script_name
# ── Logging ──────────────────────────────────────────────────────────
# Flask attaches a stderr handler but leaves the logger at NOTSET, so it
# inherits root's WARNING. Errors and warnings reached journald; every
# app.logger.info did not — including the "lead_delete lid=… by=… reason=…"
# line that is the only record a lead deletion leaves. 571 leads have been
# deleted with that line silently discarded.
#
# Setting the level is the whole fix; the handler was never missing.
import logging as _logging                                    # noqa: E402

app.logger.setLevel(
    getattr(_logging, os.environ.get('LOG_LEVEL', 'INFO').upper(),
            _logging.INFO))

app.secret_key = os.environ.get('SECRET_KEY') or secrets.token_hex(32)
if not os.environ.get('SECRET_KEY'):
    # A per-process random key means every gunicorn worker signs sessions
    # and CSRF tokens differently, and every restart logs everyone out.
    app.logger.warning('SECRET_KEY is not set — using a random per-process '
                       'key. Set it in .env before running in production.')
db_url = os.environ.get('DATABASE_URL', 'sqlite:///procam_crm.db')
if db_url.startswith('postgres://'):
    db_url = db_url.replace('postgres://', 'postgresql://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = db_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# v2026-09-01 — SECURITY: default Secure=True; only local dev may override.
app.config['SESSION_COOKIE_SECURE'] = (
    os.environ.get('SESSION_COOKIE_SECURE', 'true').strip().lower() == 'true'
)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
from datetime import timedelta as _td
app.config['PERMANENT_SESSION_LIFETIME'] = _td(hours=8)
app.config['MAX_CONTENT_LENGTH'] = 20 * 1024 * 1024   # 20 MB
# URL_PREFIX lets the app-side templates render CRM-prefixed asset URLs even
# outside of a request context (e.g. when computing an email link).
# An empty URL_PREFIX used to become an empty APPLICATION_ROOT, which gives
# the session cookie "Path=" — browsers then scope it to the folder of the
# request that set it, so a session refreshed by one /api/... call was not
# sent to another. Unset and empty both mean the site root.
app.config['APPLICATION_ROOT'] = os.environ.get('URL_PREFIX') or '/'

# v2026-09-04 — Make `app.py` also act as the parent package for the
# sibling `app/` directory, so `from app.models.rbac import Role`
# resolves correctly while `from app import db, Company, ...` keeps
# working for the ~30 scripts and presales/* modules that already use it.
# Trick: adding __path__ to a module makes Python treat it as a package.
__path__ = [os.path.join(os.path.dirname(os.path.abspath(__file__)), 'app')]

# The stage lists live here, below __path__, and not at the top of
# the file: until that line runs, `app` is this module and not a
# package, so `from app.services import ...` cannot resolve. Every
# other app.services import in this file is deferred inside a
# function for the same reason.
# ── one stage list ───────────────────────────────────────────────────
# Until 25 October there were three, and they disagreed.
# `stage_map.JOURNEY` drew the line on the lead page;
# `STAGES_PIPELINE` decided which leads `sales_rules.open_leads()`
# considers open; `LEGACY_STAGE_MAP` quietly rewrote stage names on
# save. "New Opportunity" was a journey stage in the first, absent
# from the second and legacy in the third — so 156 live leads sat on
# a stage the CRM's own definition of "open" excluded, invisible to
# the Workbench, the cockpit and every value report.
#
# JOURNEY is now the source. Everything below derives from it, so
# adding a stage is one edit in one file.
from app.services import stage_map as _stage_map        # noqa: E402

STAGES_TERMINAL = list(_stage_map.TERMINAL)
STAGES_PIPELINE = [s for s in _stage_map.JOURNEY
                   if s not in STAGES_TERMINAL]
STAGES_ALL      = STAGES_PIPELINE + STAGES_TERMINAL
# The stages a person may *choose* and the stages a lead can be
# *sitting on* are not the same list. STAGES_PIPELINE is the first:
# the journey, for dropdowns and for the order a funnel is drawn in.
# STAGES_OPEN is the second, and it is what "open" means in a count:
# the journey's open stages plus the three retired names that fold
# onto them, which 300-odd leads still carry because nothing has
# saved them since the names changed. Counting those as closed was
# the same shape of bug as the 156 "New Opportunity" leads above,
# one layer down.
STAGES_OPEN     = STAGES_PIPELINE + list(_stage_map.OPEN_ALIASES)
# Each stage's successor, read off the journey in order. Direct
# Quoted/Under Negotiation → Won and any-stage → Lost / On Hold /
# Not Interested remain allowed via api_lead_decision().
STAGE_NEXT = {a: b for a, b in zip(_stage_map.JOURNEY,
                                   _stage_map.JOURNEY[1:])}
# Stages that can jump straight to a terminal Won without going through
# Under Negotiation (spec Part A1 — "some customers award without formal
# negotiation").
STAGE_DIRECT_WIN = {'Quoted', 'Under Negotiation'}
# Legacy stage names → stages on the journey. Applied automatically
# when a lead's stage doesn't match STAGES_ALL.
#
# "New Opportunity" is no longer here: it is a journey stage in its
# own right, and mapping it to Call Done is what moved 156 leads
# backwards on save. The three stages the journey folds away —
# Profile Sent, Appointment, Visit Done — come from stage_map.ALIASES
# rather than being written out again, so the two can never drift.
LEGACY_STAGE_MAP = {
    'Pre-Sales':        'New',
    'Qualified':        'Call Done',
    'Proposal Due':     'Business Discussion',
    'Negotiation Due':  'Business Discussion',
    'Decision Taken':   'RFQ Generated',
    **_stage_map.ALIASES,
}
# What a person may choose when closing a lead. "Not Interested"
# was removed on 25 October: it is Lost with a reason, and leaving
# it on the screen is why three more leads were filed under it in
# the three days after R2 converted the previous 1,212.
DECISION_OUTCOMES = [s for s in ('Won', 'Lost', 'On Hold')
                     if not _stage_map.retired(s)]

db = SQLAlchemy(app)

# In-memory limits are per gunicorn worker. RATELIMIT_STORAGE_URI (for
# example redis://127.0.0.1:6379/1) shares them across workers.
limiter = Limiter(app=app, key_func=get_remote_address,
                  default_limits=[],
                  storage_uri=os.environ.get('RATELIMIT_STORAGE_URI')
                  or 'memory://')

csrf = CSRFProtect(app)
app.config['WTF_CSRF_TIME_LIMIT'] = 3600
app.config['WTF_CSRF_SSL_STRICT'] = True
app.config['WTF_CSRF_HEADERS'] = ['X-CSRFToken', 'X-CSRF-Token']

@app.after_request
def _set_csrf_cookie(response):
    try:
        response.set_cookie(
            'csrf_token',
            generate_csrf(),
            secure=app.config.get('SESSION_COOKIE_SECURE', True),
            httponly=False,
            samesite='Lax',
            path=app.config.get('APPLICATION_ROOT', '/'),
        )
    except Exception:
        pass
    return response


# ─────────────────── ERRORS UNDER /api ARE JSON ───────────────────
#
# Until this existed, every error under /api returned Flask's HTML error
# page. A front-end calling response.json() on it threw
#   SyntaxError: Unexpected token '<', "<!doctype "... is not valid JSON
# and, because the promise rejected, the button appeared to do nothing.
# That is how the Academy self-checks were dead: CSRFProtect rejected the
# POST with a 400 HTML page long before the handler ran, and the page had
# no way to say so.
#
# The specific bug is fixed at both ends, but this is the guard: any
# future 4xx or 5xx on an API path answers in the shape the caller asked
# for. Pages are untouched — access_denied.html and the ordinary error
# pages render exactly as before.

def _api_request():
    """Whether this caller is expecting JSON rather than a page."""
    try:
        return ('/api/' in (request.path or '')
                or (request.args.get('format') or '') == 'json'
                or request.headers.get('X-Requested-With') == 'XMLHttpRequest')
    except Exception:
        return False


@app.errorhandler(CSRFError)
def _csrf_error(e):
    """The commonest cause of an HTML body where JSON was expected.

    Named separately from the generic handler so the message can say what
    to do — a missing token is nearly always a stale page or a fetch that
    forgot the header, and "try again" is the right advice for both.
    """
    if _api_request():
        return jsonify(ok=False, code='csrf',
                       error='Your session token has expired or was '
                             'missing. Refresh the page and try again.'), 400
    return render_template_string(
        '<h1>Session expired</h1><p>Refresh the page and try again.</p>'), 400


@app.errorhandler(HTTPException)
def _http_error(e):
    # Registered explicitly and also reached through _unhandled_error
    # below, which routes HTTPException here. Either alone would do the
    # job — the explicit registration is kept so the intent survives a
    # Flask change to how handlers are looked up.
    if _api_request():
        return jsonify(ok=False, code=e.code,
                       error=(e.description or e.name)), e.code
    return e                      # pages keep their existing rendering


@app.errorhandler(Exception)
def _unhandled_error(e):
    if isinstance(e, HTTPException):
        return _http_error(e)
    app.logger.exception('unhandled error on %s', getattr(request, "path", "?"))
    # The message below says nothing was changed; make it true for
    # anything flushed but not committed before the failure.
    try:
        db.session.rollback()
    except Exception:
        pass
    if _api_request():
        return jsonify(ok=False, code=500,
                       error='Something went wrong. Nothing was changed.'), 500
    return InternalServerError()


Talisman(app,
         force_https=False,   # nginx already handles this
         strict_transport_security=True,
         strict_transport_security_max_age=63072000,
         strict_transport_security_include_subdomains=True,
         session_cookie_secure=True,
         frame_options='DENY',
         referrer_policy='strict-origin-when-cross-origin',
         # Enforced. The policy lists every origin the pages actually load
         # from (Chart.js and SheetJS from cdnjs, Google Fonts, the Procam
         # logo) — it was report-only while its reports went nowhere, so
         # it had been blocking nothing, and would have broken the charts
         # if switched on as it stood. 'unsafe-inline' stays for scripts
         # and styles: the templates carry about a thousand inline
         # handlers, and moving them is a rewrite, not a hardening. What
         # enforcement adds: no script from any other origin, no plugin
         # objects, no <base> hijack, no form posting elsewhere, no
         # framing. CSP_MODE=report-only switches back without a deploy.
         content_security_policy={
             'default-src': "'self'",
             'script-src':  ["'self'", "'unsafe-inline'",
                             'https://cdnjs.cloudflare.com'],
             'style-src':   ["'self'", "'unsafe-inline'", 'https://fonts.googleapis.com', 'https://rsms.me'],
             'font-src':    ["'self'", 'data:', 'https://fonts.gstatic.com', 'https://rsms.me'],
             'img-src':     ["'self'", 'data:', 'blob:',
                             'https://www.procamlogistics.com'],
             'connect-src': "'self'",
             'worker-src':  "'self'",
             'manifest-src': "'self'",
             'object-src':  "'none'",
             'base-uri':    "'self'",
             'form-action': "'self'",
             'frame-ancestors': "'none'",
         },
         content_security_policy_report_only=(
             (os.environ.get('CSP_MODE') or 'enforce').lower()
             == 'report-only'),
         # The CRM uses the clipboard and file inputs. The camera is
         # allowed for the CRM's OWN pages only (CRM-UI-01 Stage 5: the
         # full-screen card scan); no other origin and no frame can use
         # it. Microphone, location, payment and USB stay off.
         permissions_policy={
             'camera': '(self)', 'microphone': '()', 'geolocation': '()',
             'payment': '()', 'usb': '()', 'interest-cohort': '()',
         },
         # Under /CRM the bare path reached nginx's root, not this app,
         # so no violation report ever arrived.
         content_security_policy_report_uri=(
             (os.environ.get('URL_PREFIX') or '').rstrip('/')
             + '/api/csp-report'),
)

@app.after_request
def _extra_security_headers(resp):
    # A page opened from the CRM cannot reach back into it through
    # window.opener, and CRM responses are not embeddable elsewhere.
    resp.headers.setdefault('Cross-Origin-Opener-Policy', 'same-origin')
    resp.headers.setdefault('Cross-Origin-Resource-Policy', 'same-origin')
    if _api_request():
        # API answers carry records; no shared or browser cache keeps them.
        resp.headers.setdefault('Cache-Control', 'no-store')
    return resp


@app.route('/api/csp-report', methods=['POST'])
@csrf.exempt
@limiter.limit("30/minute")
def csp_report():
    try:
        app.logger.warning('CSP-VIOLATION %s', (request.get_json(force=True, silent=True) or {}))
    except Exception:
        pass
    return ('', 204)

# Ensure the email-lead attachment storage directory exists. Overridable via
# EMAIL_INGEST_STORAGE_ROOT so local dev doesn't have to write to /var/www.
EMAIL_INGEST_STORAGE_ROOT = os.environ.get(
    'EMAIL_INGEST_STORAGE_ROOT', '/var/www/procam-crm/uploads/email_leads'
)
try:
    os.makedirs(EMAIL_INGEST_STORAGE_ROOT, exist_ok=True)
except Exception:
    # Non-fatal — file writes will fail later with a clearer error if the
    # dir truly isn't writable (e.g. running locally without perms).
    pass

# Simple in-process lock — the Opportunity numbering sequence is generated
# server-side and we want to serialise concurrent number requests within a
# single gunicorn worker. Between workers, the DB unique-constraint is the
# ultimate guard (see Opportunity.opp_number below).
_opp_lock = threading.Lock()

# ─────────────────── MODELS ───────────────────

class Employee(db.Model):
    __tablename__ = 'employees'
    id            = db.Column(db.Integer, primary_key=True)
    emp_code      = db.Column(db.String(20), unique=True, nullable=False)   # Used as username
    name          = db.Column(db.String(100), nullable=False)
    email         = db.Column(db.String(120), unique=True)
    mobile        = db.Column(db.String(20))
    department    = db.Column(db.String(60))   # Sales, Pre-Sales, Operations, Finance, Admin
    designation   = db.Column(db.String(80))
    vertical      = db.Column(db.String(60))   # Heavy Transport, PFM, Warehousing, Installation, Admin
    role          = db.Column(db.String(20), default='user')  # admin | sales | presales | user
    password_hash = db.Column(db.String(256))
    must_change_pw= db.Column(db.Boolean, default=True)  # Force change on first login
    is_active     = db.Column(db.Boolean, default=True)
    joined_on     = db.Column(db.Date, default=date.today)
    industries    = db.Column(db.Text, default='[]')   # JSON list
    # Dashboard-v2 hierarchy: is_vertical_head marks a manager;
    # vertical_head_id names the manager they report to (may be null for
    # admins / top-of-tree). Enables role-scoped drill-down without
    # inventing a separate teams table.
    is_vertical_head = db.Column(db.Boolean, default=False)
    # The super admin owns the Access Control matrix and always sees the
    # whole company.  Deliberately a column, not a permission: it cannot be
    # granted or revoked through the matrix, so nobody can promote
    # themselves and the owner cannot be locked out.
    is_super_admin   = db.Column(db.Boolean, default=False)
    vertical_head_id = db.Column(db.Integer, db.ForeignKey('employees.id'),
                                 nullable=True)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
    # Sessions carry the version they were issued under; bumping it ends
    # every other session (password reset, deactivation, "sign out
    # everywhere"). Sessions from before the column existed read as 0.
    session_version = db.Column(db.Integer, default=0)
    # Consecutive failed sign-ins, and the lock they lead to.
    failed_logins   = db.Column(db.Integer, default=0)
    locked_until    = db.Column(db.DateTime)
    # An administrator-issued temporary password stops working after this.
    temp_password_expires_at = db.Column(db.DateTime)
    # LEFT THE COMPANY, which is not the same fact as `is_active`.
    # is_active false means "cannot sign in", and it is used for a
    # suspension, a long leave and a leaver alike -- so nothing could
    # tell them apart, and the Employee Master's Activate button would
    # happily put a departed person back into every picker. This date
    # is the durable answer: set once, by `app/services/leavers.py`,
    # and reactivation refuses while it is set.
    left_on   = db.Column(db.Date, nullable=True)
    left_note = db.Column(db.String(200))

    def set_password(self, pw):
        self.password_hash = generate_password_hash(pw)

    def check_password(self, pw):
        return check_password_hash(self.password_hash, pw)

    def to_dict(self):
        return {
            'id': self.id, 'emp_code': self.emp_code, 'name': self.name,
            'email': self.email, 'mobile': self.mobile,
            'department': self.department, 'designation': self.designation,
            'vertical': self.vertical, 'role': self.role,
            # Drives the manager-only navigation (Reports); mirrors the
            # server-side gate in app/reports_v2/routes.py.
            'is_vertical_head': bool(self.is_vertical_head),
            'is_super_admin': bool(self.is_super_admin),
            'must_change_pw': self.must_change_pw, 'is_active': self.is_active,
            # Two different facts, and the screens need both: an
            # inactive person may come back on Monday, a leaver may not.
            'has_left': bool(self.left_on),
            'left_on': str(self.left_on) if self.left_on else '',
            'left_note': self.left_note or '',
            'industries': json.loads(self.industries or '[]'),
            'joined_on': str(self.joined_on) if self.joined_on else ''
        }


def _lead_value_inr(lead):
    from app.services import lead_value
    v = lead_value.value_inr(lead)
    return float(v) if v is not None else None


def _lead_value_dict(lead):
    from app.services import lead_value
    return lead_value.to_dict(lead)


class Lead(db.Model):
    __tablename__ = 'leads'
    id               = db.Column(db.Integer, primary_key=True)
    source           = db.Column(db.String(30), default='manual')
    # `company` is the name as it arrived — from an email, an import or a
    # person typing.  It is kept during the transition to company_id so
    # nothing is lost, and because unmatched names still need displaying.
    company          = db.Column(db.String(200), nullable=False)
    # §7 — the real link to Company Master. Populated by
    # scripts/2026_09_12_link_companies.py; ambiguous names go to the §65
    # review queue rather than being guessed.
    company_id       = db.Column(db.Integer, db.ForeignKey('companies.id'),
                                 nullable=True, index=True)
    # §58 — soft delete. Archiving removes a lead from the active pipeline
    # while keeping it, and everything linked to it, for audit and history.
    # §54 makes this the normal action; permanent deletion is the exception.
    is_archived      = db.Column(db.Boolean, default=False, index=True)
    archived_at      = db.Column(db.DateTime)
    archived_by      = db.Column(db.String(20))
    archive_reason   = db.Column(db.String(200))
    # ── CRM-JUNK-DELETE-01 · "Delete – not relevant" ──────────────
    # Mail ingestion makes a lead of every message, so newsletters,
    # quarantine digests and a colleague's personal mail arrive as
    # "Unknown" at New Opportunity. Closing those as Lost is the only
    # action there has been, and it is the wrong one: they then sit in
    # the Lost reports and the win/loss ratio, which is a measurement
    # of sales made out of things that were never enquiries.
    #
    # This marks them deleted *for the reader* without destroying
    # anything — CRM-NO-DELETE-01 still holds, and its guard still
    # passes, because no row is removed. `is_archived` is set too, so
    # the twenty-six modules that already hide archived leads hide
    # these without being changed; `junk_deleted` is what tells a
    # junk item apart from an ordinary archive, and what the Admin bin
    # lists. Eligibility (§3) requires a lead nobody has worked, so a
    # restore can simply clear both.
    junk_deleted     = db.Column(db.Boolean, default=False, index=True)
    junk_deleted_at  = db.Column(db.DateTime)
    junk_deleted_by  = db.Column(db.String(20))
    #: One of junk_delete.REASONS — a code, not free text.
    junk_reason      = db.Column(db.String(60))
    #: The free text "Others" asks for, or the lead number a duplicate
    #: points at. Kept apart from the code so the bin can group.
    junk_reason_note = db.Column(db.String(400))

    # ── CRM-LEAD-FLOW-01 ──────────────────────────────────────────
    #: The mail thread this lead belongs to, normalised. One client
    #: thread used to become one lead per reply: Indo Tech
    #: Transformers made four on 19 October and three on the 22nd.
    #: Filled at intake; a reply whose thread is already here joins
    #: the lead instead of starting another.
    thread_key       = db.Column(db.String(200), index=True)

    #: Where this lead's work went when it turned out to be the same
    #: enquiry as another. The row stays — nothing is deleted — and
    #: says what happened to it.
    merged_into_id   = db.Column(db.Integer, index=True)

    #: Contacted's detail: Call done, Profile sent, Discussion,
    #: Appointment, Visit done. Six stages on the strip and the rest
    #: here, so the reports that count the old values keep working.
    sub_status       = db.Column(db.String(40))

    #: Whether this lead's owner has seen the new lead screen, so
    #: the "what has changed" banner is shown once. In the database
    #: rather than in the browser: a person uses two machines.
    popup_seen_by    = db.Column(db.Boolean, default=False)
    project          = db.Column(db.String(300))
    industry         = db.Column(db.String(100))
    cost_million     = db.Column(db.Float, default=0)
    products         = db.Column(db.Text)
    state            = db.Column(db.String(60))
    city             = db.Column(db.String(60))
    country          = db.Column(db.String(60), default='India')
    # Contact
    pic              = db.Column(db.String(100))
    designation_pic  = db.Column(db.String(100))
    email            = db.Column(db.String(120))
    phone            = db.Column(db.String(30))
    email2           = db.Column(db.String(120))
    phone2           = db.Column(db.String(30))
    linkedin         = db.Column(db.String(200))
    # Pipeline
    stage            = db.Column(db.String(40), default='New Opportunity', index=True)
    procam_vertical  = db.Column(db.String(60))
    # How the freight moves. Only Freight Forwarding asks for it — the
    # vertical used to carry the answer, back when Sea Freight and Air
    # Freight were verticals of their own and a forwarding job had to be
    # filed as one or the other. CRM-VERTICAL-MASTER-01 folded both into
    # Freight Forwarding, which is right (it is one team and one P&L) and
    # lost the distinction, which was not. It comes back here, where a
    # job can also be Multimodal — something the old pair of verticals
    # could not say at all.
    mode             = db.Column(db.String(20))
    # CRM-MAIL-2026-11-11 §3+§5. The customer has asked again and is
    # still waiting. `chasing_since` is when they first asked and were
    # not answered; `chase_count` is how many times. Both are written
    # by app/services/mail_chase.py from inbound mail and cleared when
    # we write back, which is what answering means.
    chasing_since    = db.Column(db.DateTime, index=True)
    chase_count      = db.Column(db.Integer, default=0)
    # Decision 21 Oct 2026 (B6). Where the cargo moves from and to, and
    # for warehousing and installation the site itself. Which of these
    # a manual entry must give depends on the vertical — see
    # app/services/lead_rules.py.
    origin           = db.Column(db.String(200))
    destination      = db.Column(db.String(200))
    site_location    = db.Column(db.String(200))
    # FF-COMMS-01 R2. The customer-side reference, allocated once at
    # enquiry and carried to every RFQ, quote and subject line after
    # it. The vendor side gets its own number — see app/services/crn.
    crn              = db.Column(db.String(24), unique=True, index=True)
    business_unit    = db.Column(db.String(5), index=True)
    assigned_to      = db.Column(db.String(100), index=True)   # emp_code — primary PIC
    assigned_name    = db.Column(db.String(100))
    # Secondary PIC — a monitor/backup, not a co-owner. Mirrors the
    # primary pair above rather than using crm_lead_members, because the
    # primary owner is a column: splitting the pair across a column and a
    # table would make every list view and the triage dashboard join for
    # a field they filter on.
    secondary_owner      = db.Column(db.String(100), index=True)
    secondary_owner_name = db.Column(db.String(100))
    followup_date    = db.Column(db.Date, index=True)
    notes            = db.Column(db.Text)
    history          = db.Column(db.Text)
    # Activity dates
    phone_call_date  = db.Column(db.Date)
    intro_mail_date  = db.Column(db.Date)
    meeting_date     = db.Column(db.Date)
    rfq_date         = db.Column(db.Date)
    # Opportunity link
    opp_number       = db.Column(db.String(30))
    opp_stage        = db.Column(db.String(40))
    opp_close_date   = db.Column(db.Date)
    opp_notes        = db.Column(db.Text)
    # Dashboard-v2: structured lost reason (one of LOSS_REASONS) + timestamp
    # of the moment the current stage was entered, used by pipeline-ageing
    # buckets. Both nullable so old rows keep working; migration backfills
    # stage_entered_at from updated_at.
    lost_reason      = db.Column(db.String(60))
    # What the two retired tasks used to ask for. `deal.lost.debrief`
    # and `competitor.log` were raised on every lost deal, 1,156 each,
    # and neither could ever be closed — one had no completion state
    # and the other waited on an opportunity state that does not
    # exist. Asking the question in the Lost dialog, where the person
    # already is and already knows the answer, gets it recorded at the
    # moment it is cheap; a task raised to go and find out later got
    # 2,312 rows and no answers.
    lost_to_competitor_id = db.Column(
        db.Integer, db.ForeignKey('competitor_masters.id'),
        nullable=True, index=True)
    debrief_note     = db.Column(db.Text)
    #: Why a lead was put on hold, in the words of whoever did it. The
    #: On Hold dialog has always collected this and sent it as
    #: `remarks`, and the decision route never read it — so the one
    #: thing that explains a paused deal was discarded at the moment
    #: somebody took the trouble to type it.
    hold_note        = db.Column(db.Text)
    stage_entered_at = db.Column(db.DateTime)
    # Tracking
    onboarded_date   = db.Column(db.Date, default=date.today)   # Date entered into system
    week_tag         = db.Column(db.String(20))
    email_sent_flag  = db.Column(db.String(100))
    created_at       = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    updated_at       = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, index=True)

    # ── v2026-08 · CRM enhancement pack ─────────────────────────────
    # Additional company / commercial fields — nullable so legacy rows
    # continue to load unchanged. See docs / migration script for details.
    website           = db.Column(db.String(200), nullable=True)
    subsidiaries      = db.Column(db.Text, nullable=True)             # comma-separated / free-text list of SPVs, subsidiaries
    estimated_value_inr = db.Column(db.Numeric(15, 2), nullable=True) # opportunity size (₹)
    quoted_amount_inr   = db.Column(db.Numeric(15, 2), nullable=True) # actual quoted amount (₹)
    # Commercial values — app/services/lead_value.py. Amounts as entered,
    # in value_currency, with the rate used; the two _inr columns above
    # are what lists and reports read. The quote's earlier versions are
    # kept in quote_revisions, never overwritten.
    value_currency        = db.Column(db.String(3), default='INR')
    opportunity_value_num = db.Column(db.Numeric(15, 2), nullable=True)
    opportunity_fx_rate   = db.Column(db.Numeric(12, 4), nullable=True)
    value_basis           = db.Column(db.String(20), nullable=True)
    #: Where the number came from, and whether a person has agreed
    #: with it. A figure copied from the opportunity beside the lead
    #: is better than nothing and is not the same as one its owner
    #: typed — the tile keeps asking until somebody says so.
    value_source          = db.Column(db.String(24), nullable=True)
    value_confirmed       = db.Column(db.Boolean, nullable=True)
    quote_no              = db.Column(db.String(40), nullable=True)
    quote_value_num       = db.Column(db.Numeric(15, 2), nullable=True)
    quote_fx_rate         = db.Column(db.Numeric(12, 4), nullable=True)
    quote_date            = db.Column(db.Date, nullable=True, index=True)
    quote_validity_date   = db.Column(db.Date, nullable=True)
    quote_cost_num        = db.Column(db.Numeric(15, 2), nullable=True)
    quote_revision        = db.Column(db.Integer, default=0)
    quote_revisions       = db.Column(db.JSON, nullable=True)
    quote_recorded_by     = db.Column(db.String(20), nullable=True)
    quote_recorded_at     = db.Column(db.DateTime, nullable=True)

    # ── CRM-COCKPIT-02 §2 · the quote submission due date ──────────
    #: When our offer has to be with the client. Not the same thing
    #: as any date the CRM already had, and the reason this is a new
    #: column rather than a reuse of one: `quote_validity_date` is how
    #: long OUR price stands, `rfq_expected_date` is when we think an
    #: enquiry will arrive, and `email_extracted.target_date` is the
    #: client's delivery date — Indo Tech RA-57103 closed on 29 Oct
    #: with a target_date of 13 Nov, so reusing it would have set
    #: every auction deadline two weeks late.
    #:
    #: Date AND time, in IST, because a portal closes at 15:15 and a
    #: date alone cannot say whether 15:15 has passed.
    quote_due_at          = db.Column(db.DateTime, nullable=True,
                                      index=True)
    #: portal_subject | mail_body | gem | tender | user | extension —
    #: where the date came from, so a figure the system read is not
    #: confused with one a person typed.
    quote_due_source      = db.Column(db.String(20), nullable=True)
    #: An automatic date is shown as "auto — please confirm" until the
    #: owner taps Confirm. False is not "wrong", it is "nobody has
    #: looked yet", which is a different tile.
    quote_due_confirmed   = db.Column(db.Boolean, nullable=True)
    #: How many times the client moved it. Denormalised from
    #: lead_quote_due_history so a list can show "Extended 2x"
    #: without a query per row.
    quote_due_extensions  = db.Column(db.Integer, default=0)
    #: Stamped when the due date passed with no quote recorded, so the
    #: mail goes once and the tile can count what is still unanswered.
    quote_due_missed_at   = db.Column(db.DateTime, nullable=True)

    # ── CRM-COCKPIT-02 §4.1 · when anything last happened ──────────
    #: Any mail in or out, note, call, meeting, task done, quote or
    #: stage change. The cockpit's "No activity 7D / 15D / 30D" read
    #: zero for every lead in the CRM because there was nothing to
    #: read: `updated_at` moves when a bulk edit runs, and the audit
    #: trail is per-change rather than per-lead.
    last_activity_at      = db.Column(db.DateTime, nullable=True,
                                      index=True)
    #: What that last thing was, for the list footer: 'mail_in',
    #: 'note', 'call', 'quote', 'stage', 'task', 'created'.
    last_activity_kind    = db.Column(db.String(20), nullable=True)

    # ── CRM-COCKPIT-02 §5.6 · one lead per portal number ───────────
    # ── CRM-COCKPIT-02 §5.1 · what the mail already said ───────────
    #: `email_extracted` has held origin/destination for ~400 leads,
    #: cargo type for 420, weight for 197 and dimensions for 122 since
    #: the AI extractor shipped — and the lead's own fields were empty
    #: on all 915 open leads, so people were being asked to type what
    #: the CRM had already read. These are those fields. The JSON stays
    #: as the evidence; these are what reports, filters and the RFQ
    #: read, because none of them can query a JSON blob.
    cargo_type       = db.Column(db.String(120))
    cargo_qty        = db.Column(db.String(60))
    cargo_weight_mt  = db.Column(db.Float)
    cargo_dimensions = db.Column(db.String(200))
    special_requirements = db.Column(db.Text)
    urgency          = db.Column(db.String(20))
    #: Which of the fields above (and origin/destination/industry/
    #: state/city) were filled by the CRM and not yet agreed with by a
    #: person — a JSON list of field names. "auto — confirm" on the
    #: screen reads this. Not one boolean per field: a boolean per
    #: field is eight columns that drift, and the question is always
    #: "which of these has nobody checked".
    auto_filled_json = db.Column(db.Text)

    #: RA-57103, eRFQ-41688, a GeM bid number, a tender number —
    #: normalised. A reverse auction sends the alert, a reminder and a
    #: corrigendum as separate mails on separate threads, so
    #: `thread_key` cannot hold them together; the number can, and it
    #: is the only thing all three carry.
    portal_key            = db.Column(db.String(60), nullable=True,
                                      index=True)
    # What the owner has decided to do next, in their words. The date it
    # is due is followup_date, which the CRM already had.
    next_action           = db.Column(db.String(200), nullable=True)
    # relevance ∈ {'Relevant', 'Not Relevant', 'Undecided'} — lets users
    # keep an operational pipeline clean without hard-deleting records.
    relevance         = db.Column(db.String(20), nullable=True,
                                  default='Undecided', index=True)

    # Email ingest (source=email) — dedup key from Microsoft Graph internetMessageId
    email_message_id = db.Column(db.String(255), unique=True, index=True, nullable=True)
    # Structured JSON extracted from the email on import (see email_ingest/ai_extractor.py).
    # Includes: company, contact_name, designation, phone_primary, phone_secondary,
    # email_primary, email_secondary, origin, destination, cargo_type, cargo_weight_mt,
    # cargo_dimensions, cargo_qty, procam_vertical, requirement_type, urgency,
    # target_date, special_requirements (list), one_line_summary, next_action_suggested.
    # Rendered as a "Lead Summary" card at the top of the lead detail modal.
    email_extracted_json = db.Column(db.Text, nullable=True)

    # ── The original inbound enquiry ────────────────────────────────
    # It used to live in `notes`, which is also what the Notes / call
    # summary box binds to — so the first note anyone wrote replaced the
    # customer's enquiry. These columns are written once, at creation,
    # and never by any note-saving path.
    original_email_subject     = db.Column(db.String(500))
    original_email_from        = db.Column(db.String(320))
    original_email_received_at = db.Column(db.DateTime)
    #: When the message reached leads@procamgroup.in. This, not the
    #: client's own date, is what the lead is dated by and sorted on —
    #: an enquiry forwarded on the 14th is work that arrived on the
    #: 14th, however old the customer's email is.
    received_at = db.Column(db.DateTime, index=True)
    #: Set when the ingest created the lead but could not work out who
    #: the client is — an internal forward with nothing identifiable in
    #: it. The lead exists and is flagged, because an enquiry on a
    #: review screen is recoverable and one that was never recorded is
    #: not.
    needs_review = db.Column(db.Boolean, default=False, index=True)
    #: The customer's own sent time, when it can be read: from the
    #: forwarded header block, or Graph's sentDateTime. Shown beside
    #: the lead as "Client sent", never used for ordering. Losing it is
    #: how a two-week-old enquiry looks new.
    client_sent_at = db.Column(db.DateTime)
    original_email_body        = db.Column(db.Text)
    # ingested | migrated_from_notes | recovered_from_mailbox
    # Provenance matters here: a migrated body may actually be somebody's
    # note, if that lead was already overwritten before the fix landed.
    original_email_source      = db.Column(db.String(32))
    # §17 / Phase 2 — the vertical the engine recommended, and how sure it
    # was and why. Computed at ingest and previously thrown away, so a
    # vertical on a lead could not be told apart from one a person chose,
    # and a weak guess looked exactly like a strong one.
    vertical_confidence        = db.Column(db.Integer)
    vertical_reason            = db.Column(db.String(200))
    # CRM-FINAL-13NOV item 11. `vertical_reason` says why in words and
    # a sentence cannot be branched on. This is the same answer as one
    # of `lead_vertical.STATED / ACCOUNT / GUESSED / ATTACHMENT`, and
    # it is what stops a lead being routed to an owner on a guess.
    vertical_source            = db.Column(db.String(16))

    # ── Thread identity ─────────────────────────────────────────────
    # Without these a reply can only be recognised from its subject
    # line, which people edit. Collected from Graph whether or not
    # anything reads them yet — they cannot be backfilled.
    conversation_id   = db.Column(db.String(200), index=True)
    in_reply_to       = db.Column(db.String(400), index=True)
    references_header = db.Column(db.Text)

    # ── Why this email became a lead ────────────────────────────────
    classification   = db.Column(db.String(32), index=True)

    # ── who passed it on ─────────────────────────────────────────
    # The parser unwraps a forward and records the ORIGINAL sender,
    # which is right — the enquiry is the customer's, not the
    # colleague's. What was lost with it is the colleague. 226
    # SuperProcure load postings were forwarded in by somebody who
    # stopped on 11 September, and nothing in the CRM could say who
    # to ask.
    forwarded_by_email = db.Column(db.String(320), index=True)
    forwarded_by_name  = db.Column(db.String(160))
    #: The subject as it arrived — "FW: Isgec … Load Post
    #: Notification". `original_email_subject` keeps the stripped
    #: original, which is what a person searches for.
    forwarded_subject  = db.Column(db.String(500))

    #: What kind of enquiry this is, where that changes how it is
    #: handled. 'auction' is the first: a spot load or a reverse
    #: auction is time-critical and must never be swept as junk.
    lead_type        = db.Column(db.String(32), index=True)
    #: Which platform it came through — superprocure, ariba. From
    #: the Master Data patterns, not a list in code.
    lead_platform    = db.Column(db.String(40), index=True)

    # ── CRM-LEAD-JOURNEY-01 (R4) ──
    #: How the lead reached us (§6.1). Four channels the CRM works
    #: out for itself; the rest a person picks. `_auto` records
    #: which, because "Inbound" chosen by a person and "Inbound"
    #: deduced by a rule are different kinds of fact and the
    #: funnel's conversion maths leans on the second.
    lead_channel      = db.Column(db.String(40), index=True)
    lead_channel_auto = db.Column(db.Boolean, default=False)
    #: Asked once, when "Meeting held" is logged.
    expected_rfq_timing = db.Column(db.String(32), index=True)
    #: Asked once. "No" closes the lead.
    capability_fit    = db.Column(db.String(32))
    #: Asked once, when "RFQ expected" is logged.
    rfq_expected_date = db.Column(db.Date, index=True)
    #: Did we bid, and why not. Asked when an auction lead closes,
    #: because "which lanes do we win" cannot be answered from a
    #: lost_reason free-text box.
    bid_outcome      = db.Column(db.String(16))
    bid_reason       = db.Column(db.String(300))
    lead_confidence  = db.Column(db.Integer)      # 0-100
    duplicate_score  = db.Column(db.Integer)      # 0-100
    rejection_reason = db.Column(db.String(80))   # from master_items

    def to_dict(self):
        def sd(d): return str(d) if d else ''
        return {
            'id': self.id, 'source': self.source, 'company': self.company,
            # The lead screen uses this to decide whether legacy text in
            # `notes` is a customer enquiry or somebody's note.
            'email_message_id': self.email_message_id or '',
            'project': self.project or '', 'industry': self.industry or '',
            'cost': self.cost_million or 0, 'products': self.products or '',
            'state': self.state or '', 'city': self.city or '', 'country': self.country or 'India',
            'pic': self.pic or '', 'designation': self.designation_pic or '',
            'email': self.email or '', 'phone': self.phone or '',
            'email2': self.email2 or '', 'phone2': self.phone2 or '',
            'linkedin': self.linkedin or '',
            'stage': self.stage or 'New', 'procam_vertical': self.procam_vertical or '',
            'mode': self.mode or '',
            'chasing_since': (str(self.chasing_since)[:19]
                              if self.chasing_since else ''),
            'chase_count': int(self.chase_count or 0),
            'origin': self.origin or '', 'destination': self.destination or '',
            'site_location': self.site_location or '',
            'crn': self.crn or '',
            'business_unit': self.business_unit or '',
            'lost_to_competitor_id': self.lost_to_competitor_id,
            'debrief_note': self.debrief_note or '',
            'hold_note': self.hold_note or '',
            'assigned_to': self.assigned_to or '', 'assigned_name': self.assigned_name or '',
            'followup': sd(self.followup_date), 'notes': self.notes or '',
            'history': self.history or '',
            # Who passed it on, for the chip on the summary card.
            'forwarded_by_email': self.forwarded_by_email or '',
            'forwarded_by_name': self.forwarded_by_name or '',
            'forwarded_subject': self.forwarded_subject or '',
            'lead_type': self.lead_type or '',
            'lead_platform': self.lead_platform or '',
            'bid_outcome': self.bid_outcome or '',
            'bid_reason': self.bid_reason or '',
            # CRM-COCKPIT-02 §2 / §4.1 / §5.6
            'quote_due_at': (self.quote_due_at.isoformat(
                timespec='minutes') if self.quote_due_at else ''),
            'quote_due_source': self.quote_due_source or '',
            'quote_due_confirmed': bool(self.quote_due_confirmed),
            'quote_due_extensions': self.quote_due_extensions or 0,
            'quote_due_missed': bool(self.quote_due_missed_at),
            'last_activity_at': (self.last_activity_at.isoformat(
                timespec='minutes') if self.last_activity_at else ''),
            'last_activity_kind': self.last_activity_kind or '',
            'portal_key': self.portal_key or '',
            'secondary_owner': self.secondary_owner or '',
            'secondary_owner_name': self.secondary_owner_name or '',
            'phone_call_date': sd(self.phone_call_date),
            'intro_mail_date': sd(self.intro_mail_date),
            'meeting_date': sd(self.meeting_date),
            'rfq_date': sd(self.rfq_date),
            'opp_number': self.opp_number or '',
            'opp_stage': self.opp_stage or '',
            'opp_close_date': sd(self.opp_close_date),
            'opp_notes': self.opp_notes or '',
            'next_action': self.next_action or '',
            'onboarded_date': sd(self.onboarded_date),
            'week_tag': self.week_tag or '',
            'created_at': str(self.created_at)[:10] if self.created_at else '',
            # v2026-08 · CRM enhancement pack
            'website':          self.website or '',
            'subsidiaries':     self.subsidiaries or '',
            'estimated_value':  float(self.estimated_value_inr) if self.estimated_value_inr else None,
            'quoted_amount':    float(self.quoted_amount_inr) if self.quoted_amount_inr else None,
            **_lead_value_dict(self),
            'relevance':        self.relevance or 'Undecided',
            # AI-extracted structured summary (populated only for source=email leads
            # that went through the extractor). Renders as the "Lead Summary" card
            # at the top of the lead detail modal.
            'email_extracted': (json.loads(self.email_extracted_json)
                                if self.email_extracted_json else None),
            'conversation_id': self.conversation_id or '',
            'classification': self.classification or '',
            'vertical_confidence': self.vertical_confidence,
            'vertical_reason': self.vertical_reason or '',
            'vertical_source': self.vertical_source or '',
            'lead_confidence': self.lead_confidence,
            'duplicate_score': self.duplicate_score,
            'rejection_reason': self.rejection_reason or '',
            'original_email': {
                'subject': self.original_email_subject or '',
                'from': self.original_email_from or '',
                'received_at': (str(self.original_email_received_at)[:19]
                                if self.original_email_received_at else ''),
                'body': self.original_email_body or '',
                'source': self.original_email_source or '',
            } if self.original_email_body else None,
            # Files attached to this lead — populated by email ingest from
            # Graph API attachments, or manually uploaded later. Renders as
            # a list under the "Lead Summary" card in the UI.
            'attachments': [a.to_dict() for a in
                            (LeadAttachment.query.filter_by(lead_id=self.id)
                             .order_by(LeadAttachment.uploaded_at.desc()).all())],
            # The client's original message, when it was captured. The
            # id is all the drawer needs to offer the download; the
            # whole row is a separate call for the few screens that
            # want it. Guarded because the table arrives in a migration
            # and a reader older than it must not break.
            'original_email_id': self._original_email_id(),
            # 'blocked' | 'caution' | '' — so a badge can be shown
            # wherever this lead appears without a second request. The
            # register is a handful of rows held in memory, so this is
            # a dictionary lookup and not a query.
            'restriction': self._restriction_level(),
        }

    def _restriction_level(self):
        return _restriction_level(self.company, self.email)

    def _original_email_id(self):
        try:
            from app.models.mailops import LeadRawEmail
            row = (LeadRawEmail.query
                   .filter_by(lead_id=self.id, status='stored')
                   .order_by(LeadRawEmail.id.desc()).first())
            return row.id if row else None
        except Exception:
            return None


class LeadAttachment(db.Model):
    """A file attached to a Lead. Populated by email ingest (from Graph API
    attachments on lead emails) or manually uploaded via the CRM UI later."""
    __tablename__ = 'lead_attachments'
    id            = db.Column(db.Integer, primary_key=True)
    lead_id       = db.Column(db.Integer, db.ForeignKey('leads.id', ondelete='CASCADE'),
                              nullable=False, index=True)
    filename      = db.Column(db.String(255), nullable=False)
    content_type  = db.Column(db.String(120))
    size_bytes    = db.Column(db.Integer)
    storage_path  = db.Column(db.String(500), nullable=False)   # absolute path on VM disk
    source        = db.Column(db.String(30), default='email')   # email | manual
    email_attachment_id = db.Column(db.String(255), index=True)  # Graph id for dedup
    uploaded_at   = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'filename': self.filename,
            'content_type': self.content_type or 'application/octet-stream',
            'size_bytes': self.size_bytes or 0,
            'source': self.source,
            'uploaded_at': str(self.uploaded_at)[:16] if self.uploaded_at else '',
        }


class Contact(db.Model):
    __tablename__ = 'contacts'
    id          = db.Column(db.Integer, primary_key=True)
    contact_type= db.Column(db.String(20), default='person')  # person | company | agent
    name        = db.Column(db.String(150), nullable=False)
    company     = db.Column(db.String(200))     # name as captured
    # §7 — People Master links to Company Master by id, not by name.
    company_id  = db.Column(db.Integer, db.ForeignKey('companies.id'),
                            nullable=True, index=True)
    designation = db.Column(db.String(100))
    industry    = db.Column(db.String(100))
    email       = db.Column(db.String(120))
    phone       = db.Column(db.String(30))
    mobile      = db.Column(db.String(30))
    # Global fields for overseas agents
    country     = db.Column(db.String(60))
    state       = db.Column(db.String(80), index=True)
    city        = db.Column(db.String(60))
    website     = db.Column(db.String(200))
    linkedin    = db.Column(db.String(200))
    agent_type  = db.Column(db.String(60))   # Overseas Agent, Partner, Vendor, Client
    assigned_to = db.Column(db.String(100), index=True)
    notes       = db.Column(db.Text)
    created_at  = db.Column(db.DateTime, default=datetime.utcnow)
    # ── v2026-08 · Pre-Sales Phase 1 extensions ────────────────────
    account_id            = db.Column(db.Integer, db.ForeignKey('companies.id'),
                                      nullable=True, index=True)
    is_active             = db.Column(db.Boolean, default=True)
    relationship_strength = db.Column(db.String(20), nullable=True)   # Strong / Warm / Cold
    # ── CRM-SEARCH-SCAN-01 Part 2 · what a business card carries ───
    department            = db.Column(db.String(120), nullable=True)
    address               = db.Column(db.Text, nullable=True)
    postal_code           = db.Column(db.String(16), nullable=True)
    #: The photograph the contact was read off, kept with the person:
    #: the card says things the fields do not, and a scan nobody can
    #: go back to is a transcription, not a record.
    card_image_path       = db.Column(db.Text, nullable=True)
    decision_role         = db.Column(db.String(40), nullable=True)   # Decision Maker / Influencer / User / Procurement
    #: The Procam desk this person deals with (UAT 19 Nov, contact edit).
    #: Optional; when empty the search reads the account's vertical.
    vertical              = db.Column(db.String(80), nullable=True)

    def to_dict(self):
        return {
            'id': self.id, 'type': self.contact_type, 'name': self.name,
            'restriction': _restriction_level(self.company, self.email),
            'company': self.company or '', 'designation': self.designation or '',
            'industry': self.industry or '', 'email': self.email or '',
            'phone': self.phone or '', 'mobile': self.mobile or '',
            'country': self.country or '', 'city': self.city or '',
            'website': self.website or '', 'linkedin': self.linkedin or '',
            'agent_type': self.agent_type or '', 'assigned_to': self.assigned_to or '',
            'notes': self.notes or '',
            'department': getattr(self, 'department', '') or '',
            'address': getattr(self, 'address', '') or '',
            'postal_code': getattr(self, 'postal_code', '') or '',
            'state': self.state or '',
            'vertical': getattr(self, 'vertical', '') or '',
            # The card this person was read off, if they came from one.
            # The path is never sent to the browser — only whether
            # there is one, and the route that serves it.
            'has_card_image': bool(getattr(self, 'card_image_path', '')),
            'created_at': str(self.created_at)[:10] if self.created_at else ''
        }


class NewsItem(db.Model):
    __tablename__ = 'news_items'
    id          = db.Column(db.Integer, primary_key=True)
    title       = db.Column(db.String(400), nullable=False)
    summary     = db.Column(db.Text)
    source      = db.Column(db.String(100))   # ETManufacturing, Projects Today, etc.
    category    = db.Column(db.String(80))    # Power, Steel, Chemicals, Infrastructure, etc.
    relevance   = db.Column(db.String(20))    # High, Medium, Low
    url         = db.Column(db.String(500))
    published_date = db.Column(db.Date)
    email_subject  = db.Column(db.String(400))
    status      = db.Column(db.String(20), default='pending')   # pending | assigned | deleted
    assigned_to = db.Column(db.String(100))
    lead_id     = db.Column(db.Integer)       # If converted to lead
    created_at  = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id, 'title': self.title, 'summary': self.summary or '',
            'source': self.source or '', 'category': self.category or '',
            'relevance': self.relevance or 'Medium', 'url': self.url or '',
            'published_date': str(self.published_date) if self.published_date else '',
            'email_subject': self.email_subject or '',
            'status': self.status, 'assigned_to': self.assigned_to or '',
            'lead_id': self.lead_id, 'created_at': str(self.created_at)[:10]
        }


# ═══════════════════════════════════════════════════════════════════════════
# v3.1 additions — Company · OverseasAgent · Opportunity · LeadActivity ·
#                 LeadStageHistory · OutreachDraft · ImportBatch
# ═══════════════════════════════════════════════════════════════════════════


#: Fields a stale or defective form can silently overwrite, and the
#: key the form sends the rendered value under.
#: Only `procam_vertical`. The owner fields have the same defect in
#: the form — see the template — but they are fixed there, not here:
#: `assigned_to` has callers besides the lead drawer (the triage
#: screen, the integration API, the assignment scripts), it goes
#: through `lead_assignment.assign` with its own validation and
#: reason, and refusing it for want of a `_was` key would break those
#: callers to guard against a bug none of them has.
_TOUCH_GUARDED = {
    'procam_vertical': 'procam_vertical_was',
}


def _lead_mode_mod():
    from app.services import lead_mode
    return lead_mode


def _lead_mode_for(vertical, value):
    """The mode to store for a lead in this vertical.

    Blank unless the vertical asks for one, so a lead reclassified out
    of Freight Forwarding does not keep a Sea/Air answer that nothing
    on the screen shows any more. The change is audited like any other
    field, so the old value is recoverable.

    An unrecognised value stores blank rather than itself: the field is
    a dropdown of three and anything else arrived from a stale client
    or a bad import.
    """
    from app.services import lead_mode
    if not lead_mode.applies_to(vertical):
        return None
    return lead_mode.normalise(value)


def _drop_untouched(d, lead):
    """Remove fields the user did not actually change.

    A `<select>` whose options do not contain the record's current
    value selects option zero, and the page then posts option zero as
    though somebody had chosen it. That is how 443 leads were moved to
    Heavy Transport by people editing a follow-up date: the vertical
    list had four options and the leads carry eleven.

    The form now sends what it was rendered with, as `<field>_was`. A
    change is accepted only when the posted value differs from that
    *and* from what is stored — the first says the user touched it,
    the second says it is a real change.

    Three refusals, each returning a line for the caller to show:

      posted == rendered     nothing was touched; never write.
      rendered != stored     the page was built from a copy that has
                             since moved. Writing would silently undo
                             somebody else's change.
      no `_was` at all       a page cached from before this guard. We
                             cannot tell a choice from a default, so
                             we do not guess.

    Returns a list of warnings. The rest of the save proceeds: losing
    somebody's whole edit because one select is suspect would be its
    own bug.
    """
    warnings = []
    for field, was_key in _TOUCH_GUARDED.items():
        if field not in d:
            continue
        posted = (d.get(field) or '')
        stored = (getattr(lead, field, '') or '')
        if was_key not in d:
            if posted != stored:
                d.pop(field)
                warnings.append(
                    f'{field.replace("_", " ")} was not changed: this page '
                    f'was loaded before the form was corrected. Reload and '
                    f'try again.')
            else:
                d.pop(field)
            continue
        was = (d.get(was_key) or '')
        if posted == was:
            d.pop(field)                      # untouched
        elif was != stored:
            d.pop(field)
            warnings.append(
                f'{field.replace("_", " ")} was not changed: somebody else '
                f'changed it to "{stored}" while this page was open.')
    for key in _TOUCH_GUARDED.values():
        d.pop(key, None)
    return warnings


@app.template_global('feature_enabled')
@app.template_global('feature')
def _feature(name, default=False):
    """Is this feature switch on? For templates.

    Never raises: a nav bar that cannot render because a settings
    table is unreachable is a worse failure than a missing link.
    """
    try:
        from app.services import flags
        return flags.on(name, default)
    except Exception:
        return bool(default)


@app.template_global('feature_for')
def _feature_for(name, default=False):
    """Is this feature switch on *for the person signed in*?

    `feature()` answers the global switch. Several of these features
    ship to a pilot first, and their own routes 404 for anybody
    outside it — so a menu built on the global answer offers a link
    that will not open. That is the bug CRM-COCKPIT-LINKS-01 is
    about, in reverse: a link to nowhere is as bad as no link.

    Never raises, for the same reason as `feature()`.
    """
    try:
        from app.services import flags
        return flags.on_for(name, session.get('emp_code'), default)
    except Exception:                                     # noqa: BLE001
        return bool(default)


@app.template_global('restriction_level')
def _restriction_level(company_name, email=None, account_id=None):
    """'' | 'caution' | 'blocked' for anything that names a client.

    Called from several `to_dict`s, including on list endpoints, so it
    has to be cheap: the register is a handful of rows held in memory
    and most names fail on a dictionary lookup before any scoring
    happens. It never raises — a register that cannot be read must not
    stop a list rendering.
    """
    try:
        from app.services import restriction_gate as gate
        return gate.badge(company_name=company_name, email=email,
                          account_id=account_id)
    except Exception:
        return ''


class Company(db.Model):
    """Global CRM — companies. Leads/Opportunities reference this instead of
    duplicating free-text company names."""
    __tablename__ = 'companies'
    id            = db.Column(db.Integer, primary_key=True)
    name          = db.Column(db.String(200), nullable=False, index=True)
    industry      = db.Column(db.String(120))
    website       = db.Column(db.String(200))
    country       = db.Column(db.String(80))
    state         = db.Column(db.String(80), index=True)
    city          = db.Column(db.String(80))
    address       = db.Column(db.Text)
    phone         = db.Column(db.String(40))
    email         = db.Column(db.String(120))
    linkedin      = db.Column(db.String(200))
    tier          = db.Column(db.String(10))     # A / B / C
    notes         = db.Column(db.Text)
    is_active     = db.Column(db.Boolean, default=True)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
    created_by    = db.Column(db.String(20))
    # ── v2026-08 · Pre-Sales Phase 1 extensions ────────────────────
    # Nullable & default-safe so every legacy Company row loads unchanged.
    dev_stage         = db.Column(db.String(60), nullable=True)
    pic_emp_code      = db.Column(db.String(20), nullable=True, index=True)
    # A lead needs two owners on arrival, so the account has to carry
    # both. `industry` is what the customer does; `vertical` is which
    # Procam desk handles them — not the same thing, and only the second
    # can route a lead.
    secondary_pic_emp_code = db.Column(db.String(20), nullable=True, index=True)
    backup_pic_emp_code    = db.Column(db.String(20), nullable=True)
    vertical               = db.Column(db.String(80), nullable=True, index=True)
    # `website` is a marketing URL and a group may send from several
    # domains, so mail-domain matching gets its own list.
    email_domains          = db.Column(db.JSON, default=list)
    #: Other names this company trades under. The vendor masking
    #: redacts every one of them, which is the whole point: an
    #: account called "Efl" cannot be redacted out of a mail (two
    #: letters of signal), but "Expo Freight Private Limited" can.
    aliases                = db.Column(db.JSON, default=list)
    #: How this customer is billed, one of the six the TMS accepts.
    #: Set here rather than guessed per quote: TRANSPORT_RCM means
    #: the client pays the tax direct, which is an arrangement with
    #: that client and cannot be read off a vertical.
    default_gst_treatment  = db.Column(db.String(24), nullable=True)
    # §13 path 5 — the GST / customer master. Exact where a name match is
    # a guess, so it is checked before the fuzzy one.
    gstin                  = db.Column(db.String(15), nullable=True, index=True)
    gstin_source           = db.Column(db.String(30), nullable=True)
    strategic_flag    = db.Column(db.Boolean, default=False)
    priority          = db.Column(db.String(20), default='Medium')
    last_activity_at  = db.Column(db.DateTime, nullable=True, index=True)
    next_action_at    = db.Column(db.Date, nullable=True, index=True)
    parent_account_id = db.Column(db.Integer, db.ForeignKey('companies.id'),
                                  nullable=True)
    __table_args__ = (Index('ix_company_name_lower',
                            db.func.lower(name)),)

    def to_dict(self):
        return {
            'id': self.id, 'name': self.name, 'industry': self.industry or '',
            # '' | 'caution' | 'blocked' — carried on the account so the
            # badge appears on the account page, in search results and
            # in Global CRM without any of them asking separately.
            'restriction': _restriction_level(self.name, self.email,
                                              account_id=self.id),
            'website': self.website or '', 'country': self.country or '',
            'state': self.state or '', 'city': self.city or '',
            'address': self.address or '',
            'phone': self.phone or '', 'email': self.email or '',
            'linkedin': self.linkedin or '', 'tier': self.tier or '',
            'notes': self.notes or '', 'is_active': self.is_active,
            'created_at': str(self.created_at)[:10],
        }


class OverseasAgent(db.Model):
    """Overseas agents — external partners abroad who feed leads/RFQs."""
    __tablename__ = 'overseas_agents'
    id            = db.Column(db.Integer, primary_key=True)
    name          = db.Column(db.String(200), nullable=False, index=True)
    country       = db.Column(db.String(80))
    city          = db.Column(db.String(80))
    website       = db.Column(db.String(200))
    contact_person= db.Column(db.String(120))
    phone         = db.Column(db.String(40))
    email         = db.Column(db.String(120))
    address       = db.Column(db.Text)
    notes         = db.Column(db.Text)
    is_active     = db.Column(db.Boolean, default=True)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id, 'name': self.name, 'country': self.country or '',
            'city': self.city or '', 'website': self.website or '',
            'contact_person': self.contact_person or '',
            'phone': self.phone or '', 'email': self.email or '',
            'address': self.address or '', 'notes': self.notes or '',
            'is_active': self.is_active,
        }


class Opportunity(db.Model):
    """Persistent opportunity numbering. Replaces the stateless
    /api/opp-next-number counter — DB unique-constraint guarantees no duplicates
    even under concurrent user load."""
    __tablename__ = 'opportunities'
    id            = db.Column(db.Integer, primary_key=True)
    opp_number    = db.Column(db.String(30), unique=True, nullable=False, index=True)
    lead_id       = db.Column(db.Integer, db.ForeignKey('leads.id'), index=True)
    company_id    = db.Column(db.Integer, db.ForeignKey('companies.id'), index=True)
    title         = db.Column(db.String(255))
    stage         = db.Column(db.String(40), default='RFQ', index=True)
    value_inr     = db.Column(db.Numeric(15, 2))
    currency      = db.Column(db.String(6), default='INR')
    probability   = db.Column(db.Integer, default=50)   # 0-100
    expected_close_date = db.Column(db.Date)
    owner_emp_code= db.Column(db.String(20), index=True)
    notes         = db.Column(db.Text)
    rfq_received_date = db.Column(db.Date)
    won_at        = db.Column(db.DateTime)
    lost_at       = db.Column(db.DateTime)
    lost_reason   = db.Column(db.String(255))
    # Filled when a Won opportunity is converted to a project in TMS.
    # Free-text so it works standalone; may hold TMS project code (e.g. PRO2402...)
    won_project_ref = db.Column(db.String(60), index=True)
    won_project_at  = db.Column(db.DateTime)
    # ── v2026-08 · Pre-Sales Phase 1 source attribution ─────────────
    # Captures where this Opportunity came from. Nullable — legacy rows
    # have None and continue to behave as before.
    source_type       = db.Column(db.String(40), nullable=True, index=True)
    source_account_id = db.Column(db.Integer, db.ForeignKey('companies.id'),
                                  nullable=True, index=True)
    source_project_id = db.Column(db.Integer, nullable=True, index=True)     # FK added in Phase 2
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at    = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    lead          = db.relationship('Lead', foreign_keys=[lead_id])
    company       = db.relationship('Company', foreign_keys=[company_id])

    def to_dict(self):
        return {
            'id': self.id, 'opp_number': self.opp_number,
            'lead_id': self.lead_id, 'company_id': self.company_id,
            'company_name': self.company.name if self.company else None,
            'title': self.title or '', 'stage': self.stage,
            'value_inr': float(self.value_inr) if self.value_inr else None,
            'currency': self.currency, 'probability': self.probability,
            'expected_close_date': str(self.expected_close_date) if self.expected_close_date else '',
            'owner_emp_code': self.owner_emp_code or '',
            'notes': self.notes or '',
            'rfq_received_date': str(self.rfq_received_date) if self.rfq_received_date else '',
            'won_at': str(self.won_at)[:10] if self.won_at else '',
            'lost_at': str(self.lost_at)[:10] if self.lost_at else '',
            'lost_reason': self.lost_reason or '',
            'won_project_ref': self.won_project_ref or '',
            'won_project_at': str(self.won_project_at)[:10] if self.won_project_at else '',
            'created_at': str(self.created_at)[:10],
        }


class LeadActivity(db.Model):
    """Timestamped activity log per lead — call, email, meeting, RFQ, note.
    Never lost when a lead's stage changes."""
    __tablename__ = 'lead_activities'
    id            = db.Column(db.Integer, primary_key=True)
    lead_id       = db.Column(db.Integer, db.ForeignKey('leads.id'), nullable=False, index=True)
    kind          = db.Column(db.String(30), nullable=False)  # call | email | meeting | rfq | note | visit
    subject       = db.Column(db.String(255))
    body          = db.Column(db.Text)
    occurred_at   = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    performed_by  = db.Column(db.String(20))   # emp_code
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id, 'lead_id': self.lead_id, 'kind': self.kind,
            'subject': self.subject or '', 'body': self.body or '',
            'occurred_at': str(self.occurred_at)[:16],
            'performed_by': self.performed_by or '',
        }


class LeadStageHistory(db.Model):
    """Stage transition log so we never lose the sales-pipeline timeline."""
    __tablename__ = 'lead_stage_history'
    id            = db.Column(db.Integer, primary_key=True)
    lead_id       = db.Column(db.Integer, db.ForeignKey('leads.id'), nullable=False, index=True)
    from_stage    = db.Column(db.String(40))
    to_stage      = db.Column(db.String(40), nullable=False)
    changed_at    = db.Column(db.DateTime, default=datetime.utcnow)
    changed_by    = db.Column(db.String(20))
    note          = db.Column(db.Text)

    def to_dict(self):
        return {
            'id': self.id, 'lead_id': self.lead_id,
            'from_stage': self.from_stage or '',
            'to_stage': self.to_stage,
            'changed_at': str(self.changed_at)[:16],
            'changed_by': self.changed_by or '',
            'note': self.note or '',
        }


class LeadAssignmentHistory(db.Model):
    """Who owned a lead, when, and who put them there.

    There was no assignment history: Lead.history is a free-text notes
    field and LeadStageHistory records stage only, so a reassignment left
    no trace and "who had this before me?" had no answer. Both the
    primary and the secondary are recorded on every change.
    """
    __tablename__ = 'lead_assignment_history'
    id            = db.Column(db.Integer, primary_key=True)
    lead_id       = db.Column(db.Integer, db.ForeignKey('leads.id'),
                              nullable=False, index=True)
    from_primary    = db.Column(db.String(100))
    to_primary      = db.Column(db.String(100))
    from_secondary  = db.Column(db.String(100))
    to_secondary    = db.Column(db.String(100))
    changed_at    = db.Column(db.DateTime, default=datetime.utcnow,
                              index=True)
    changed_by    = db.Column(db.String(20))
    note          = db.Column(db.String(200))

    def to_dict(self):
        return {
            'id': self.id, 'lead_id': self.lead_id,
            'from_primary': self.from_primary or '',
            'to_primary': self.to_primary or '',
            'from_secondary': self.from_secondary or '',
            'to_secondary': self.to_secondary or '',
            'changed_at': str(self.changed_at)[:16],
            'changed_by': self.changed_by or '',
            'note': self.note or '',
        }


class VendorDomain(db.Model):
    """Domains that supply us rather than buy from us.

    Seeded by hand and grown from rejection reasons: a domain rejected
    repeatedly as rate sourcing is proposed for this table rather than
    added silently, because a mistake here stops a real customer's mail
    becoming a lead.
    """
    __tablename__ = 'vendor_domains'
    id          = db.Column(db.Integer, primary_key=True)
    domain      = db.Column(db.String(200), nullable=False, unique=True,
                            index=True)
    vendor_type = db.Column(db.String(40))   # transporter | shipping line |
                                             # airline | CHA | agent | other
    # manual | learned_from_rejections
    learned_from = db.Column(db.String(40), default='manual')
    rejection_count = db.Column(db.Integer, default=0)
    is_active   = db.Column(db.Boolean, default=True, index=True)
    added_by    = db.Column(db.String(20))
    created_at  = db.Column(db.DateTime, default=datetime.utcnow)
    # Vendor Master. A domain alone does not tell an admin whose it is
    # or why it was added, and a supplier someone cannot recognise is one
    # nobody dares deactivate. All nullable: rows learned before the
    # screen existed have none of these.
    name        = db.Column(db.String(200))
    notes       = db.Column(db.Text)
    updated_at  = db.Column(db.DateTime)
    updated_by  = db.Column(db.String(20))

    def to_dict(self):
        return {
            'id': self.id, 'domain': self.domain,
            'vendor_type': self.vendor_type or '',
            'learned_from': self.learned_from or '',
            'rejection_count': self.rejection_count or 0,
            'is_active': bool(self.is_active),
        }


class EmailClassification(db.Model):
    """One row per decision, and the human correction if one came.

    This is the training set. It is written whether or not anything
    reads it yet: a week not recorded is a week of labels that cannot be
    recovered later.
    """
    __tablename__ = 'email_classifications'
    id            = db.Column(db.Integer, primary_key=True)
    message_id    = db.Column(db.String(400), index=True)
    conversation_id = db.Column(db.String(200), index=True)
    subject       = db.Column(db.String(500))
    from_addr     = db.Column(db.String(320), index=True)
    from_domain   = db.Column(db.String(200), index=True)

    classification  = db.Column(db.String(32), nullable=False, index=True)
    decided_by      = db.Column(db.String(40))   # which step fired
    reason          = db.Column(db.String(300))
    confidence      = db.Column(db.Integer)
    duplicate_score = db.Column(db.Integer)
    matched_lead_id = db.Column(db.Integer, index=True)
    created_lead_id = db.Column(db.Integer, index=True)

    # ── The correction, when a human disagrees ──────────────────────
    corrected_to       = db.Column(db.String(32), index=True)
    correction_reason  = db.Column(db.String(80))
    corrected_by       = db.Column(db.String(20))
    corrected_at       = db.Column(db.DateTime)

    # Enough of the message to review it and, if the reviewer disagrees,
    # to create the lead it should have been. Without this the review
    # queue can only show a subject line and cannot act on it.
    payload = db.Column(db.JSON, default=dict)
    # pending | accepted | rejected | reclassified
    review_state = db.Column(db.String(16), default='pending', index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    @property
    def was_wrong(self):
        return bool(self.corrected_to
                    and self.corrected_to != self.classification)

    def to_dict(self):
        return {
            'id': self.id, 'message_id': self.message_id or '',
            'subject': self.subject or '',
            'from_addr': self.from_addr or '',
            'from_domain': self.from_domain or '',
            'classification': self.classification,
            'decided_by': self.decided_by or '',
            'reason': self.reason or '',
            'confidence': self.confidence,
            'duplicate_score': self.duplicate_score,
            'matched_lead_id': self.matched_lead_id,
            'created_lead_id': self.created_lead_id,
            'corrected_to': self.corrected_to or '',
            'correction_reason': self.correction_reason or '',
            'corrected_by': self.corrected_by or '',
            'was_wrong': self.was_wrong,
            'review_state': self.review_state or 'pending',
            'payload': dict(self.payload or {}),
            'created_at': str(self.created_at)[:16] if self.created_at else '',
        }


class LeadEmail(db.Model):
    """Every email on a lead — the enquiry that started it and every
    reply since.  Append-only from the application's point of view.

    Row 1 is the inbound enquiry.  Drafting or sending a reply adds a
    row; nothing ever rewrites an existing one, which is the whole point
    after the notes field ate the original email.
    """
    __tablename__ = 'lead_emails'
    id            = db.Column(db.Integer, primary_key=True)
    lead_id       = db.Column(db.Integer, db.ForeignKey('leads.id'),
                              nullable=False, index=True)
    direction     = db.Column(db.String(10), nullable=False)  # inbound|outbound
    from_addr     = db.Column(db.String(320))
    to_addr       = db.Column(db.Text)
    cc            = db.Column(db.Text)
    subject       = db.Column(db.String(500))
    body          = db.Column(db.Text)
    sent_or_received_at = db.Column(db.DateTime, index=True)
    created_by    = db.Column(db.String(20))
    # ingested | drafted_in_crm | sent_in_crm | migrated_from_notes
    source        = db.Column(db.String(32))
    # draft | sent | received
    status        = db.Column(db.String(16), default='received')
    message_id    = db.Column(db.String(400), index=True)
    conversation_id   = db.Column(db.String(200), index=True)
    in_reply_to       = db.Column(db.String(400), index=True)
    references_header = db.Column(db.Text)
    # Which intake class filed this email. Rate-sourcing and quote mail
    # already land here; without the label they cannot be separated from
    # the customer conversation, which is all the §7 tab needs.
    intake_class  = db.Column(db.String(32), index=True)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id, 'lead_id': self.lead_id,
            'direction': self.direction,
            'from_addr': self.from_addr or '',
            'to_addr': self.to_addr or '',
            'cc': self.cc or '',
            'subject': self.subject or '',
            'body': self.body or '',
            'at': (str(self.sent_or_received_at)[:19]
                   if self.sent_or_received_at else ''),
            'created_by': self.created_by or '',
            'source': self.source or '',
            'status': self.status or '',
            'intake_class': self.intake_class or '',
        }


class LeadNote(db.Model):
    """The human interaction log — calls, meetings, internal remarks.

    A table rather than a column so notes accumulate instead of
    overwriting each other, which is the same failure one level down from
    the bug this replaces.
    """
    __tablename__ = 'lead_notes'
    id         = db.Column(db.Integer, primary_key=True)
    lead_id    = db.Column(db.Integer, db.ForeignKey('leads.id'),
                           nullable=False, index=True)
    note_text  = db.Column(db.Text, nullable=False)
    # call | meeting | email_followup | general
    note_type  = db.Column(db.String(24), default='general')
    author     = db.Column(db.String(20))
    author_name = db.Column(db.String(100))
    # Set when the row was rescued out of the old combined field, so a
    # reader knows it may be email text rather than somebody's note.
    migrated_from_legacy = db.Column(db.Boolean, default=False)
    is_deleted = db.Column(db.Boolean, default=False, index=True)
    # Every earlier version of this note, oldest first, as JSON:
    # [{"note_text", "note_type", "replaced_at", "replaced_by"}]. An edit
    # used to overwrite the text outright, so the history Family A
    # requires to be append-only was lost one save at a time. The id
    # stays stable, so nothing that links to a note breaks.
    revisions  = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    def revision_list(self):
        import json as _json
        try:
            return _json.loads(self.revisions) if self.revisions else []
        except Exception:
            return []

    def to_dict(self):
        return {
            'id': self.id, 'lead_id': self.lead_id,
            'note_text': self.note_text or '',
            'revision_count': len(self.revision_list()),
            'edited': bool(self.revisions),
            'note_type': self.note_type or 'general',
            'author': self.author or '',
            'author_name': self.author_name or self.author or '',
            'migrated_from_legacy': bool(self.migrated_from_legacy),
            'created_at': str(self.created_at)[:16] if self.created_at else '',
            'updated_at': str(self.updated_at)[:16] if self.updated_at else '',
        }


def _ai_display(value):
    from app.services.ai_branding import display
    return display(value)


class OutreachDraft(db.Model):
    """AI-generated outreach draft saved for audit + human editing."""
    __tablename__ = 'outreach_drafts'
    id            = db.Column(db.Integer, primary_key=True)
    lead_id       = db.Column(db.Integer, db.ForeignKey('leads.id'), index=True)
    company_id    = db.Column(db.Integer, db.ForeignKey('companies.id'), index=True)
    channel       = db.Column(db.String(20), default='email')  # email | linkedin | whatsapp
    subject       = db.Column(db.String(255))
    body          = db.Column(db.Text)
    model         = db.Column(db.String(80))
    prompt_hash   = db.Column(db.String(64))
    status        = db.Column(db.String(20), default='draft')  # draft | sent | discarded
    generated_at  = db.Column(db.DateTime, default=datetime.utcnow)
    generated_by  = db.Column(db.String(20))
    sent_at       = db.Column(db.DateTime)

    def to_dict(self):
        return {
            'id': self.id, 'lead_id': self.lead_id, 'company_id': self.company_id,
            'channel': self.channel, 'subject': self.subject or '',
            'body': self.body or '',
            # The product, not the model id. The column keeps
            # the id: it says how this draft was actually
            # made, which is the question asked when one
            # reads oddly. See app/services/ai_branding.py.
            'model': _ai_display(self.model),
            'status': self.status,
            'generated_at': str(self.generated_at)[:16],
            'generated_by': self.generated_by or '',
        }


class ImportBatch(db.Model):
    """Preview → commit staging for bulk Excel/CSV imports."""
    __tablename__ = 'import_batches'
    id            = db.Column(db.Integer, primary_key=True)
    kind          = db.Column(db.String(30), nullable=False)  # leads | companies | contacts | agents
    filename      = db.Column(db.String(255))
    header_map    = db.Column(db.Text)         # JSON: {"Company Name": "company", ...}
    total_rows    = db.Column(db.Integer, default=0)
    valid_rows    = db.Column(db.Integer, default=0)
    error_rows    = db.Column(db.Integer, default=0)
    duplicate_rows= db.Column(db.Integer, default=0)
    preview_data  = db.Column(db.Text)         # JSON: full parsed rows for review
    committed     = db.Column(db.Boolean, default=False)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
    created_by    = db.Column(db.String(20))
    committed_at  = db.Column(db.DateTime)


class Competitor(db.Model):
    """Competitor tagged on an opportunity/lead (per workflow diagram)."""
    __tablename__ = 'competitors'
    id            = db.Column(db.Integer, primary_key=True)
    lead_id       = db.Column(db.Integer, db.ForeignKey('leads.id'),
                              nullable=False, index=True)
    name          = db.Column(db.String(200), nullable=False)
    quoted_price  = db.Column(db.Numeric(15, 2))
    strength      = db.Column(db.String(200))   # short note on why competitive
    weakness      = db.Column(db.String(200))
    notes         = db.Column(db.Text)
    added_by      = db.Column(db.String(20))
    added_at      = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id, 'lead_id': self.lead_id, 'name': self.name,
            'quoted_price': float(self.quoted_price) if self.quoted_price else None,
            'strength': self.strength or '', 'weakness': self.weakness or '',
            'notes': self.notes or '',
            'added_by': self.added_by or '',
            'added_at': str(self.added_at)[:16],
        }


# ─── v2026-08 — Email ingestion visibility log (mailbox mode) ────────
class EmailEvent(db.Model):
    """One row per notification received in mailbox / webhook mode.
    Powers the admin Email Inbox visibility page and troubleshooting."""
    __tablename__ = 'email_events'
    id                   = db.Column(db.Integer, primary_key=True)
    received_at          = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    mailbox              = db.Column(db.String(200))
    internet_message_id  = db.Column(db.String(400), index=True)
    subject              = db.Column(db.String(250))
    # received | processing | processed | lead_created | skipped | failed | rejected
    status               = db.Column(db.String(20), default='received', index=True)
    reason               = db.Column(db.String(300))
    lead_id              = db.Column(db.Integer, db.ForeignKey('leads.id'),
                                     nullable=True, index=True)
    payload_json         = db.Column(db.Text)
    # This table already logs every message with a status and a reason,
    # so the classification belongs here rather than in a parallel one.
    classification       = db.Column(db.String(32), index=True)
    confidence           = db.Column(db.Integer)
    duplicate_score      = db.Column(db.Integer)
    matched_lead_id      = db.Column(db.Integer, index=True)
    decided_by           = db.Column(db.String(40))   # which rule fired

    def to_dict(self):
        return {
            'id': self.id,
            'received_at': str(self.received_at)[:19],
            'mailbox': self.mailbox,
            'internet_message_id': self.internet_message_id,
            'subject': self.subject,
            'status': self.status,
            'reason': self.reason,
            'lead_id': self.lead_id,
        }


# v2026-09-06 — Templates are served under URL_PREFIX (/CRM behind nginx),
# so every internal link has to carry it.  `url_prefix` is exposed to every
# template for exactly that: href="{{ url_prefix }}/quotes".  Without it a
# link resolves at the domain root and nginx answers 404.
@app.context_processor
def _inject_url_prefix():
    prefix = (os.environ.get('URL_PREFIX') or '').rstrip('/')

    def crm_url(path=''):
        """Prefix an internal path, safely.

        Idempotent, and leaves external or in-page links alone — routes
        stored in the database (TaskInstance.action_route,
        Notification.action_url) pass through here, and double-prefixing
        them would 404 exactly like not prefixing them does.
        """
        p = str(path or '').strip()
        if not p:
            return prefix + '/'
        if p.startswith(('http://', 'https://', '//', '#', 'mailto:', 'tel:')):
            return p
        if prefix and (p == prefix or p.startswith(prefix + '/')):
            return p
        return prefix + '/' + p.lstrip('/')

    def can(perm):
        try:
            from app.access.service import can as _can
            return _can(perm)
        except Exception:
            return False

    return {'url_prefix': prefix, 'crm_url': crm_url, 'can': can,
            'asset_v': _asset_version()}


#: Worked out once per process and kept: a stylesheet is read on
#: every page and the answer only changes when a deploy restarts us.
_ASSET_V = None


def _asset_version():
    """A token for `?v=` on the stylesheets, so a phone picks up a
    deploy without being told to hard-refresh.

    CRM-UI-01, 17 November: Stage 1 and 2 were live and still looked
    like the old CRM on phones that had the CSS cached. A changed
    URL is the only thing a browser reliably treats as a different
    file.

    It is the newest modification time across static/css, not the git
    hash: the deploy writes those files, the version follows what was
    actually written, and it needs no git and no subprocess at boot.
    """
    global _ASSET_V
    if _ASSET_V:
        return _ASSET_V
    newest = 0.0
    try:
        css = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           'static', 'css')
        for name in os.listdir(css):
            if name.endswith('.css'):
                newest = max(newest, os.path.getmtime(
                    os.path.join(css, name)))
    except Exception:                                     # noqa: BLE001
        newest = 0.0
    _ASSET_V = format(int(newest), 'x') if newest else 'dev'
    return _ASSET_V


# ─────────────────── AUTH ROUTES ───────────────────

@app.route('/')
def index():
    """Where a person lands after signing in.

    CRM-COCKPIT-LINKS-01, 31 October 2026: the Cockpit, for everybody
    it is switched on for. Until then administrators landed on
    /dashboard and everyone else on /my-work, so two groups of people
    had never seen the same screen.

    `default_landing_page` is deliberately *not* consulted for this.
    Its column default is 'my_work' (scripts/2026_09_04_crm_foundation
    .py), so every row carries a value nobody chose — honouring it
    would mean the Cockpit became the landing page for no one at all.
    A person who writes 'my_work' or 'dashboard' there today is
    expressing the old default rather than a preference.

    So while the cockpit is on for somebody, it is where they land.
    The column still decides for everybody the flag does not cover,
    exactly as it did.

    The flag is read per person, because /crm2 404s for anybody the
    pilot does not cover: landing them on it would replace "nobody
    can find the cockpit" with "signing in shows a 404".
    """
    if 'emp_code' not in session:
        return redirect(url_for('login'))
    try:
        emp = Employee.query.filter_by(emp_code=session['emp_code']).first()
        pref = getattr(emp, 'default_landing_page', None) if emp else None
        role = (emp.role if emp else session.get('role')) or ''
        if _cockpit_on():
            return redirect('/crm2')
        if pref in ('my_work', 'dashboard'):
            target = pref
        elif role in ('admin', 'procam_admin'):
            target = 'dashboard'
        else:
            target = 'my_work'
        if target == 'my_work':
            return redirect('/my-work')
    except Exception:
        pass
    return redirect(url_for('dashboard'))


def _cockpit_on():
    """Is the cockpit switched on for the person signed in?

    One answer, used by the landing redirect and by the links in both
    menus, so a person is never sent to a page their own flag closes.
    """
    try:
        from app.services import flags
        return bool(flags.on_for('FEATURE_CRM2', session.get('emp_code')))
    except Exception:                                     # noqa: BLE001
        return False

@app.route('/healthz')
@limiter.limit("60/minute")
def healthz():
    """For the load balancer and uptime monitoring. No login, no data.

    200 when the process is up and the database answers a query; 503
    otherwise. Deliberately says nothing else — no version, no counts —
    because anyone can call it.
    """
    from sqlalchemy import text as _sql
    try:
        db.session.execute(_sql('SELECT 1'))
        return jsonify(ok=True), 200
    except Exception:
        db.session.rollback()
        app.logger.exception('healthz: database check failed')
        return jsonify(ok=False), 503


@app.route('/login', methods=['GET', 'POST'])
@limiter.limit("5/minute;20/hour", methods=['POST'])
def login():
    if request.method == 'POST':
        data = request.get_json()
        emp_code = (data.get('emp_code') or '').strip().upper()
        password = data.get('password') or ''
        emp = Employee.query.filter_by(emp_code=emp_code, is_active=True).first()
        now = datetime.utcnow()
        if emp is not None and emp.locked_until and emp.locked_until > now:
            minutes = max(1, int((emp.locked_until - now).total_seconds()
                                 // 60) + 1)
            return jsonify({'ok': False, 'code': 'locked',
                            'error': f'Too many failed sign-ins. Try again '
                                     f'in {minutes} minute(s), or ask an '
                                     f'administrator to reset your '
                                     f'password.'}), 429
        if emp and emp.check_password(password):
            if (emp.must_change_pw and emp.temp_password_expires_at
                    and emp.temp_password_expires_at < now):
                return jsonify({'ok': False, 'code': 'temp_expired',
                                'error': 'This temporary password has '
                                         'expired. Ask an administrator to '
                                         'issue a new one.'}), 401
            emp.failed_logins = 0
            emp.locked_until = None
            db.session.commit()
            session['sv'] = emp.session_version or 0
            session['emp_code'] = emp.emp_code
            session['name']     = emp.name
            session['role']     = emp.role
            session['vertical'] = emp.vertical or ''
            session['must_change_pw'] = bool(emp.must_change_pw)
            from app.services import audit as _audit
            _audit.record('auth.login_success', 'employee', emp.emp_code,
                          actor=emp.emp_code, commit=True)
            return jsonify({'ok': True, 'must_change': emp.must_change_pw, 'role': emp.role})
        from app.services import audit as _audit
        # The code typed is kept (it is not a secret); the password never is.
        _audit.record('auth.login_failure', 'employee', emp_code[:20] or None,
                      actor=(emp_code[:20] or 'anonymous'),
                      new={'known_active_account': emp is not None})
        if emp is not None:
            # Counted per account, in the database, so the limit holds
            # across gunicorn workers — the per-IP rate limit does not.
            emp.failed_logins = (emp.failed_logins or 0) + 1
            if emp.failed_logins >= LOGIN_LOCK_AFTER:
                emp.locked_until = now + LOGIN_LOCK_FOR
                emp.failed_logins = 0
                _audit.record('auth.account_locked', 'employee', emp.emp_code,
                              actor=emp.emp_code,
                              new={'locked_until': emp.locked_until})
        db.session.commit()
        return jsonify({'ok': False, 'error': 'Invalid Employee Code or Password'}), 401

    return render_template('login.html')

@app.route('/change-password', methods=['POST'])
def change_password():
    if 'emp_code' not in session:
        return jsonify({'ok': False}), 401
    data = request.get_json()
    emp = Employee.query.filter_by(emp_code=session['emp_code']).first()
    if not emp:
        return jsonify({'ok': False}), 404
    if not emp.check_password(data.get('current', '')):
        return jsonify({'ok': False, 'error': 'Current password incorrect'}), 400
    new_pw = data.get('new_password', '')
    problem = password_problem(new_pw, emp)
    if problem:
        return jsonify({'ok': False, 'error': problem}), 400
    if emp.check_password(new_pw):
        return jsonify({'ok': False, 'error': 'Choose a password different '
                        'from the current one'}), 400
    g.audit_reason = 'changed by the account holder'
    emp.set_password(new_pw)
    emp.must_change_pw = False
    emp.temp_password_expires_at = None
    # Every other session ends; this one continues under the new version.
    emp.session_version = (emp.session_version or 0) + 1
    db.session.commit()
    session['must_change_pw'] = False
    session['sv'] = emp.session_version
    return jsonify({'ok': True})

@app.route('/api/account/sessions/revoke', methods=['POST'])
def api_revoke_my_sessions():
    """Sign out every other device. This session continues."""
    code = session.get('emp_code')
    if not code:
        return jsonify(ok=False, error='Not authenticated'), 401
    emp = Employee.query.filter_by(emp_code=code).first()
    if emp is None:
        return jsonify(ok=False, error='Not found'), 404
    emp.session_version = (emp.session_version or 0) + 1
    from app.services import audit as _audit
    _audit.record('auth.sessions_revoked', 'employee', code)
    db.session.commit()
    session['sv'] = emp.session_version
    return jsonify(ok=True)


@app.route('/logout', methods=['POST'])
def logout():
    if session.get('emp_code'):
        from app.services import audit as _audit
        _audit.record('auth.logout', 'employee', session.get('emp_code'),
                      commit=True)
    session.clear()
    return redirect(url_for('login'))

# ─────────────────── MAIN APP ───────────────────

@app.route('/leads/<int:lid>')
def lead_deeplink(lid):
    """Deep link used by notification emails.

    Logged in  → straight to the app with the lead open.
    Logged out → the login page, remembering where to go afterwards, so the
                 recipient lands on the lead rather than a generic dashboard.
    """
    if 'emp_code' not in session:
        return redirect(url_for('login', next=f'/leads/{lid}'))
    return redirect(url_for('dashboard') + f'?lead={lid}')


@app.route('/app')
def dashboard():
    if 'emp_code' not in session:
        return redirect(url_for('login'))
    emp = Employee.query.filter_by(emp_code=session['emp_code']).first()
    if emp and emp.must_change_pw:
        return render_template('change_password.html', emp=emp)
    return render_template('app.html', emp=emp)

# ─────────────────── API: EMPLOYEES ───────────────────

def require_auth(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'emp_code' not in session:
            return jsonify({'error': 'Not authenticated'}), 401
        return f(*args, **kwargs)
    return decorated

MIN_PASSWORD_LENGTH = 10
LOGIN_LOCK_AFTER = 8
LOGIN_LOCK_FOR = timedelta(minutes=15)
TEMP_PASSWORD_VALID_FOR = timedelta(hours=72)

#: Passwords people choose first. Checked case-insensitively, with any
#: trailing digits and punctuation removed, so "Procam@2026" is caught too.
_COMMON_PASSWORDS = {
    'password', 'passw0rd', 'procam', 'procamgroup', 'procamlogistics',
    'welcome', 'qwerty', 'qwertyuiop', 'admin', 'administrator', 'letmein',
    'changeme', 'iloveyou', 'abcdefgh', 'abcdef', 'monkey', 'india',
    'logistics', 'crm', 'sunshine', 'test', 'default', 'secret', 'login',
}


def password_problem(pw, emp=None):
    """Why a new password is not acceptable, or None."""
    pw = pw or ''
    if len(pw) < MIN_PASSWORD_LENGTH:
        return f'Password must be at least {MIN_PASSWORD_LENGTH} characters'
    if emp is not None and emp.emp_code and \
            emp.emp_code.lower() in pw.lower():
        # The old default was the code itself; a code with a suffix is the
        # second thing anyone would try.
        return 'Your password cannot contain your employee code'
    if len(set(pw)) < 4:
        return 'Use more varied characters'
    stem = re.sub(r'[\d\W_]+$', '', pw.lower())
    if stem in _COMMON_PASSWORDS or pw.lower() in _COMMON_PASSWORDS:
        return 'That password is too common — choose another'
    return None


def _temporary_password():
    """A one-time password an admin hands over. Replaces "the employee
    code in lowercase", which anyone who knew a colleague's code could
    use before they did."""
    alphabet = 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789'
    return ''.join(secrets.choice(alphabet) for _ in range(12))


@app.before_request
def _session_guard():
    """Two things a cookie alone cannot know.

    A deactivated employee's session used to keep working until the
    cookie expired (8 hours): login checked is_active, nothing after it
    did. And must_change_pw was enforced only by the /app page — every
    /api route answered someone still on a default password.
    """
    code = session.get('emp_code')
    if not code or request.endpoint == 'static':
        return None
    row = (Employee.query.with_entities(
               Employee.is_active, Employee.role, Employee.vertical,
               Employee.session_version)
           .filter_by(emp_code=code).first())
    if row is not None and not row.is_active:
        session.clear()
        if _api_request():
            return jsonify(ok=False, code='inactive',
                           error='This account is no longer active.'), 401
        return redirect(url_for('login'))
    if row is not None and (session.get('sv') or 0) != (row.session_version
                                                        or 0):
        # The password was reset, the account signed out everywhere, or
        # it was deactivated and restored: this session predates that.
        session.clear()
        if _api_request():
            return jsonify(ok=False, code='session_revoked',
                           error='Please sign in again.'), 401
        return redirect(url_for('login'))
    if row is not None:
        # Role and vertical used to be read once at sign-in, so a demotion
        # took effect only at the next login. Every legacy role check reads
        # the session, so keeping it current fixes them all at once.
        if session.get('role') != row.role:
            session['role'] = row.role
        if (session.get('vertical') or '') != (row.vertical or ''):
            session['vertical'] = row.vertical or ''
    if session.get('must_change_pw') and _api_request():
        return jsonify(ok=False, code='password_change_required',
                       error='Change your password before continuing.'), 403
    return None


def _refuse_super_target(emp):
    """Only the super admin may change the super admin's account.

    Otherwise any admin could reset its password, deactivate it or
    change its role — taking over the one account that owns access."""
    from app.access.service import is_super
    if getattr(emp, 'is_super_admin', False) and not is_super():
        return jsonify({'error': 'Only the super admin can change the '
                                 'super admin account'}), 403
    return None


def _matrix_can(perm):
    """The Access Matrix, asked from app.py. Legacy checks here used the
    role name; the matrix is the one authority on who may do what."""
    from app.access.service import can
    return can(perm)


def _scope_reaches(emp_code):
    """Whether the signed-in user's data scope covers this owner."""
    from app.access import scope as _scope
    sc = _scope.current()
    return sc.codes is None or sc.reaches(emp_code or '')


def _scope_is_own():
    from app.access import scope as _scope
    codes = _scope.current().codes
    return codes is not None and len(codes) <= 1


def require_permission(perm):
    """Route decorator: the signed-in user must hold ``perm``."""
    from functools import wraps

    def deco(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if not _matrix_can(perm):
                return jsonify({'error': 'You do not have access to this. '
                                         'Ask an administrator.',
                                'need': perm}), 403
            return f(*args, **kwargs)
        return decorated
    return deco


def require_admin(f):
    """Kept for compatibility; routes now name the permission they need
    (require_permission). This asks the matrix for access administration."""
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        if not _matrix_can('admin.access'):
            return jsonify({'error': 'Admin access required'}), 403
        return f(*args, **kwargs)
    return decorated

def _require_lead_access(lid):
    """Return the Lead if the current user can access it, else 403.

    v2026-09-01 — closed the `and lead.assigned_to and` short-circuit
    that granted access to any unassigned lead.
    v2026-09-13 — Phase 0: reads the Access Matrix through
    app.access.scope instead of session['role'], so this per-record
    check and the list query can no longer disagree about the same
    lead. A secondary PIC now reaches the lead they monitor, which the
    role check refused.
    """
    from app.access import scope as _scope

    lead = Lead.query.get_or_404(lid)
    if not _scope.may_view(lead):
        abort(403, 'Not your lead')
    return lead

@app.route('/api/me')
@require_auth
def api_me():
    emp = Employee.query.filter_by(emp_code=session['emp_code']).first()
    out = emp.to_dict() if emp else {}
    # How many block recommendations are waiting on this person. The
    # menu shows it as a count, so an approval does not sit unnoticed
    # between the email arriving and somebody remembering it.
    try:
        from app.models.restriction import ClientRestriction, RECOMMENDED
        from app.services import restriction_register as _register
        out['restrictions_pending'] = (
            ClientRestriction.query.filter_by(status=RECOMMENDED).count()
            if _register.can_approve() else 0)
    except Exception:
        out['restrictions_pending'] = 0
    return jsonify(out)

@app.route('/api/employees', methods=['GET'])
@require_auth
def api_employees():
    if not _matrix_can('admin.employees'):
        # Non-admins: the assignment dropdowns, and the PIC's own work
        # address.
        #
        # CRM-WA-01 §3 — "leads show no PIC email". This is why. The
        # projection was narrowed for the dropdowns, which need a code
        # and a name, and that quietly removed the one field anybody
        # needed in order to contact the person in charge of a lead.
        # An admin saw it (the full to_dict below) and the sales team
        # did not, which is exactly the shape of a bug nobody can
        # reproduce.
        #
        # It is a colleague's work address, and withholding it here was
        # inconsistent rather than protective: /people/<code> (the PIC
        # 360 screen, app/pic360) shows the same address, and every
        # notification the CRM sends carries it. The mobile number is
        # deliberately still not included — nothing in the CRM shows
        # that in bulk.
        #
        # 19 Nov: SCOPED, which is the half that was missing. The
        # precedent above is narrower than what this did. /people/
        # <code> refuses with `p360.may_view`, so a vertical head sees
        # their own vertical and not every colleague — and this was
        # handing every active employee's address to anybody signed in,
        # in one call. The same gate now decides each address, so the
        # two cannot disagree about who is reachable.
        #
        # THE LIST ITSELF IS NOT FILTERED, deliberately. These rows are
        # the owner and assignee pickers: they need every assignable
        # person's code and name, and a rep with OWN scope would
        # otherwise find nobody but themselves in a reassignment
        # dropdown. What was over-shared is the address, so that is
        # what is scoped; a code and a name are already on every lead
        # row the user can see.
        from app.pic360 import service as p360
        reach = p360.visible_codes()        # None = unrestricted
        me = session.get('emp_code') or ''
        emps = Employee.query.filter_by(is_active=True).with_entities(
            Employee.emp_code, Employee.name, Employee.vertical,
            Employee.role, Employee.email).all()

        def _may(e):
            # Your own address is always yours to see, whatever the
            # scope says: a picker that cannot show you your own
            # address is a bug, not a precaution.
            return reach is None or e.emp_code == me or e.emp_code in reach

        # `email_hidden` matters more than it looks. The lead screen
        # prints "No email address on this employee's record — CRM mail
        # to them cannot be delivered" when the address is blank, and
        # for a withheld one that is a lie about the data that would
        # send somebody to fix a record that is already correct. An
        # empty address and an address that is not yours to see are
        # different answers and have to read differently.
        out = []
        for e in emps:
            may = _may(e)
            row = {'emp_code': e.emp_code, 'name': e.name,
                   'vertical': e.vertical, 'role': e.role,
                   'email': (e.email or '') if may else ''}
            if not may:
                row['email_hidden'] = True
            out.append(row)
        return jsonify(out)
    emps = Employee.query.order_by(Employee.name).all()
    return jsonify([e.to_dict() for e in emps])

@app.route('/api/employees', methods=['POST'])
@require_auth
@require_permission('admin.employees')
def api_create_employee():
    d = request.get_json()
    # Validate emp_code unique
    if Employee.query.filter_by(emp_code=d['emp_code'].upper()).first():
        return jsonify({'error': 'Employee code already exists'}), 400
    # An address that cannot receive mail is the commonest reason a
    # person is told nothing by the CRM, and it is invisible: a
    # notification that was never sent leaves no row in the email log.
    # Refused here, where somebody is looking at the form, rather than
    # discovered weeks later.
    from app.services import employee_email
    verdict = employee_email.check(d.get('email'),
                                   emp_code=(d.get('emp_code') or '').upper(),
                                   required=False)
    if not verdict['ok']:
        return jsonify({'error': ' '.join(verdict['errors'])}), 400

    emp = Employee(
        emp_code    = d['emp_code'].upper().strip(),
        name        = d['name'].strip(),
        # Empty is stored as no email: email is unique, and a second
        # employee created without one used to fail with a server error.
        email       = (d.get('email') or '').strip() or None,
        mobile      = d.get('mobile','').strip(),
        department  = d.get('department',''),
        designation = d.get('designation',''),
        vertical    = d.get('vertical',''),
        role        = d.get('role','user'),
        industries  = json.dumps(d.get('industries',[])),
        joined_on   = date.today(),
        must_change_pw = True
    )
    temp = _temporary_password()
    emp.set_password(temp)
    emp.temp_password_expires_at = datetime.utcnow() + TEMP_PASSWORD_VALID_FOR
    db.session.add(emp)
    db.session.commit()
    app.logger.warning('employee_change action=create actor=%s target=%s '
                       'role=%s', session.get('emp_code'), emp.emp_code,
                       emp.role)
    return jsonify({'ok': True, 'id': emp.id, 'temp_password': temp,
                    'message': f'Employee {emp.name} created. They must '
                               f'change the temporary password at first '
                               f'login.'})

@app.route('/api/employees/<int:eid>', methods=['PUT'])
@require_auth
@require_permission('admin.employees')
def api_update_employee(eid):
    emp = Employee.query.get_or_404(eid)
    refused = _refuse_super_target(emp)
    if refused:
        return refused
    d = request.get_json()
    if 'email' in d:
        from app.services import employee_email
        verdict = employee_email.check(d.get('email'), emp_code=emp.emp_code,
                                       ignore_id=emp.id, required=False)
        if not verdict['ok']:
            return jsonify({'error': ' '.join(verdict['errors'])}), 400
        if verdict['warnings']:
            # A shared departmental mailbox is sometimes what a
            # department wants, and the CRM is not in a position to
            # overrule it. Saved, and said.
            body_warnings = verdict['warnings']
        else:
            body_warnings = []
    else:
        body_warnings = []
    # A leaver does not come back by having one checkbox ticked. The
    # Activate button and this endpoint are the same call, so the guard
    # lives here rather than in the screen.
    from app.services import leavers
    _refused_back = leavers.refuse_reactivation(emp, d)
    if _refused_back:
        return jsonify({'error': _refused_back}), 400

    # Clearing the address stores nothing, not a blank. `email` is
    # unique: two rows holding '' are a duplicate and the second save
    # fails with a server error, while two rows holding NULL are fine.
    # Same reason the seeder stopped writing '' — and Employee Master
    # now has an Edit, so clearing one is a thing a person can do.
    if 'email' in d:
        d['email'] = (d.get('email') or '').strip() or None
    changed = []
    for field in ('name','email','mobile','department','designation','vertical',
                  'role','is_active','is_vertical_head'):
        if field in d:
            if getattr(emp, field) != d[field]:
                changed.append(field)
            setattr(emp, field, d[field])
    if 'industries' in d:
        emp.industries = json.dumps(d['industries'])
    # Somebody who has come back. Only the clearing direction: the
    # marking direction goes through app/services/leavers.mark_left,
    # which also ends their sessions and writes the batch row an undo
    # reads.
    if 'left_on' in d and not d.get('left_on') and emp.left_on:
        emp.left_on, emp.left_note = None, None
        changed.append('left_on')
    body = {'ok': True}
    if body_warnings:
        body['warnings'] = body_warnings
    if d.get('is_active') is False or d.get('revoke_sessions'):
        emp.session_version = (emp.session_version or 0) + 1
    if d.get('reset_password'):
        g.audit_reason = 'temporary password issued by an administrator'
        temp = _temporary_password()
        emp.set_password(temp)
        emp.must_change_pw = True
        emp.temp_password_expires_at = (datetime.utcnow()
                                        + TEMP_PASSWORD_VALID_FOR)
        emp.failed_logins, emp.locked_until = 0, None
        # Whoever held the old password is signed out everywhere.
        emp.session_version = (emp.session_version or 0) + 1
        body['temp_password'] = temp
        changed.append('password_reset')
    db.session.commit()
    if 'vertical' in changed or 'is_vertical_head' in changed:
        # The vertical head master and this flag answer the same
        # question, and a person moved between verticals by hand here
        # would otherwise leave the master naming them for a vertical
        # they have left.
        try:
            from app.services import vertical_heads
            vertical_heads.cache_clear()
        except Exception:
            pass
    if changed:
        app.logger.warning('employee_change action=update actor=%s target=%s '
                           'fields=%s', session.get('emp_code'),
                           emp.emp_code, ','.join(changed))
    return jsonify(body)

@app.route('/api/employees/<int:eid>', methods=['DELETE'])
@require_auth
@require_permission('admin.employees')
def api_deactivate_employee(eid):
    emp = Employee.query.get_or_404(eid)
    refused = _refuse_super_target(emp)
    if refused:
        return refused
    app.logger.warning('employee_change action=deactivate actor=%s target=%s',
                       session.get('emp_code'), emp.emp_code)
    emp.is_active = False
    emp.session_version = (emp.session_version or 0) + 1
    db.session.commit()
    return jsonify({'ok': True})

# ─────────────────── API: LEADS ───────────────────

def leads_for_user():
    """Return leads visible to current session user (legacy 2-tier)."""
    q, _ = _scope_for_current_session()
    return q


# ────────────────────────────────────────────────────────────────
#   DASHBOARD-V2 SCOPE ENGINE
#   Single source of truth for "which leads is this user allowed
#   to see?" Every dashboard endpoint funnels through this.
# ────────────────────────────────────────────────────────────────
def _scope_for_current_session():
    """Return (leads_query, allowed_emp_codes_set).

    v2026-09-13 — Phase 0. This used to be a third, independent answer
    to "what may this user see?", driven by session['role'] and a walk
    of the reporting tree, while Reports and PIC 360 read the Access
    Matrix. They disagreed: somebody set to *whole company* in the
    matrix but without role='admin' saw everything in Reports and only
    their own leads here, and both were "correct".

    It now delegates to app.access.scope, so the Access screen shows
    what is actually enforced. The contract is unchanged — callers still
    get a query and a concrete set of employee codes.

    Two behaviour changes, both deliberate:
      * a vertical-scoped viewer sees their whole vertical, not only
        their direct reports — the definition Reports and PIC 360
        already used;
      * an admin narrowed in the matrix is now actually narrowed.
    """
    from app.access import scope as _scope

    sc = _scope.current()
    q = _scope.leads(sc=sc)
    if sc.codes is None:
        return q, {e.emp_code for e in Employee.query.all() if e.emp_code}
    return q, set(sc.codes)


def _apply_dashboard_filters(q, args):
    """Layer the common filter-bar filters on top of a scoped query.

    Recognised query-string params:
      from_date, to_date, vertical, industry, state, stage, pic,
      opp_stage, source, lost_reason, ageing_bucket, mode
    """
    from sqlalchemy import and_
    _stage = (args.get('stage') or '').strip()
    _vert  = (args.get('vertical') or '').strip()
    _ind   = (args.get('industry') or '').strip()
    _st    = (args.get('state') or '').strip()
    _pic   = (args.get('pic') or '').strip()
    _oppst = (args.get('opp_stage') or '').strip()
    _src   = (args.get('source') or '').strip()
    _lost  = (args.get('lost_reason') or '').strip()
    _mode  = (args.get('mode') or '').strip()
    _age   = (args.get('ageing_bucket') or '').strip()
    _from  = (args.get('from_date') or '').strip()
    _to    = (args.get('to_date') or '').strip()

    if _stage: q = q.filter(Lead.stage == _stage)
    if _vert:  q = q.filter(Lead.procam_vertical == _vert)
    if _ind:   q = q.filter(Lead.industry == _ind)
    if _st:    q = q.filter(Lead.state == _st)
    if _pic:   q = q.filter(Lead.assigned_to == _pic)
    if _oppst: q = q.filter(Lead.opp_stage == _oppst)
    if _src:   q = q.filter(Lead.source == _src)
    if _lost:  q = q.filter(Lead.lost_reason == _lost)
    # Sea / Air / Multimodal. Only Freight Forwarding leads carry one,
    # so filtering by it narrows to that vertical by implication
    # rather than by an extra clause nobody asked for.
    if _mode:  q = q.filter(Lead.mode == _mode)
    # v2026-08 — scope=mailbox filters to leads that came in via the
    # mailbox ingest (leads@procamgroup.in). Historical imports and
    # manual entries are hidden. scope=all (or unset) = everything.
    _scope = (args.get('scope') or '').strip().lower()
    if _scope == 'mailbox':
        q = q.filter(Lead.source == 'email',
                     Lead.email_message_id.isnot(None))
    # Date range uses onboarded_date (creation cohort). Later phases can
    # switch based on `date_field` param — kept simple for now.
    if _from:
        try:
            d = datetime.strptime(_from, '%Y-%m-%d').date()
            q = q.filter(Lead.onboarded_date >= d)
        except ValueError: pass
    if _to:
        try:
            d = datetime.strptime(_to, '%Y-%m-%d').date()
            q = q.filter(Lead.onboarded_date <= d)
        except ValueError: pass
    # Ageing bucket applies against stage_entered_at (else updated_at).
    if _age in ('0-7', '8-15', '16-30', '31-60', '60+'):
        from sqlalchemy import func as _f, or_
        today = date.today()
        col = db.func.coalesce(Lead.stage_entered_at, Lead.updated_at)
        # SQLite doesn't have INTERVAL — do day math via julianday / date.
        # Portable: filter on Python-side date bounds.
        if   _age == '0-7':   lo, hi = today - timedelta(days=7),   today
        elif _age == '8-15':  lo, hi = today - timedelta(days=15),  today - timedelta(days=8)
        elif _age == '16-30': lo, hi = today - timedelta(days=30),  today - timedelta(days=16)
        elif _age == '31-60': lo, hi = today - timedelta(days=60),  today - timedelta(days=31)
        else:                 lo, hi = date(1970, 1, 1),            today - timedelta(days=61)
        q = q.filter(col >= lo, col <= hi)
    return q

@app.route('/api/leads', methods=['GET'])
@require_auth
def api_leads():
    # CRM-USER-ISSUES-02NOV §1 — archived leads are out of every list
    # by default; the exclusion lives in app/access/scope.leads so it
    # is one rule rather than one per screen. This is the filter that
    # shows them again, which is what makes an archive reversible in
    # practice: a lead nobody can list is a lead nobody can restore.
    #   archived=only  just the archived ones
    #   archived=all   both, for a search that should not miss one
    _arch = (request.args.get('archived') or '').strip().lower()
    if _arch in ('only', '1', 'true', 'yes', 'all'):
        from app.access import scope as _arch_scope
        q = _arch_scope.leads(sc=_arch_scope.current(),
                              include_archived=True)
        if _arch != 'all':
            q = q.filter(Lead.is_archived.is_(True))
    else:
        q = leads_for_user()
    # Filters
    stage   = request.args.get('stage','')
    vert    = request.args.get('vertical','')
    ind     = request.args.get('industry','')
    src     = request.args.get('source','')
    asgn    = request.args.get('assigned','')
    srch    = (request.args.get('q') or '').strip()
    if stage:  q = q.filter_by(stage=stage)
    if vert:   q = q.filter_by(procam_vertical=vert)
    if ind:    q = q.filter_by(industry=ind)
    if src:    q = q.filter_by(source=src)
    if asgn and session.get('role')=='admin': q = q.filter_by(assigned_to=asgn)
    # v2026-08 — scope=mailbox restricts to leads that landed via the
    # leads@procamgroup.in mailbox pipeline. Hides imports + manual + others.
    scope = (request.args.get('scope') or '').strip().lower()
    if scope == 'mailbox':
        q = q.filter(Lead.source == 'email',
                     Lead.email_message_id.isnot(None))
    # v2026-08 — Relevance filter: Relevant / Not Relevant / Undecided.
    # Also accept `hide_irrelevant=1` to suppress Not-Relevant rows.
    relv = (request.args.get('relevance') or '').strip()
    if relv:
        q = q.filter(Lead.relevance == relv)
    if request.args.get('hide_irrelevant') in ('1', 'true', 'yes'):
        q = q.filter((Lead.relevance == None) | (Lead.relevance != 'Not Relevant'))
    ctry = (request.args.get('country') or '').strip()
    if ctry:
        q = q.filter(Lead.country == ctry)
    cty = (request.args.get('city') or '').strip()
    if cty:
        q = q.filter(Lead.city == cty)
    # The search runs in SQL. It used to run in Python *after* the
    # limit, which meant searching the newest 300 leads and reporting
    # "no results" for anything older — a silent wrong answer, and the
    # real cost of the cap.
    if srch:
        like = f'%{srch.lower()}%'
        _clauses = [
            db.func.lower(db.func.coalesce(Lead.company, '')).like(like),
            db.func.lower(db.func.coalesce(Lead.project, '')).like(like),
            db.func.lower(db.func.coalesce(Lead.state, '')).like(like),
            db.func.lower(db.func.coalesce(Lead.industry, '')).like(like),
            db.func.lower(db.func.coalesce(Lead.pic, '')).like(like),
            db.func.lower(db.func.coalesce(Lead.email, '')).like(like),
            db.func.lower(db.func.coalesce(Lead.city, '')).like(like),
        ]
        # CRM-MAIL-2026-11-11 §4: "search by company or lead number".
        # A number typed into this box meant the lead number to
        # everybody who typed one, and matched nothing. One OR with
        # the rest, not a second filter: ANDed, "10291" would have to
        # appear in the company name as well.
        _digits = srch.lstrip('#').strip()
        if _digits.isdigit():
            _clauses.append(Lead.id == int(_digits))
        q = q.filter(db.or_(*_clauses))

    q = _order_leads(q, request.args.get('sort'), request.args.get('dir'))

    total = q.order_by(None).count()
    page, size, paginated = _page_args()
    rows = q.limit(size).offset((page - 1) * size).all()

    body = [l.to_dict() for l in rows]
    if paginated:
        # The shape a paginated caller asked for.
        payload = jsonify({'items': body, 'total': total, 'page': page,
                           'size': size,
                           'pages': max(1, (total + size - 1) // size)})
    else:
        # The shape every existing caller expects. Kept, because
        # changing it silently would break the lead list, the deep
        # links and anything anyone has scripted against it.
        payload = jsonify(body)
    # Carried either way, so even a legacy caller can say "1-50 of
    # 1,064" without asking twice.
    payload.headers['X-Total-Count'] = str(total)
    return payload


#: What the list may be sorted by, and the column behind each. An
#: allow-list rather than getattr: a sort parameter that reaches the
#: ORM by name is a way to order by, and so infer, any column.
_LEAD_SORTS = {
    'received': 'received_at', 'created': 'created_at',
    'company': 'company', 'stage': 'stage', 'value': 'estimated_value_inr',
    'followup': 'followup_date', 'updated': 'updated_at',
}

#: Rows per page. The old behaviour was 300 with no way past it; this
#: is the ceiling on one request, not on the data.
MAX_PAGE_SIZE = 500
DEFAULT_PAGE_SIZE = 50


def _page_args():
    """(page, size, was_asked_for). `limit` still works."""
    args = request.args
    asked = bool(args.get('page') or args.get('size'))
    try:
        page = max(1, int(args.get('page') or 1))
    except (TypeError, ValueError):
        page = 1
    raw_size = args.get('size') or args.get('limit') or (
        DEFAULT_PAGE_SIZE if asked else 300)
    try:
        size = int(raw_size)
    except (TypeError, ValueError):
        size = DEFAULT_PAGE_SIZE
    return page, max(1, min(size, MAX_PAGE_SIZE)), asked


def _order_leads(q, sort=None, direction=None):
    """Newest first, by when the enquiry reached us.

    `received_at` with `created_at` behind it: the column is new, and
    a lead from before the migration has one and not the other until
    the backfill has run. COALESCE means the list is right either way
    rather than putting the un-backfilled rows at the end.
    """
    column_name = _LEAD_SORTS.get((sort or '').strip().lower(), 'received_at')
    descending = (direction or 'desc').strip().lower() != 'asc'
    if column_name == 'received_at':
        expr = db.func.coalesce(Lead.received_at, Lead.created_at)
    else:
        expr = getattr(Lead, column_name)
    return q.order_by(expr.desc() if descending else expr.asc())

# v2026-09-04 — Task Engine hook helper (Phase 3).  Never raises;
# wrapped so a broken engine can't break the parent request.
def _fire_task_hook(entity, entity_type, old_state, new_state):
    try:
        from app.services.task_engine import on_state_change as _osc
        emp = Employee.query.filter_by(emp_code=session.get('emp_code')).first() \
              if session.get('emp_code') else None
        _osc(entity, entity_type, old_state, new_state, triggered_by=emp)
        # CRM-AUTOCLOSE-TASKS-01. No task definition names Won, Lost,
        # On Hold or Not Interested as a completion state, so a lead
        # reaching the end of its life closed nothing behind it —
        # 2,262 of 2,694 open lead tasks sat on a lead that was
        # already closed. In the caller's transaction, so the close
        # and the tasks that close with it land together.
        if entity_type == 'Lead':
            from app.services import task_autoclose
            task_autoclose.close_for_lead(
                entity, actor=session.get('emp_code'))
    except Exception:
        try:
            app.logger.exception('task_engine hook failed for %s#%s %s→%s',
                                 entity_type,
                                 getattr(entity, 'id', '?'),
                                 old_state, new_state)
        except Exception:
            pass


def _open_leads_like(d, days=60):
    """Open leads in the last `days` for the same customer: the same
    account, the same normalised name, or the same company email domain."""
    from app.services import client_restrictions as _cr
    from app.services.account_match import is_free_mail
    name_key = _cr.normalise(d.get('company') or '')
    email = (d.get('email') or '').strip().lower()
    domain = email.rsplit('@', 1)[1] if email.count('@') == 1 else ''
    if domain and is_free_mail(domain):
        domain = ''
    account_id = d.get('company_id') or None
    if not (name_key or domain or account_id):
        return []
    since = datetime.utcnow() - timedelta(days=days)
    q = (Lead.query.filter(Lead.created_at >= since,
                           Lead.stage.notin_(STAGES_TERMINAL),
                           Lead.merged_into_id.is_(None),
                           db.or_(Lead.is_archived.is_(False),
                                  Lead.is_archived.is_(None))))
    out = []
    for lead in q.order_by(Lead.id.desc()).limit(2000):
        same = ((account_id and lead.company_id == int(account_id))
                or (name_key and _cr.normalise(lead.company or '') == name_key)
                or (domain and (lead.email or '').lower().endswith('@' + domain)))
        if same:
            out.append({'id': lead.id, 'company': lead.company or '',
                        'stage': lead.stage or '',
                        'owner': lead.assigned_name or lead.assigned_to or '',
                        'created': str(lead.created_at)[:10]})
        if len(out) >= 5:
            break
    return out


@app.route('/api/leads', methods=['POST'])
@require_auth
def api_create_lead():
    d = request.get_json()
    # The block register, before anything is written. A blocked client
    # is refused outright; a caution is refused once, with the reason,
    # and allowed when the same request comes back acknowledged.
    from app.services import restriction_gate as _gate
    _refusal = _gate.guard(d, what='new lead')
    if _refusal:
        return _refusal
    emp = Employee.query.filter_by(emp_code=session['emp_code']).first()
    # Decisions 21 Oct 2026. A lead typed in by hand must carry what its
    # vertical needs (B6); a tender or GeM enquiry goes to the tender
    # desk first (B4), whoever keyed it in.
    from app.services import lead_rules as _lead_rules
    if _lead_rules.applies(d):
        _gaps = _lead_rules.missing(d)
        if _gaps:
            return jsonify({'ok': False, 'missing': _gaps,
                            'missing_fields': _lead_rules.missing_fields(d),
                            'error': 'Please fill: ' + ', '.join(_gaps)}), 400
    # CRM-MAIL-FIX-27NOV Part 5.1. A second lead for a customer with an
    # open lead in the last 60 days was created with no warning. The
    # form now shows the open lead(s) first; creating anyway needs a
    # reason, and the server -- not the browser -- insists on it.
    # Asked by the New Lead form (`check_duplicates`); imports, the
    # tender desk and the API bring their own de-duplication.
    _dups = _open_leads_like(d) if d.get('check_duplicates') else []
    _dup_reason = (d.get('dup_reason') or '').strip()
    if _dups and not _dup_reason:
        return jsonify({'ok': False, 'needs': 'duplicate',
                        'duplicates': _dups,
                        'error': 'This customer already has an open lead. '
                                 'Open it, or give a reason to create '
                                 'another.'}), 409
    _routed = False
    if d.get('source') == _lead_rules.TENDER_SOURCE:
        _desk = _lead_rules.tender_owner()
        if _desk:
            d['assigned_to'], _routed = _desk, True
            _desk_emp = Employee.query.filter_by(emp_code=_desk).first()
            d['assigned_name'] = _desk_emp.name if _desk_emp else ''
    requested = d.get('assigned_to') or session['emp_code']
    if (requested != session['emp_code'] and not _routed
            and not _matrix_can('admin.triage')):
        return jsonify({'error': 'Only admin can assign leads to another rep'}), 403
    assigned_to = requested

    # CRM-ACCOUNT-FIRST-01 §3.5. Account first: a manual lead that
    # names an account goes to whoever owns that account for the
    # vertical, not to whoever happened to type it in. The creator
    # is recorded in the audit row and told where it went, so
    # entering a lead for somebody else's customer is a visible act
    # rather than a silent reassignment.
    _acct_note = ''
    _account_id = d.get('company_id') or None
    if _account_id:
        from app.services import account_gate as _ag
        _account = db.session.get(Company, _account_id)
        if _account is None:
            return jsonify({'error': 'That account does not exist'}), 400
        _vert = (d.get('procam_vertical') or '').strip()
        if _ag.enabled():
            _owner = _ag.owner_for(_account, _vert)
            if _owner and _owner != assigned_to:
                assigned_to = _owner
                _acct_note = (f'Assigned to {_owner} (owner of '
                              f'{_account.name} for '
                              f'{_vert or "this vertical"}); you are '
                              f'recorded as creator.')

    lead = Lead(
        source          = d.get('source','manual'),
        company         = d.get('company','').strip(),
        project         = d.get('project',''),
        industry        = d.get('industry',''),
        cost_million    = float(d.get('cost',0) or 0),   # customer project cost, ₹ M
        products        = d.get('products',''),
        state           = d.get('state',''),
        city            = d.get('city',''),
        country         = d.get('country','India'),
        pic             = d.get('pic',''),
        designation_pic = d.get('designation',''),
        email           = d.get('email',''),
        phone           = d.get('phone',''),
        email2          = d.get('email2',''),
        phone2          = d.get('phone2',''),
        linkedin        = d.get('linkedin',''),
        stage           = d.get('stage','New'),
        procam_vertical = d.get('procam_vertical',''),
        origin          = (d.get('origin') or '').strip() or None,
        destination     = (d.get('destination') or '').strip() or None,
        site_location   = (d.get('site_location') or '').strip() or None,
        mode            = _lead_mode_for(d.get('procam_vertical', ''),
                                         d.get('mode')),
        assigned_to     = assigned_to,
        assigned_name   = d.get('assigned_name', emp.name if emp else ''),
        notes           = d.get('notes',''),
        history         = d.get('history',''),
        week_tag        = d.get('week_tag',''),
        onboarded_date  = date.today(),
        # v2026-08 — CRM enhancement pack
        website           = (d.get('website') or '').strip() or None,
        subsidiaries      = (d.get('subsidiaries') or '').strip() or None,
        relevance         = d.get('relevance') or 'Undecided',
    )
    from app.services import lead_value
    try:
        lead_value.apply_legacy(lead, d, session.get('emp_code'))
        lead_value.apply(lead, d, session.get('emp_code'))
    except lead_value.LeadValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if _account_id:
        lead.company_id = _account_id
    db.session.add(lead)
    db.session.commit()
    if _account_id:
        from app.services import audit as _audit
        _audit.record('lead.created_for_account', 'lead', lead.id,
                      new={'company_id': _account_id,
                           'assigned_to': assigned_to,
                           'created_by': session.get('emp_code')},
                      actor=session.get('emp_code'),
                      reason='manual lead entered against an account')
        db.session.commit()
    if _dups and _dup_reason:
        from app.services import audit as _audit
        _audit.record('lead.created_despite_open_lead', 'lead', lead.id,
                      new={'open_leads': [x['id'] for x in _dups]},
                      actor=session.get('emp_code'), reason=_dup_reason[:200])
        db.session.commit()
    # v2026-09-04 — Task engine: lead created
    _fire_task_hook(lead, 'Lead', None, '__created__')
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
    return jsonify({'ok': True, 'id': lead.id,
                    'assigned_to': assigned_to, 'note': _acct_note})

@app.route('/api/leads/<int:lid>', methods=['GET'])
@require_auth
def api_lead_by_id(lid):
    """Fetch one lead by id, for deep links.

    The list endpoint is paginated, so a deep link to a lead outside the
    first page found nothing and the detail view silently did not open.
    Scoped through leads_for_user(), so this cannot show a lead the list
    would have hidden.
    """
    lead = leads_for_user().filter(Lead.id == lid).first()
    if lead is None:
        return jsonify({'error': 'Lead not found', 'id': lid}), 404
    return jsonify(lead.to_dict())


@app.route('/api/opportunities/<int:oid>', methods=['GET'])
@require_auth
def api_opportunity_by_id(oid):
    """Fetch one opportunity by id, for deep links.

    Company 360 links with the Opportunity id, but the app's opportunity
    modal is lead-centric — it edits the opportunity fields ON a lead. So
    the caller needs lead_id to know what to open, and a clear answer when
    there is no lead behind the opportunity.
    """
    opp = Opportunity.query.get(oid)
    if opp is None:
        return jsonify({'error': 'Opportunity not found', 'id': oid}), 404

    lead_visible = bool(opp.lead_id) and (
        leads_for_user().filter(Lead.id == opp.lead_id).first() is not None)
    # The list and PUT confine opportunities to their owner (or wider,
    # through the Access Matrix). This route used to hand any signed-in
    # user the full record — value, notes — for any id. It now answers
    # only someone who could reach the opportunity or the lead behind it,
    # and the same 404 otherwise, so ids cannot be probed.
    from app.access import scope as _scope
    if not (_scope.may_view(opp) or lead_visible):
        return jsonify({'error': 'Opportunity not found', 'id': oid}), 404

    body = opp.to_dict() if hasattr(opp, 'to_dict') else {'id': opp.id}
    body['lead_id'] = opp.lead_id
    body['lead_visible'] = lead_visible
    return jsonify(body)


@app.route('/api/leads/<int:lid>', methods=['PUT'])
@require_auth
def api_update_lead(lid):
    lead = _require_lead_access(lid)
    d = request.get_json()
    # Read before the write, so the notifications below can say what
    # actually changed rather than what was submitted.
    _was_stage = lead.stage
    _was_value = _lead_value_now(lead)
    # Changing the company on a lead, or pushing it further down the
    # funnel, is starting business just as much as creating one is.
    from app.services import restriction_gate as _gate
    # A record closed because its client is blocked stays closed. Only
    # the changes that would restart work on it are refused — an
    # administrator may still fix an owner or a typo.
    if _gate.reopening(d):
        _frozen = _gate.frozen_refusal(lead, what='lead edit')
        if _frozen:
            return _frozen
    _advancing = (d.get('stage') or '') in ('RFQ Generated', 'Quoted', 'Won')
    if d.get('company') or _advancing:
        _refusal = _gate.guard(
            {**d, 'company': d.get('company') or lead.company,
             'email': d.get('email') or lead.email},
            what=('lead stage change' if _advancing else 'lead company change'),
            entity_id=lead.id)
        if _refusal:
            return _refusal
    # Drop anything the user did not actually touch, before a single
    # field is written. See `_drop_untouched`.
    _touch_warnings = _drop_untouched(d, lead)

    # CRM-FINAL-13NOV A1. This refused the save on a lead whose
    # company is still a placeholder — "To review", "Unknown", "New
    # Lead" — and which is linked to no account, on the grounds that
    # such a lead cannot be found afterwards. The trade was the wrong
    # way round: it threw away the notes, the RFQ details, the contact
    # and the dates somebody had just typed in order to keep a lead
    # tidy, and the live report on 13 November was exactly that
    # sentence on a "To review" lead.
    #
    # Saving is never gated. The customer is ASKED for on the way
    # out instead: the save goes through, and the response carries
    # what the lead sheet needs to open the account picker — the same
    # shape the stage refusal carries, so one picker serves both.
    from app.services import lead_account as _la
    _unnamed = _la.unnamed_prompt(lead, d)
    # The picker links in the same save as the rest of the form.
    if d.get('company_id') and _la.enabled():
        from app import Company as _Company
        _acct = db.session.get(_Company, d.get('company_id'))
        _ok, _detail = _la.link(lead, _acct, actor=session.get('emp_code'),
                                reason='linked from the lead sheet')
        if not _ok:
            db.session.rollback()
            return jsonify({'error': _detail}), 400
        # `link` sets the name from the account; a stale `company`
        # in the same payload must not overwrite it.
        d.pop('company', None)

    fields_map = {
        'company':'company','project':'project','industry':'industry',
        'products':'products','state':'state','city':'city','country':'country',
        'pic':'pic','designation':'designation_pic','email':'email','phone':'phone',
        'email2':'email2','phone2':'phone2','linkedin':'linkedin',
        'stage':'stage','procam_vertical':'procam_vertical',
        'origin':'origin','destination':'destination',
        'site_location':'site_location',
        # 'notes' is deliberately absent. It held the original inbound
        # email *and* backed the Notes / call summary box, so every note
        # anyone saved destroyed the customer's enquiry. Notes now live in
        # lead_notes via /api/leads/<id>/notes; the email lives in
        # original_email_body and lead_emails. Putting this key back
        # reopens the data loss.
        'email_sent_flag':'email_sent_flag','week_tag':'week_tag',
        'opp_number':'opp_number','opp_stage':'opp_stage','opp_notes':'opp_notes',
        # v2026-08 — CRM enhancement pack
        'website':'website', 'subsidiaries':'subsidiaries', 'relevance':'relevance',
        'next_action':'next_action',
    }
    # Set when the account gate refuses the stage move in this save.
    # The save still happens; the move does not. See the note below.
    _stage_refused, _stage_help = None, None
    # The vertical being set in this same save, when one is. Every
    # rule below has to judge the lead as it will be: CRM-MAIL-02 §3
    # is a lead being moved to Air Freight and refused over the Heavy
    # Transport it was leaving.
    _pending_vertical = (d.get('procam_vertical')
                         if 'procam_vertical' in d else None)
    # CRM-MAIL-02 §1. "Did the stage change" was a string comparison,
    # and the form posts whatever the pipeline widget was rendered
    # with — so a lead stored under a retired stage name ("Profile
    # Sent") posted back its canonical one ("Call Done") and an
    # untouched stage read as a move. That pulled the value gate, the
    # account gate and the date gate into a save nobody meant as a
    # transition. Folded through `stage_map.canonical`, which is what
    # the task engine and the reports already compare on.
    _stage_moving = (
        'stage' in d
        and _stage_map.canonical(d.get('stage') or '')
        != _stage_map.canonical(lead.stage or ''))
    if 'stage' in d and not _stage_moving:
        # The same stage, written differently — or written back
        # unchanged, which is what the form does on every save. Drop
        # it: rewriting a lead stored under a retired name onto its
        # canonical one is a silent edit of somebody's record, and it
        # fires the task engine's state change as though the lead had
        # moved.
        d.pop('stage', None)
    # CRM-VALUE-01, before any field is written. The form may be
    # submitting the value in the same save, which satisfies the gate.
    if _stage_moving:
        _retired = _stage_map.retired(d.get('stage'))
        if _retired:
            db.session.rollback()
            return jsonify({'error': _retired,
                            'needs': 'lost_reason'}), 400
        from app.services import value_gate
        _refused = value_gate.check(lead, d.get('stage'), d)
        if _refused:
            db.session.rollback()
            return jsonify({'error': _refused,
                            'needs': 'estimated_value',
                            'stage': d.get('stage')}), 400
        # CRM-ACCOUNT-FIRST-01, same place — but NOT the same shape
        # any more. CRM-MAIL-2026-11-11 §1: this refusal rolled the
        # whole save back, so the RFQ details, the contact and the
        # dates typed into the same form were discarded along with the
        # stage move. An unidentified customer still may not be
        # quoted; what the customer asked for still has to be
        # recorded, or the rule loses the enquiry it was protecting.
        #
        # So the stage is dropped from this save and everything else
        # is written. The response says the move was refused, with the
        # candidates the account picker would offer, and the lead
        # sheet opens the picker instead of showing a dead-end toast.
        from app.services import account_gate
        _stage_refused = account_gate.check(
            lead, d.get('stage'), vertical=_pending_vertical)
        if _stage_refused:
            _stage_help = account_gate.help_for(
                lead, emp_code=session.get('emp_code'),
                vertical=_pending_vertical)
            _stage_help.update({'wanted': d.get('stage') or '',
                                'from': lead.stage or '',
                                'error': _stage_refused})
            d.pop('stage', None)
        # CRM-COCKPIT-02 §2.2 / §3.1 — the quote submission due date
        # from RFQ Generated, and a next follow-up on every move.
        # The payload may be filling either in this same save, which
        # satisfies the gate; the refusal carries the guide and the
        # date the mail suggests, so [Take me there] lands on a
        # filled box.
        from app.services import cockpit02_gate as _c2
        _dates = (None if _stage_refused
                  else _c2.refusal(lead, stage=d.get('stage'), payload=d))
        if _dates:
            db.session.rollback()
            _body, _status = _dates
            return jsonify(_body), _status

    for k, v in fields_map.items():
        if k in d:
            setattr(lead, v, d[k])

    # Mode is not in `fields_map` because it is not a free-text field
    # and because it depends on another one: the vertical decides
    # whether it is asked at all. It is recomputed whenever either the
    # mode or the vertical is submitted, so moving a lead out of
    # Freight Forwarding clears it in the same save.
    if 'mode' in d or 'procam_vertical' in d:
        lead.mode = _lead_mode_for(
            d.get('procam_vertical', lead.procam_vertical),
            d.get('mode', lead.mode))

    # An older client (or a cached page) may still send `notes`. Rather
    # than ignore it — which loses what the user typed — file it as a
    # note, which is what they meant by it.
    incoming_note = (d.get('notes') or '').strip()
    if incoming_note and incoming_note != (lead.notes or '').strip():
        emp_ = Employee.query.filter_by(
            emp_code=session.get('emp_code')).first()
        db.session.add(LeadNote(
            lead_id=lead.id, note_text=incoming_note, note_type='general',
            author=session.get('emp_code'),
            author_name=emp_.name if emp_ else session.get('name')))
    if 'cost' in d: lead.cost_million = float(d['cost'] or 0)   # project cost, ₹ M
    from app.services import lead_value
    try:
        lead_value.apply_legacy(lead, d, session.get('emp_code'))
        lead_value.apply(lead, d, session.get('emp_code'))
    except lead_value.LeadValueError as exc:
        db.session.rollback()
        return jsonify({'error': str(exc)}), 400
    date_fields = {'followup':'followup_date','phone_call_date':'phone_call_date',
                   'intro_mail_date':'intro_mail_date','meeting_date':'meeting_date',
                   'rfq_date':'rfq_date','opp_close_date':'opp_close_date'}
    for k,v in date_fields.items():
        if k in d and d[k]:
            try: setattr(lead, v, datetime.strptime(d[k],'%Y-%m-%d').date())
            except: pass
        elif k in d and not d[k]:
            setattr(lead, v, None)
    # CRM-COCKPIT-02 §2 — the due date is not in `date_fields`
    # because it carries a time, a provenance and a history row.
    # `apply_due` writes all three together; a plain setattr here
    # would move the date and leave the history empty, which is the
    # one thing §2.4 is for.
    if 'quote_due_at' in d or 'quote_due' in d:
        from app.services import cockpit02_gate as _c2
        _raw = d.get('quote_due_at', d.get('quote_due'))
        try:
            _c2.apply_due(
                lead, _raw, actor=session.get('emp_code'),
                source=(d.get('quote_due_source') or 'user'),
                reason_code=(d.get('quote_due_reason') or 'set'),
                reason_text=(d.get('quote_due_reason_text') or ''),
                confirmed=True)
        except ValueError as exc:
            db.session.rollback()
            return jsonify({'error': str(exc),
                            'needs': 'quote_due_at'}), 400
    # §2.3 — confirming a date the CRM read, without changing it.
    if d.get('quote_due_confirm'):
        lead.quote_due_confirmed = True
    # Reassignment. Both PICs go through the one service so the
    # validation, the history row and the notifications cannot be
    # skipped by taking a different endpoint.
    #
    # CRM-MAIL-02 §2: this was `admin.triage` and nothing else, and a
    # change by anybody else was **dropped in silence** — no refusal,
    # no warning, the form simply came back with the old name. The RFQ
    # desk changing the owner on an unowned lead is the one action
    # that gets a lead out of "nobody is accountable", so the rule now
    # names the three groups who may (app/services/lead_people.py) and
    # a refusal is reported instead of swallowed.
    if 'assigned_to' in d or 'secondary_owner' in d:
        from app.services import lead_people
        _may, _why_people = lead_people.may_set_people(
            lead, vertical=_pending_vertical)
        if not _may:
            d.pop('assigned_to', None)
            d.pop('secondary_owner', None)
            _touch_warnings.append(_why_people)
    if ('assigned_to' in d or 'secondary_owner' in d):
        from app.services import lead_assignment
        # §16 — the reason rides along with the change, into the same
        # history row, so the two can never drift apart.
        _reason = (d.get('reassignment_reason') or '').strip() or None
        ok, err = lead_assignment.assign(
            lead,
            primary_code=d.get('assigned_to') if 'assigned_to' in d else None,
            secondary_code=(d.get('secondary_owner')
                            if 'secondary_owner' in d else None),
            actor=session.get('emp_code'), note=_reason)
        if not ok:
            db.session.rollback()
            return jsonify({'error': err}), 400
    lead.updated_at = datetime.utcnow()
    db.session.commit()
    # CRM-TASKS-02 (fault 2). This route sets `stage` through
    # `fields_map` and never called the task engine, while the
    # advance and decision endpoints did — and the form is how most
    # people change a stage, so the busiest path was the silent one.
    #
    # Only on a real stage change. A corrected phone number is not a
    # state transition, and firing the engine on every save would
    # raise the same task again on every edit.
    if lead.stage != _was_stage:
        _fire_task_hook(lead, 'Lead', _was_stage, lead.stage)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
    # Auto-create/update contact
    _auto_save_contact(lead)
    _announce_lead_change(lead, _was_stage, _was_value)
    # The save succeeded; anything the guard refused is reported
    # rather than applied silently, so the user is not left believing
    # a change went through.
    _body = {'ok': True}
    if _touch_warnings:
        _body['warnings'] = _touch_warnings
    # CRM-UAT-01 item 3. Whether the customer is still a placeholder,
    # said on every save and not only when the picker is switched on:
    # the toast's words are the only reminder somebody gets, and
    # `unnamed_prompt` returns nothing at all when the account-first
    # feature is off, which is how "Lead saved ✓" came to be the whole
    # message on a lead called "To review".
    try:
        if _la.is_placeholder(lead.company or '') or not lead.company_id:
            _body['placeholder_company'] = (lead.company or '') or True
    except Exception:                                     # noqa: BLE001
        pass
    if _unnamed:
        # Saved. The customer is still unnamed, and that is a question
        # rather than a failure: `needs` opens the picker, `saved`
        # tells the screen not to apologise for anything.
        _body.update({'needs': 'account', 'account_unnamed': _unnamed})
    if _stage_refused:
        # 200, because the save happened. `needs` is what the lead
        # sheet reads to open the account picker and then retry the
        # one thing that did not go through.
        _body.update({'needs': 'account', 'error': _stage_refused,
                      'stage_refused': _stage_help})
    return jsonify(_body)


def _lead_value_now(lead):
    """The one figure the CRM treats as this lead's worth."""
    for attr in ('quote_value_num', 'opportunity_value_num',
                 'estimated_value_inr'):
        val = getattr(lead, attr, None)
        if val:
            try:
                from decimal import Decimal
                return Decimal(str(val))
            except Exception:
                return None
    return None


def _announce_lead_change(lead, was_stage, was_value):
    """Tell the people the matrix says should hear about this.

    Two events, both deliberately after the commit: a notification that
    fires before the save can describe a change that never happened.
    Neither can raise — dispatch swallows its own failures and this
    adds a belt around the comparison itself.
    """
    try:
        from app.services import notification_rules as nrules, sales_rules
        actor = session.get('emp_code')

        if was_stage and lead.stage and lead.stage != was_stage:
            nrules.dispatch('lead.stage_changed', lead, actor=actor,
                            detail=f'{was_stage} \u2192 {lead.stage}.')

        if lead.stage == 'Won' and was_stage != 'Won':
            # Won work is executed in the TMS. Telling it is best
            # effort: the win stands either way, and a failure is a
            # row in the integration log rather than a silence.
            try:
                from app.services import integration as _integ
                _integ.notify_tms('lead.won', {
                    'crm_lead_id': lead.id,
                    'crm_account_id': lead.company_id,
                    'company': lead.company or '',
                    'project': lead.project or '',
                    'value': float(_lead_value_now(lead) or 0),
                    'assigned_to': lead.assigned_to or '',
                }, crm_object_type='Lead', crm_object_id=lead.id)
            except Exception:
                pass

        now_value = _lead_value_now(lead)
        threshold = sales_rules.HIGH_VALUE_INR
        if now_value and now_value >= threshold \
                and (was_value is None or was_value < threshold):
            # Only on the crossing. A high-value lead edited twice a day
            # must not tell the vertical head twice a day.
            nrules.dispatch('lead.high_value', lead, actor=actor,
                            detail=f'Recorded at {now_value:,.0f} INR.')
    except Exception:
        app.logger.exception('could not announce the change to lead %s',
                             getattr(lead, 'id', '?'))

def _to_dec(v):
    """Best-effort parse of a numeric string / number to Decimal — returns
    None on empty / invalid input so the DB gets a proper null."""
    if v is None or v == '' or v is False:
        return None
    try:
        from decimal import Decimal
        d = Decimal(str(v).replace(',', '').strip())
        return d if d != 0 or str(v).strip() in ('0', '0.0') else d
    except Exception:
        return None


# v2026-08 — Mark a lead's business relevance without a full update.
# Body: {"relevance": "Relevant" | "Not Relevant" | "Undecided", "note": "…"}
@app.route('/api/leads/<int:lid>/relevance', methods=['POST'])
@require_auth
def api_lead_relevance(lid):
    lead = _require_lead_access(lid)
    d = request.get_json(silent=True) or {}
    val = (d.get('relevance') or '').strip()
    if val not in ('Relevant', 'Not Relevant', 'Undecided'):
        return jsonify({'ok': False,
                        'error': 'relevance must be Relevant / Not Relevant / Undecided'}), 400
    lead.relevance = val
    if d.get('note'):
        # Prepend the reason to notes so the audit trail is preserved.
        stamp = datetime.utcnow().strftime('%Y-%m-%d %H:%M')
        lead.notes = f'[{stamp} · {session.get("emp_code")}: marked {val}] {d["note"]}\n\n' + (lead.notes or '')
    lead.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({'ok': True, 'relevance': lead.relevance})


@app.route('/api/leads/<int:lid>', methods=['DELETE'])
@require_auth
def api_delete_lead(lid):
    """Gone. A lead is closed, never destroyed.

    830 leads were removed through this endpoint and the purge
    script between September and October. 710 left a snapshot and
    120 left nothing at all — no record of who took them or why.
    All 830 came back as Lost, because a lead that did not happen
    is a lead that did not happen, not an absence.

    The route stays and answers 410 rather than vanishing, so an
    old client gets told what to call instead of a 404 it will
    read as "wrong id".
    """
    return jsonify({
        'ok': False,
        'error': 'Leads are no longer deleted. Close it as Lost, or '
                 'mark it a duplicate — both keep the record and '
                 'both ask for a reason.',
        'use': {
            'close_as_lost': f'POST /api/leads/{lid}/close-lost',
            'mark_duplicate': f'POST /api/leads/{lid}/duplicate-of',
        },
    }), 410


#: Why a lead stopped, where a person has to say. Free text, because
#: a dropdown of reasons is a dropdown somebody picks the first item
#: from; the point is that somebody writes a sentence.
def _closing_reason(payload, *, what):
    reason = ((payload or {}).get('reason') or '').strip()
    if len(reason) < 3:
        raise ValueError(
            f'Say why — "{what}" without a reason is the thing that '
            f'left 120 leads with no record of where they went.')
    return reason[:200]


@app.route('/api/leads/<int:lid>/close-lost', methods=['POST'])
@require_auth
def api_close_lost(lid):
    """Close a lead as Lost, with a reason. Replaces deletion."""
    from app.services import task_autoclose

    lead = _require_lead_access(lid)
    try:
        reason = _closing_reason(request.get_json(silent=True),
                                 what='close as Lost')
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400

    from app.services import lead_kinds

    payload = request.get_json(silent=True) or {}
    if lead_kinds.is_auction(lead):
        # "Which lanes do we win" cannot be answered from a
        # free-text reason, so an auction says whether we bid.
        outcome = (payload.get('bid_outcome') or '').strip()
        if outcome not in lead_kinds.OUTCOMES:
            return jsonify({
                'ok': False,
                'error': 'This is an auction or spot load. Say '
                         'whether we bid: bid_outcome must be '
                         f'{" or ".join(lead_kinds.OUTCOMES)}.',
                'bid_outcome_options': list(lead_kinds.OUTCOMES),
            }), 400
        lead.bid_outcome = outcome
        lead.bid_reason = reason[:300]

    was = lead.stage
    lead.stage = 'Lost'
    lead.lost_reason = reason
    lead.updated_at = datetime.utcnow()
    _audit_lead_close(lead, was, reason, 'closed as Lost',
                      'lead.closed_lost')
    # The tasks go with it, as they do on any other close.
    task_autoclose.close_for_lead(lead, session.get('emp_code'))
    db.session.commit()
    return jsonify({'ok': True, 'id': lead.id, 'stage': lead.stage,
                    'lost_reason': lead.lost_reason})


@app.route('/api/leads/<int:lid>/duplicate-of', methods=['POST'])
@require_auth
def api_mark_duplicate(lid):
    """Mark a lead a duplicate of another, keeping both."""
    from app.services import task_autoclose

    lead = _require_lead_access(lid)
    payload = request.get_json(silent=True) or {}
    try:
        kept = int(payload.get('duplicate_of') or 0)
    except (TypeError, ValueError):
        kept = 0
    if not kept:
        return jsonify({'ok': False,
                        'error': 'Which lead is the one to keep? '
                                 'Give its id as duplicate_of.'}), 400
    if kept == lid:
        return jsonify({'ok': False,
                        'error': 'A lead cannot be a duplicate of '
                                 'itself.'}), 400
    other = db.session.get(Lead, kept)
    if other is None:
        return jsonify({'ok': False,
                        'error': f'There is no lead #{kept}.'}), 404

    note = ((payload.get('reason') or '').strip()
            or f'duplicate of #{kept}')
    was = lead.stage
    lead.stage = 'Lost'
    lead.lost_reason = f'Others: duplicate of #{kept}'[:200]
    lead.updated_at = datetime.utcnow()
    _audit_lead_close(lead, was, note,
                      f'marked a duplicate of #{kept}',
                      'lead.marked_duplicate')
    task_autoclose.close_for_lead(lead, session.get('emp_code'))
    db.session.commit()
    return jsonify({'ok': True, 'id': lead.id, 'stage': lead.stage,
                    'lost_reason': lead.lost_reason,
                    'duplicate_of': kept})


def _audit_lead_close(lead, was, reason, what, action):
    """A row of its own, not another `lead.stage_change`.

    The session listener already writes one of those for the stage
    itself. A second with the same action and a different reason is
    two rows saying the same thing, and whichever is read first
    wins — so the deliberate act gets its own name.
    """
    from app.services import audit as audit_trail

    audit_trail.record(
        action, 'lead', str(lead.id),
        old={'stage': was}, new={'stage': lead.stage,
                                 'lost_reason': lead.lost_reason},
        actor=session.get('emp_code'),
        reason=f'{what}: {reason}')


# ─── Lead attachments (email ingest + manual upload later) ───────────
@app.route('/api/leads/<int:lid>/attachments', methods=['GET'])
@require_auth
def api_lead_attachments(lid):
    # Ownership: same rule as elsewhere — admins see all; others only their own
    lead = _require_lead_access(lid)
    atts = (LeadAttachment.query
            .filter_by(lead_id=lid)
            .order_by(LeadAttachment.uploaded_at.desc())
            .all())
    return jsonify([a.to_dict() for a in atts])


@app.route('/api/leads/<int:lid>/attachments/<int:aid>/download', methods=['GET'])
@require_auth
def api_lead_attachment_download(lid, aid):
    from flask import send_file
    lead = _require_lead_access(lid)
    att = LeadAttachment.query.filter_by(id=aid, lead_id=lid).first_or_404()
    if not os.path.exists(att.storage_path):
        app.logger.warning('attachment %s missing on disk: %s', att.id,
                           att.storage_path)
        abort(404, description='That attachment file is no longer available.')
    resp = send_file(
        att.storage_path,
        as_attachment=True,
        download_name=att.filename,
        mimetype='application/octet-stream',
    )
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Cache-Control'] = 'no-store'
    return resp

@app.route('/api/leads/<int:lid>/original-email', methods=['GET'])
@require_auth
def api_lead_original_email(lid):
    """What was captured from the client's message — files and original."""
    _require_lead_access(lid)
    from app.services import rfq_capture
    return jsonify(rfq_capture.summary_for_lead(lid))


@app.route('/api/leads/<int:lid>/original-email/<int:rid>/download',
           methods=['GET'])
@require_auth
def api_lead_original_email_download(lid, rid):
    """The original message as a .eml — opens and forwards in Outlook.

    Same access rule as the attachments, and the same headers: this is
    a client's document, served to a signed-in colleague who can
    already see the lead, and never cached.
    """
    from flask import send_file
    from app.models.mailops import LeadRawEmail

    _require_lead_access(lid)
    row = LeadRawEmail.query.filter_by(id=rid, lead_id=lid).first_or_404()
    if not row.storage_path or not os.path.exists(row.storage_path):
        app.logger.warning('original email %s missing on disk: %s',
                           row.id, row.storage_path)
        abort(404, description='The original message is no longer on disk.')
    safe = ''.join(c for c in (row.subject or 'original')[:80]
                   if c.isalnum() or c in ' -_()').strip() or 'original'
    resp = send_file(row.storage_path, as_attachment=True,
                     download_name=f'{safe}.eml',
                     mimetype='message/rfc822')
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/api/leads/bulk-assign', methods=['POST'])
@require_auth
@require_permission('admin.triage')
def api_bulk_assign():
    from app.services import lead_assignment
    d = request.get_json()
    ids = d.get('ids', [])
    emp_code = d.get('emp_code', '')
    secondary = (d.get('secondary_owner') or '').strip()

    err = lead_assignment.validate(emp_code, secondary)
    if err:
        return jsonify({'error': err}), 400
    if not Employee.query.filter_by(emp_code=emp_code).first():
        return jsonify({'error': 'Employee not found'}), 404

    leads = Lead.query.filter(Lead.id.in_(ids)).all()
    reason = (d.get('reason') or '').strip()

    # §16 — moving leads away from an existing owner needs a reason. Asked
    # for once, up front, rather than silently skipping those rows: a
    # partial bulk action that reports "done" is worse than a clear
    # refusal.
    taking = [l for l in leads
              if l.assigned_to and l.assigned_to != emp_code]
    if taking and not reason:
        return jsonify({
            'error': (f'{len(taking)} of these leads already have a '
                      f'different owner. Choose a reason for reassigning '
                      f'them.'),
            'needs_reason': True, 'reassigning': len(taking)}), 400
    if reason and reason not in lead_assignment.REASSIGNMENT_REASONS:
        return jsonify({'error': 'Choose a reason from the list.'}), 400

    # Row by row rather than a bulk UPDATE: each lead needs its own
    # history entry and its own notification, and the previous owner
    # differs per row.
    done = 0
    for lead in leads:
        ok, err = lead_assignment.assign(
            lead, primary_code=emp_code,
            secondary_code=secondary if 'secondary_owner' in d else None,
            actor=session.get('emp_code'),
            # The reason AND where it came from. Recording only the reason
            # dropped "bulk assign" from the history, which is the one
            # detail that tells a later reader this was not a considered
            # one-lead decision.
            note=(f'{reason} — bulk assign' if reason else 'bulk assign'))
        if ok:
            done += 1
    db.session.commit()
    return jsonify({'ok': True, 'count': done})

@app.route('/api/leads/import', methods=['POST'])
@require_auth
def api_import_leads():
    """Bulk import from Excel parse results."""
    if not _matrix_can('admin.master'):
        return jsonify({'error': 'Admin only'}), 403
    rows = request.get_json()
    emp = Employee.query.filter_by(emp_code=session['emp_code']).first()
    added = 0; updated = 0
    for row in rows:
        company = (row.get('company') or '').strip()
        if not company: continue
        existing = Lead.query.filter(
            db.func.lower(Lead.company) == company.lower()).first()
        if existing:
            for f in ('pic','email','phone','phone_call_date','intro_mail_date',
                      'meeting_date','rfq_date','stage','industry','state'):
                if row.get(f): setattr(existing, f if f not in ('phone_call_date','intro_mail_date','meeting_date','rfq_date') else f, row[f])
            existing.updated_at = datetime.utcnow()
            updated += 1
        else:
            l = Lead(company=company, project=row.get('project',''),
                     industry=row.get('industry',''), cost_million=float(row.get('cost',0) or 0),
                     state=row.get('state',''), city=row.get('city',''),
                     pic=row.get('pic',''), email=row.get('email',''), phone=row.get('phone',''),
                     stage=row.get('stage','New'), procam_vertical=row.get('vertical',''),
                     source=row.get('source','import'),
                     assigned_to=session['emp_code'], assigned_name=emp.name if emp else '',
                     onboarded_date=date.today(), week_tag=row.get('week_tag',''))
            db.session.add(l); added += 1
    db.session.commit()
    return jsonify({'ok': True, 'added': added, 'updated': updated})

def _auto_save_contact(lead):
    """Auto-create/update contact from lead data."""
    if lead.email and lead.pic:
        ct = Contact.query.filter_by(email=lead.email).first()
        if ct:
            ct.name = lead.pic; ct.designation = lead.designation_pic or ct.designation
            ct.company = lead.company; ct.phone = lead.phone or ct.phone
        else:
            ct = Contact(contact_type='person', name=lead.pic,
                         company=lead.company, designation=lead.designation_pic or '',
                         industry=lead.industry or '', email=lead.email,
                         phone=lead.phone or '', country=lead.country or 'India',
                         city=lead.city or '', assigned_to=lead.assigned_to)
            db.session.add(ct)
        db.session.commit()

# ─────────────────── API: WORKFLOW TRANSITIONS ───────────────────

def _log_stage_change(lead, new_stage, note=None):
    """Append a LeadStageHistory row + LeadActivity + inline note."""
    from_st = lead.stage
    hist = LeadStageHistory(lead_id=lead.id, from_stage=from_st,
                            to_stage=new_stage,
                            changed_by=session.get('emp_code') or '',
                            note=note or '')
    db.session.add(hist)
    act = LeadActivity(lead_id=lead.id, kind='stage_change',
                       subject=f'{from_st or "—"} → {new_stage}',
                       body=note or '', performed_by=session.get('emp_code') or '')
    db.session.add(act)
    lead.stage = new_stage


@app.route('/api/leads/<int:lid>/advance', methods=['POST'])
@require_auth
def api_lead_advance(lid):
    """Advance a lead to the next pipeline stage per the workflow.

    Also accepts explicit 'to_stage' in body to jump straight to a stage
    (used by the pipeline stepper buttons: Call Done, Profile Sent, etc.)
    """
    lead = _require_lead_access(lid)
    _old_stage_advance = lead.stage
    # Auto-migrate legacy stage names to the new pipeline
    if lead.stage in LEGACY_STAGE_MAP:
        lead.stage = LEGACY_STAGE_MAP[lead.stage]
    data = request.get_json() or {}
    explicit = (data.get('to_stage') or '').strip()
    if explicit:
        if explicit not in STAGES_ALL:
            return jsonify({'ok': False,
                            'error': f'Unknown stage "{explicit}"'}), 400
        nxt = explicit
    else:
        nxt = STAGE_NEXT.get(lead.stage)
        if not nxt:
            return jsonify({'ok': False,
                            'error': f'No next stage from "{lead.stage}"'}), 400
    # CRM-VALUE-01. Checked before anything is written, so a refused
    # move leaves no half-finished stage history behind.
    from app.services import value_gate
    _refused = value_gate.check(lead, nxt, data)
    if _refused:
        db.session.rollback()
        return jsonify({'ok': False, 'error': _refused,
                        'needs': 'estimated_value',
                        'stage': nxt}), 400
    from app.services import account_gate
    _noacct = account_gate.check(lead, nxt)
    if _noacct:
        db.session.rollback()
        # CRM-MAIL-2026-11-11 §6: the refusal carries the picker with
        # it. A toast that names another screen is a dead end — the
        # person is in the middle of moving a lead and has to start
        # again somewhere else.
        return jsonify({'ok': False, 'error': _noacct,
                        'needs': 'account', 'stage': nxt,
                        'account_help': account_gate.help_for(
                            lead, emp_code=session.get('emp_code'))}), 400
    _log_stage_change(lead, nxt, note=data.get('note'))
    lead.stage_entered_at = datetime.utcnow()
    # Stamp workflow-specific dates when the corresponding stage is reached
    today = date.today()
    stamp_date = data.get('event_date')
    if stamp_date:
        try: today = datetime.strptime(stamp_date, '%Y-%m-%d').date()
        except ValueError: pass
    if nxt == 'Call Done':
        lead.phone_call_date = lead.phone_call_date or today
    elif nxt == 'Profile Sent':
        lead.intro_mail_date = lead.intro_mail_date or today
    elif nxt == 'Appointment':
        lead.meeting_date = lead.meeting_date or today
    elif nxt == 'RFQ Generated':
        lead.rfq_date = lead.rfq_date or today
    # CRM-VALUE-01. The estimate the dialog asked for has to be
    # stored, not merely accepted: a gate satisfied by a number that
    # is then thrown away moves the lead and leaves it valueless,
    # which is the bug the gate exists to prevent.
    if data.get('estimated_value') not in (None, ''):
        from app.services import lead_value as _lv
        try:
            _lv.apply_legacy(lead, {'estimated_value':
                                    data['estimated_value']},
                             session.get('emp_code'))
        except _lv.LeadValueError as exc:
            db.session.rollback()
            return jsonify({'ok': False, 'error': str(exc)}), 400
    # v2026-08 — capture quoted amount when advancing INTO Quoted
    if nxt == 'Quoted' and data.get('quoted_amount') not in (None, ''):
        from app.services import lead_value
        try:
            lead_value.apply_legacy(lead, {'quoted_amount': data['quoted_amount']},
                                    session.get('emp_code'))
            if lead.quote_date is None:
                lead_value.apply(lead, {'quote_date': today},
                                 session.get('emp_code'))
        except lead_value.LeadValueError as exc:
            db.session.rollback()
            return jsonify({'ok': False, 'error': str(exc)}), 400
    db.session.commit()
    # v2026-09-04 — Task engine: lead stage change
    _fire_task_hook(lead, 'Lead', _old_stage_advance, lead.stage)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
    return jsonify({'ok': True, 'stage': lead.stage, 'lead': lead.to_dict()})


@app.route('/api/leads/<int:lid>/decision', methods=['POST'])
@require_auth
def api_lead_decision(lid):
    """Record a terminal decision: Won / Lost / On Hold / Not Interested."""
    lead = _require_lead_access(lid)
    _old_stage_decision = lead.stage
    data = request.get_json() or {}
    outcome = (data.get('outcome') or '').strip()
    _retired = _stage_map.retired(outcome)
    if _retired:
        return jsonify({'ok': False, 'error': _retired,
                        'needs': 'lost_reason'}), 400
    if outcome not in DECISION_OUTCOMES:
        return jsonify({'ok': False,
                        'error': f'Outcome must be one of {DECISION_OUTCOMES}'}), 400
    reason = (data.get('reason') or '').strip()
    # CRM-VALUE-01. Won needs a number most of all: a win with no
    # value is invisible to every report that matters. Lost, On Hold
    # and Not Interested are exempt — a deal can be lost before it
    # was ever priced, and refusing that would trap the record open.
    from app.services import value_gate
    _refused = value_gate.check(lead, outcome, data)
    if _refused:
        db.session.rollback()
        return jsonify({'ok': False, 'error': _refused,
                        'needs': 'estimated_value',
                        'stage': outcome}), 400
    # Won is gated; Lost, On Hold and Not Interested are not, so a
    # lead that turns out to be nothing can still be closed.
    from app.services import account_gate
    _noacct = account_gate.check(lead, outcome)
    if _noacct:
        db.session.rollback()
        return jsonify({'ok': False, 'error': _noacct,
                        'needs': 'account', 'stage': outcome,
                        'account_help': account_gate.help_for(
                            lead, emp_code=session.get('emp_code'))}), 400
    # The Won dialog's business value (₹). It was collected and never sent.
    if outcome == 'Won' and data.get('value') not in (None, ''):
        from app.services import lead_value
        try:
            if lead.quoted_amount_inr is None:
                lead_value.apply_legacy(lead, {'estimated_value': data['value']},
                                        session.get('emp_code'))
                if not lead.value_basis:
                    lead.value_basis = 'firm'
        except lead_value.LeadValueError as exc:
            db.session.rollback()
            return jsonify({'ok': False, 'error': str(exc)}), 400
    # Enforce loss-reason capture for Lost / Not Interested (spec: capture
    # reason for future analysis)
    if outcome in ('Lost', 'Not Interested') and not reason:
        return jsonify({'ok': False,
                        'error': f'reason required when marking {outcome}. '
                                 f'Choose one of {LOSS_REASONS}.'}), 400
    _log_stage_change(lead, outcome, note=reason)
    # Persist structured lost_reason on the Lead so the dashboard's
    # Lost-Reason chart + /api/dashboard/summary distributions reconcile.
    if outcome in ('Lost', 'Not Interested'):
        lead.lost_reason = reason
    # What the two retired tasks used to ask. Optional, both of them:
    # a required field people cannot answer is how 4,738 lost leads
    # came to have no lost reason at all.
    _captured = {}
    if outcome in ('Lost', 'Not Interested'):
        from app.services import lost_capture
        try:
            _captured = lost_capture.apply(lead, data,
                                           actor=session.get('emp_code'))
        except lost_capture.LostCaptureError as exc:
            db.session.rollback()
            return jsonify({'ok': False, 'error': str(exc)}), 400
    # On Hold has collected a remark since the dialog was written and
    # sent it as `remarks`, which this route never read. `remarks` is
    # still accepted so a page cached before today is not silently
    # dropped a second time.
    if outcome == 'On Hold':
        _hold = (data.get('hold_note') or data.get('remarks') or '').strip()
        if len(_hold) > 2000:
            db.session.rollback()
            return jsonify({'ok': False,
                            'error': 'Keep the hold note under 2000 '
                                     'characters.'}), 400
        if _hold:
            lead.hold_note = _hold
            _captured = {'hold_note': _hold}
    # Record when the stage was entered — used by pipeline-ageing buckets.
    lead.stage_entered_at = datetime.utcnow()
    # Also update the linked Opportunity if we have one
    if lead.opp_number:
        opp = Opportunity.query.filter_by(opp_number=lead.opp_number).first()
        if opp:
            opp.stage = outcome
            if outcome == 'Won':
                opp.won_at = datetime.utcnow()
                opp.probability = 100
            elif outcome in ('Lost', 'Not Interested'):
                opp.lost_at = datetime.utcnow()
                opp.lost_reason = reason or outcome
                opp.probability = 0
    db.session.commit()
    # v2026-09-04 — Task engine: lead decision (Won / Lost / On Hold / Not Interested)
    _fire_task_hook(lead, 'Lead', _old_stage_decision, lead.stage)
    if lead.opp_number:
        try:
            _opp = Opportunity.query.filter_by(opp_number=lead.opp_number).first()
            if _opp:
                _fire_task_hook(_opp, 'Opportunity', _old_stage_decision, outcome)
                # v2026-09-05 — Phase 8: auto-queue WonHandover on Won.
                if outcome == 'Won':
                    try:
                        from app.quote.routes import _autocreate_handover
                        _autocreate_handover(_opp)
                    except Exception:
                        app.logger.exception(
                            'won_handover autocreate failed for opp #%s',
                            getattr(_opp, 'id', '?'))
        except Exception:
            pass
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
    return jsonify({'ok': True, 'stage': lead.stage, 'lead': lead.to_dict()})


@app.route('/api/leads/<int:lid>/assign-opp', methods=['POST'])
@require_auth
def api_lead_assign_opp(lid):
    """RFQ Generated → convert Lead into a full ProConnect Opportunity.

    Body (all optional):
      { "expected_close_date": "2026-10-01",
        "stage": "Qualification",   # default
        "value_inr": 1250000,
        "notes": "..." }

    Auto-generates the next OPP-YYYY-NNNN number, links back to the lead,
    stamps opp_number on the Lead so the pipeline card shows the link.
    """
    lead = _require_lead_access(lid)
    data = request.get_json() or {}
    # Auto-migrate legacy stage names so the RFQ check works for old leads too
    if lead.stage in LEGACY_STAGE_MAP:
        lead.stage = LEGACY_STAGE_MAP[lead.stage]
    if lead.stage != 'RFQ Generated':
        return jsonify({'ok': False,
                        'error': f'Lead must be at RFQ Generated stage. '
                                 f'Currently: {lead.stage}'}), 400
    if lead.opp_number:
        return jsonify({'ok': False,
                        'error': f'Opportunity already assigned: {lead.opp_number}'}), 400

    # Generate next OPP-YYYY-NNNN
    yr = date.today().year
    prefix = f"OPP-{yr}-"
    with _opp_lock:
        max_seq = 0
        for row in db.session.query(Opportunity.opp_number).filter(
                Opportunity.opp_number.like(f'{prefix}%')).all():
            try: max_seq = max(max_seq, int(str(row[0]).split('-')[-1]))
            except (ValueError, IndexError): pass
        for row in db.session.query(Lead.opp_number).filter(
                Lead.opp_number.like(f'{prefix}%')).all():
            try: max_seq = max(max_seq, int(str(row[0]).split('-')[-1]))
            except (ValueError, IndexError): pass
        opp_num = f"{prefix}{str(max_seq + 1).zfill(4)}"

    stage = (data.get('stage') or 'Qualification').strip()
    if stage not in OPP_STAGES_ALL: stage = 'Qualification'
    close = data.get('expected_close_date')
    close_d = None
    if close:
        try: close_d = datetime.strptime(close, '%Y-%m-%d').date()
        except ValueError: pass

    # Find or create the Company
    company = None
    if lead.company:
        company = (Company.query
                   .filter(db.func.lower(Company.name) == lead.company.strip().lower())
                   .first())

    opp = Opportunity(
        opp_number=opp_num,
        lead_id=lead.id,
        company_id=company.id if company else None,
        title=lead.project or lead.company,
        stage=stage,
        value_inr=(data.get('value_inr') or _lead_value_inr(lead)),
        probability=30 if stage == 'Qualification' else 50,
        expected_close_date=close_d,
        owner_emp_code=lead.assigned_to or session.get('emp_code'),
        rfq_received_date=lead.rfq_date or date.today(),
        notes=(data.get('notes') or lead.opp_notes or ''),
    )
    db.session.add(opp)

    # Stamp back on Lead
    lead.opp_number = opp_num
    lead.opp_stage = stage
    lead.opp_close_date = close_d
    if data.get('notes'): lead.opp_notes = data.get('notes')
    db.session.commit()
    return jsonify({'ok': True, 'opp': opp.to_dict(), 'lead': lead.to_dict()})


@app.route('/api/opportunities/<int:oid>/convert-to-project', methods=['POST'])
@require_auth
def api_opp_convert_to_project(oid):
    """Mark a Won opportunity as converted to a TMS project.

    Body: {"project_ref": "PRO2402/JOB000123"}   (optional — free text)

    Does not currently POST to TMS — that's a cross-app integration best
    done from TMS itself (Rate Sourcing pulling from CRM). This endpoint
    just stamps won_project_ref / won_project_at on the Opportunity + linked
    Lead so the CRM knows the deal has crossed over.
    """
    opp = Opportunity.query.get_or_404(oid)
    # Same rule as PUT /api/opportunities/<id>: stamping a TMS project on
    # someone else's deal is an edit of it.
    if not _scope_reaches(opp.owner_emp_code):
        return jsonify({'ok': False, 'error': 'Forbidden'}), 403
    if opp.stage != 'Won':
        return jsonify({'ok': False,
                        'error': 'Only Won opportunities can convert to a project.'}), 400
    data = request.get_json() or {}
    ref = (data.get('project_ref') or '').strip()
    opp.won_project_ref = ref or None
    opp.won_project_at = datetime.utcnow()
    # Also stamp on the Lead for pipeline visibility
    if opp.lead_id:
        lead = db.session.get(Lead, opp.lead_id)
        if lead:
            lead.opp_stage = 'Won → Project'
    db.session.commit()
    return jsonify({'ok': True, 'opportunity': opp.to_dict()})


@app.route('/api/config/stages')
def api_config_stages():
    return jsonify({
        'pipeline': STAGES_PIPELINE, 'terminal': STAGES_TERMINAL,
        'all': STAGES_ALL, 'next': STAGE_NEXT,
        'legacy_map': LEGACY_STAGE_MAP,
        'opp_pipeline': OPP_STAGES_PIPELINE,
        'opp_terminal': OPP_STAGES_TERMINAL,
        'opp_all': OPP_STAGES_ALL, 'opp_next': OPP_STAGE_NEXT,
    })


@app.route('/api/config/states')
def api_config_states():
    return jsonify({'states': STATE_LIST})


@app.route('/api/config/loss-reasons')
def api_config_loss_reasons():
    return jsonify({'reasons': LOSS_REASONS})


# ─────────────────── API: COMPETITORS ───────────────────

@app.route('/api/leads/<int:lid>/competitors', methods=['GET'])
@require_auth
def api_competitors_list(lid):
    _require_lead_access(lid)
    return jsonify([c.to_dict() for c in
                    Competitor.query.filter_by(lead_id=lid)
                                    .order_by(Competitor.added_at.desc()).all()])


@app.route('/api/leads/<int:lid>/competitors', methods=['POST'])
@require_auth
def api_competitors_add(lid):
    _require_lead_access(lid)   # 404 if lead missing / 403 if not yours
    d = request.get_json() or {}
    name = (d.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'error': 'Name required'}), 400
    price = d.get('quoted_price')
    try:
        price_dec = float(price) if price not in (None, '') else None
    except (TypeError, ValueError):
        price_dec = None
    c = Competitor(lead_id=lid, name=name, quoted_price=price_dec,
                   strength=d.get('strength', ''),
                   weakness=d.get('weakness', ''),
                   notes=d.get('notes', ''),
                   added_by=session.get('emp_code'))
    db.session.add(c)
    db.session.commit()
    return jsonify({'ok': True, 'competitor': c.to_dict()})


@app.route('/api/competitors/<int:cid>', methods=['DELETE'])
@require_auth
def api_competitors_delete(cid):
    c = Competitor.query.get_or_404(cid)
    _require_lead_access(c.lead_id)
    db.session.delete(c)
    db.session.commit()
    return jsonify({'ok': True})


# ─────────────────── API: CONTACTS / GLOBAL CRM ───────────────────

@app.route('/api/contacts', methods=['GET'])
@require_auth
def api_contacts():
    ctype = request.args.get('type','')
    atype = request.args.get('agent_type','')
    country = request.args.get('country','')
    srch = request.args.get('q','').lower()
    from app.access import scope as _scope
    q = _scope.contacts(Contact.query)
    if ctype:   q = q.filter_by(contact_type=ctype)
    if atype:   q = q.filter_by(agent_type=atype)
    if country: q = q.filter_by(country=country)
    contacts = q.order_by(Contact.created_at.desc()).limit(200).all()
    if srch:
        contacts = [c for c in contacts if srch in (c.name+c.company+c.country+c.city+'').lower()]
    return jsonify([c.to_dict() for c in contacts])

@app.route('/api/contacts', methods=['POST'])
@require_auth
def api_create_contact():
    d = request.get_json()
    from app.services import restriction_gate as _gate
    _refusal = _gate.guard(d, what='new contact')
    if _refusal:
        return _refusal
    # CRM-SEARCH-SCAN-01 Part 1 — no silent duplicates. The same
    # search the Find-a-person screen runs, asked by email, by phone
    # and by name-at-company, and answered BEFORE the row is written.
    # `use_existing` is the screen saying "I looked at those and this
    # is somebody else"; without it a duplicate cannot be created by
    # accident, and with it one can still be created on purpose.
    if not d.get('use_existing'):
        try:
            from app.services import people_search as _ps
            _dupes = _ps.duplicates_of(
                email=d.get("email") or "",
                phone=d.get('mobile') or d.get('phone') or '',
                name=d.get('name') or '', company=d.get('company') or '')
        except Exception:                                 # noqa: BLE001
            _dupes = []
        if _dupes:
            return jsonify({
                'ok': False, 'needs': 'duplicate_check',
                'duplicates': _dupes,
                # The message names the BUTTON the person is looking
                # at, not the field the browser sends. UAT 17 Nov.
                'error': (f'{len(_dupes)} person(s) already on file look '
                          f'like this one. Use one of them, or press '
                          f'Save anyway if this is a different '
                          f'person.')}), 409
    ct = Contact(
        contact_type = d.get('type','person'),
        name         = d.get('name','').strip(),
        company      = d.get('company',''),
        designation  = d.get('designation',''),
        industry     = d.get('industry',''),
        email        = d.get('email',''),
        phone        = d.get('phone',''),
        mobile       = d.get('mobile',''),
        country      = d.get('country','India'),
        state        = d.get('state',''),
        city         = d.get('city',''),
        website      = d.get('website',''),
        linkedin     = d.get('linkedin',''),
        agent_type   = d.get('agent_type',''),
        assigned_to  = session['emp_code'],
        notes        = d.get('notes','')
    )
    db.session.add(ct)
    db.session.commit()
    # If Type=Company, also upsert the Company master so pipeline dashboards
    # get proper State + Industry columns instead of '—'.
    # UAT 19 Nov: a placeholder ("New Lead", "Unknown") is never made
    # into an account here — that is how #847 "New Lead" came to hold
    # several real customers' contacts.
    from app.services import lead_account as _la_ph
    if ct.contact_type == 'company' and ct.company \
            and not _la_ph.is_placeholder(ct.company):
        existing = Company.query.filter(
            db.func.lower(Company.name) == ct.company.strip().lower()).first()
        if not existing:
            c = Company(
                name=ct.company.strip(), industry=ct.industry or None,
                country=ct.country or None, state=ct.state or None,
                city=ct.city or None, phone=ct.phone or None,
                email=ct.email or None, website=ct.website or None,
                linkedin=ct.linkedin or None, notes=ct.notes or None,
                created_by=session.get('emp_code'))
            db.session.add(c); db.session.commit()
        else:
            # Patch only the empty fields — never overwrite existing data
            for src, val in [('industry', ct.industry), ('state', ct.state),
                              ('city', ct.city), ('phone', ct.phone),
                              ('email', ct.email), ('website', ct.website)]:
                if val and not getattr(existing, src):
                    setattr(existing, src, val)
            db.session.commit()
    return jsonify({'ok': True, 'id': ct.id})

@app.route('/api/contacts/<int:cid>', methods=['GET'])
@require_auth
def api_contact_by_id(cid):
    """Fetch one contact by id, for deep links.

    The list is capped at 200 and filtered by owner for non-admins, so a
    deep link needs its own path. Same visibility rule as the list, so
    this cannot reach a contact the list would have hidden.
    """
    from app.access import scope as _scope
    contact = _scope.contacts(Contact.query).filter(Contact.id == cid).first()
    if contact is None:
        return jsonify({'error': 'Contact not found', 'id': cid}), 404

    body = contact.to_dict()
    # So the detail can offer a route to the organisation's own page.
    body['company_id'] = getattr(contact, 'company_id', None)
    if body['company_id']:
        company = Company.query.get(body['company_id'])
        body['company_name'] = company.name if company else ''
    return jsonify(body)


@app.route('/api/contacts/<int:cid>/card-image')
@require_auth
def api_contact_card_image(cid):
    """The business card this contact was read off.

    CRM-SEARCH-SCAN-01 Part 2 — "keep the card image on the contact".
    A scan nobody can go back to is a transcription, not a record: the
    card says things the fields do not, and a wrong reading is only
    ever found by looking at it again.

    Same visibility rule as the contact itself, the stored path
    confined to the upload root, an image-only mimetype and the same
    nosniff and sandbox headers the scan screen's own image route
    uses — a stored path is a file read waiting to be aimed somewhere
    else.
    """
    import mimetypes
    import os as _os
    from flask import send_file
    from app.access import scope as _scope
    from app.utils.uploads import _upload_root

    contact = _scope.contacts(Contact.query).filter(Contact.id == cid).first()
    if contact is None:
        return jsonify({'error': 'Contact not found', 'id': cid}), 404
    path = getattr(contact, 'card_image_path', '') or ''
    if not path:
        return jsonify({'error': 'No card on this contact'}), 404
    root = _os.path.realpath(_upload_root())
    real = _os.path.realpath(path)
    if not real.startswith(root + _os.sep) or not _os.path.isfile(real):
        return jsonify({'error': 'No card on this contact'}), 404
    mime, _ = mimetypes.guess_type(real)
    if mime not in ('image/jpeg', 'image/png', 'image/gif', 'image/webp',
                    'image/tiff', 'image/bmp', 'application/pdf'):
        return jsonify({'error': 'No card on this contact'}), 404
    answer = send_file(real, mimetype=mime, as_attachment=False)
    answer.headers['X-Content-Type-Options'] = 'nosniff'
    answer.headers['Content-Security-Policy'] = "sandbox; default-src 'none'"
    answer.headers['Cache-Control'] = 'private, max-age=300'
    return answer


@app.route('/api/contacts/<int:cid>', methods=['PUT'])
@require_auth
def api_update_contact(cid):
    """Edit a contact — UAT 19 Nov.

    The same right as editing a lead: the owner, or anybody whose scope
    reaches the owner. Every changed field is audited. The company is
    an ACCOUNT picked from the list (`company_id`): the text follows the
    account's name, and a placeholder account ("New Lead", "Unknown") is
    refused. The duplicate check runs on save against everybody else,
    and `save_anyway` keeps a second record on purpose.
    """
    from app.access import scope as _scope
    from app.services import audit as _audit
    ct = Contact.query.get_or_404(cid)
    sc = _scope.current()
    # Editing is for the contact's owner (or someone whose scope reaches
    # them); seeing a colleague's contact on a shared account is not
    # permission to change it.
    if not (sc.codes is None or sc.reaches(ct.assigned_to or '')):
        return jsonify({'error': 'Forbidden'}), 403
    d = request.get_json() or {}
    fields = ('name', 'company', 'designation', 'industry', 'email', 'phone',
              'mobile', 'country', 'state', 'city', 'website', 'linkedin',
              'agent_type', 'notes', 'contact_type', 'vertical')
    before = {f: getattr(ct, f, None) for f in fields
              + ('company_id', 'account_id', 'assigned_to')}

    if 'name' in d and not str(d.get('name') or '').strip():
        return jsonify({'error': 'A contact needs a name.'}), 400

    account = None
    if d.get('company_id'):
        from app.services import account_match as _am
        account = db.session.get(Company, int(d['company_id']))
        if account is None:
            return jsonify({'error': 'That account does not exist.'}), 400
        why = _am.not_a_customer(account)
        if why:
            return jsonify({'error': f'{why} — pick the real company.'}), 400

    if not d.get('save_anyway'):
        try:
            from app.services import people_search as _ps
            dupes = [r for r in _ps.duplicates_of(
                email=d.get('email', ct.email) or '',
                phone=d.get('mobile') or d.get('phone') or ct.mobile or ct.phone or '',
                name=d.get('name', ct.name) or '',
                company=(account.name if account is not None
                         else d.get('company', ct.company)) or '')
                if not (r.get('kind') == 'contact'
                        and int(r.get('contact_id') or r.get('id') or 0) == ct.id)]
        except Exception:                                 # noqa: BLE001
            dupes = []
        changed_identity = any(
            k in d and (d.get(k) or '') != (getattr(ct, k, None) or '')
            for k in ('email', 'phone', 'mobile', 'name'))
        if dupes and changed_identity:
            return jsonify({
                'ok': False, 'needs': 'duplicate_check', 'duplicates': dupes,
                'error': (f'{len(dupes)} other person(s) on file look like '
                          f'this one. Open one of them, or press Save anyway '
                          f'if this is a different person.')}), 409

    for f in fields:
        if f in d:
            value = d[f]
            setattr(ct, f, value.strip() if isinstance(value, str) else value)
    if account is not None:
        ct.company_id = account.id
        ct.account_id = account.id
        ct.company = account.name
    if 'assigned_to' in d and d['assigned_to'] != ct.assigned_to:
        if sc.codes is not None:
            return jsonify({'error': 'Only an administrator with company-'
                                     'wide access can reassign a contact'}), 403
        ct.assigned_to = d['assigned_to']
    after = {f: getattr(ct, f, None) for f in before}
    _audit.record_change('contact.edited', 'contact', ct.id, before, after,
                         actor=session.get('emp_code'),
                         reason='edited on the contact card')
    db.session.commit()
    return jsonify({'ok': True, 'contact': ct.to_dict()})

@app.route('/api/contacts/<int:cid>', methods=['DELETE'])
@require_auth
def api_delete_contact(cid):
    from app.access import scope as _scope
    ct = Contact.query.get_or_404(cid)
    sc = _scope.current()
    if not (sc.codes is None or sc.reaches(ct.assigned_to or '')):
        return jsonify({'error': 'Forbidden'}), 403
    db.session.delete(ct)
    db.session.commit()
    return jsonify({'ok': True})

# ─────────────────── API: NEWS INTELLIGENCE ───────────────────

@app.route('/api/news', methods=['GET'])
@require_auth
@require_permission('admin.master')
def api_news():
    status = request.args.get('status','')
    q = NewsItem.query
    if status: q = q.filter_by(status=status)
    items = q.order_by(NewsItem.created_at.desc()).limit(100).all()
    return jsonify([n.to_dict() for n in items])

@app.route('/api/news/fetch', methods=['POST'])
@require_auth
@require_permission('admin.master')
def api_news_fetch():
    """Fetch and parse industry-relevant emails from Outlook via MS Graph.
    Called daily at 7am (or manually by admin). Uses the MS365 token from session/env."""
    count = _fetch_news_from_outlook()
    return jsonify({'ok': True, 'fetched': count})

def _fetch_news_from_outlook():
    """Parse ETManufacturing / ProjectsToday newsletters from Outlook."""
    try:
        import requests as req
        token = os.environ.get('MS365_TOKEN','')
        if not token: return 0
        headers = {'Authorization': f'Bearer {token}'}
        # Search for newsletter emails
        params = {'$search': '"project" OR "investment" OR "plant"',
                  '$top': 20, '$orderby': 'receivedDateTime desc'}
        resp = req.get('https://graph.microsoft.com/v1.0/me/messages',
                       headers=headers, params=params, timeout=15)
        if resp.status_code != 200: return 0
        emails = resp.json().get('value', [])
        RELEVANT = ['project','investment','plant','manufacturing','steel','power',
                    'infrastructure','chemical','logistics','transport','energy',
                    'cement','mining','petroleum','refinery','construction']
        added = 0
        for email_item in emails:
            subj = email_item.get('subject','')
            body = email_item.get('bodyPreview','')
            if not any(kw in subj.lower()+body.lower() for kw in RELEVANT): continue
            if NewsItem.query.filter_by(email_subject=subj[:400]).first(): continue
            # Determine category
            cat = 'General'
            cat_map = {'power':'Power','steel':'Steel / Metals','chemical':'Chemicals',
                       'infrastructure':'Infrastructure','transport':'Transport',
                       'petroleum':'Petroleum / Oil & Gas','cement':'Cement',
                       'renewable':'Renewable Energy','defense':'Defence',
                       'mining':'Mining','manufacturing':'Manufacturing'}
            for kw,c in cat_map.items():
                if kw in (subj+body).lower(): cat=c; break
            rel = 'High' if any(kw in subj.lower() for kw in ['crore','project','plant','invest']) else 'Medium'
            item = NewsItem(
                title    = subj[:400],
                summary  = body[:500],
                source   = email_item.get('sender',{}).get('emailAddress',{}).get('name','Email'),
                category = cat, relevance = rel,
                email_subject = subj[:400],
                published_date = date.today(),
                status = 'pending'
            )
            db.session.add(item); added += 1
        db.session.commit()
        return added
    except Exception as e:
        print(f'News fetch error: {e}')
        return 0

@app.route('/api/news/<int:nid>/action', methods=['POST'])
@require_auth
@require_permission('admin.master')
def api_news_action(nid):
    item = NewsItem.query.get_or_404(nid)
    d = request.get_json()
    action = d.get('action','')
    if action == 'delete':
        item.status = 'deleted'
    elif action == 'assign':
        item.status = 'assigned'
        item.assigned_to = d.get('emp_code','')
    elif action == 'convert':
        # Convert to lead
        emp_code = d.get('emp_code', session['emp_code'])
        emp = Employee.query.filter_by(emp_code=emp_code).first()
        lead = Lead(
            source    = 'news', company = d.get('company', item.title[:100]),
            project   = item.title, industry = item.category,
            stage     = 'New', assigned_to = emp_code,
            assigned_name = emp.name if emp else '',
            notes = item.summary, onboarded_date = date.today(),
            week_tag = f"W{date.today().isocalendar()[1]}-{date.today().year}"
        )
        db.session.add(lead)
        db.session.flush()
        item.lead_id = lead.id
        item.status = 'assigned'
    db.session.commit()
    return jsonify({'ok': True})

@app.route('/api/news/seed', methods=['POST'])
@require_auth
@require_permission('admin.master')
def api_news_seed():
    """Seed with real ETManufacturing data already fetched from Outlook."""
    ET_NEWS = [
        {"title": "L&T bags ₹10,000-15,000 crore metals sector order from JSW Steel",
         "summary": "L&T will execute critical process facilities as JSW Steel expands crude steel capacity from 35 MTPA to over 50 MTPA by 2031. Major equipment transport and installation scope expected.",
         "source": "ETManufacturing", "category": "Steel / Metals", "relevance": "High",
         "url": "https://manufacturing.economictimes.indiatimes.com"},
        {"title": "Andhra Minister lays foundation stone for Carrier Global ₹1,000 cr AC facility in Sri City",
         "summary": "Significant investment creating 3,000 direct and indirect jobs. Plant equipment imports and installation logistics scope for Procam.",
         "source": "ETManufacturing", "category": "Manufacturing", "relevance": "High"},
        {"title": "UP defence corridors attract ₹35,000 crore investment, boost manufacturing",
         "summary": "Corridors becoming hubs for defence manufacturing including small arms, ammunition, missiles and advanced engineering. Heavy equipment transport opportunity.",
         "source": "ETManufacturing", "category": "Defence", "relevance": "High"},
        {"title": "SPML Infra bags ₹1,128 crore BESS project from NTPC",
         "summary": "First large-scale grid BESS project for SPML; among largest single BESS orders in India. Battery storage equipment transport and installation scope.",
         "source": "ETManufacturing", "category": "Power", "relevance": "High"},
        {"title": "KEC International bags new orders worth ₹1,002 crore — HVDC, wind energy, railway",
         "summary": "HVDC transmission, wind energy, railway signalling and cables orders across India and Americas. Wind turbine transport potential.",
         "source": "ETManufacturing", "category": "Power", "relevance": "Medium"},
        {"title": "KPI Green Energy Q4 FY26 net profit rises 46% — strong solar/wind execution",
         "summary": "Revenue ₹810 crore, 40% growth. Strong solar, wind and hybrid energy project execution. Blade and panel transport scope.",
         "source": "ETManufacturing", "category": "Renewable Energy", "relevance": "Medium"},
        {"title": "India steel output rises 5.8% in April — demand up 8.1%",
         "summary": "Both imports and exports up 30%+ vs April 2025. Strong steel demand signals ongoing plant capex across steel belt.",
         "source": "ETManufacturing", "category": "Steel / Metals", "relevance": "Medium"},
        {"title": "Oswal Pumps bags ₹162 crore Maharashtra solar pump order under PM Kusum",
         "summary": "6,869 off-grid solar PV water pumping systems across Maharashtra. Equipment logistics and installation support opportunity.",
         "source": "ETManufacturing", "category": "Renewable Energy", "relevance": "Medium"},
        {"title": "Godrej Enterprises to accelerate aerospace manufacturing — 25% YoY growth",
         "summary": "Aerospace division with 30%+ export growth. Precision cargo and project freight scope for aerospace components.",
         "source": "ETManufacturing", "category": "Manufacturing", "relevance": "Low"},
        {"title": "TVS Industrial & Logistics Parks to set up Grade A logistics park in Siliguri",
         "summary": "Organised Grade A warehousing entering Siliguri market. Warehouse competition intelligence for Procam's Northeast strategy.",
         "source": "ETManufacturing", "category": "Warehousing", "relevance": "Medium"},
    ]
    added = 0
    for n in ET_NEWS:
        if not NewsItem.query.filter_by(title=n['title']).first():
            item = NewsItem(title=n['title'], summary=n['summary'], source=n['source'],
                           category=n['category'], relevance=n['relevance'],
                           url=n.get('url',''), published_date=date(2026,5,7), status='pending')
            db.session.add(item); added+=1
    db.session.commit()
    return jsonify({'ok': True, 'added': added})

# ─────────────────── API: DASHBOARD STATS ───────────────────

@app.route('/api/stats')
@require_auth
def api_stats():
    q = leads_for_user()
    all_leads = q.all()
    stages = {}
    for l in all_leads:
        stages[l.stage] = stages.get(l.stage, 0) + 1
    industries = {}
    for l in all_leads:
        if l.industry:
            industries[l.industry] = industries.get(l.industry, 0) + 1
    verticals = {}
    for l in all_leads:
        if l.procam_vertical:
            verticals[l.procam_vertical] = verticals.get(l.procam_vertical, 0) + 1
    # Team stats (admin only)
    team_stats = []
    if _matrix_can('reports.action'):
        emps = Employee.query.filter_by(is_active=True).all()
        for emp in emps:
            el = Lead.query.filter_by(assigned_to=emp.emp_code).all()
            team_stats.append({
                'emp_code': emp.emp_code, 'name': emp.name, 'vertical': emp.vertical,
                'total': len(el),
                'active': len([x for x in el if x.stage not in ('Won','Lost')]),
                'mailed': len([x for x in el if x.intro_mail_date]),
                'called': len([x for x in el if x.phone_call_date]),
                'rfq': len([x for x in el if x.stage=='RFQ Generated']),
                'opp': len([x for x in el if x.opp_number]),
                'won': len([x for x in el if x.stage=='Won']),
            })
    # News pending
    pending_news = NewsItem.query.filter_by(status='pending').count() if session.get('role')=='admin' else 0
    # Inbox counts for the workflow sidebar (per approved workflow diagram)
    inbox_counts = {s: stages.get(s, 0) for s in STAGES_ALL}
    active_stages = set(STAGES_OPEN)
    return jsonify({
        'total': len(all_leads),
        'active': len([l for l in all_leads if l.stage in active_stages]),
        'mailed': len([l for l in all_leads if l.intro_mail_date]),
        'rfq': len([l for l in all_leads if l.stage=='Negotiation Due']),
        'opp': len([l for l in all_leads if l.opp_number]),
        'won': len([l for l in all_leads if l.stage=='Won']),
        'stages': stages, 'inbox': inbox_counts,
        'industries': industries, 'verticals': verticals,
        'team': team_stats, 'pending_news': pending_news
    })


# ═════════════════════════════════════════════════════════════════════
#  DASHBOARD v2 API — role-scoped, filter-aware, one-shot aggregation.
#  Every UI element (KPI card, chart segment, funnel stage, ageing bar)
#  passes the same filter set through /api/dashboard/summary and gets
#  a fully-reconciled snapshot. /api/dashboard/records powers the
#  dynamic detail table that echoes whichever filters are active.
# ═════════════════════════════════════════════════════════════════════
#: The starting vocabulary, used only to seed Master Data and as
#: the answer when Master Data cannot be read. It is not the list:
#: until 25 October it was a *second* list, holding twelve values
#: while the `lost_reason` Master Data list held ten different
#: ones. So "No Response" could be reported on and never chosen,
#: "Price too high" chosen and never reported on, and the 1,213
#: leads carrying "Not interested" sat under a reason in neither.
#:
#: Decision E3 of 21 October named five reasons plus Other. It is
#: superseded: on 25 October management settled on these seven and
#: `scripts/2026_10_25_lost_reason_mapping.py` moved every lead onto
#: one of them. "Not interested" survives as its own reason because
#: folding 1,213 of those into silence would lose the difference
#: between a no and a non-reply. This list and that script's FINAL
#: must stay identical; a test holds it.
LOST_REASONS_SEED = [
    'No response', 'Not interested', 'Price', 'Lost to competitor',
    'Customer cancelled or postponed', 'We could not serve it',
    'Others',
]


def lost_reasons():
    """The one list, from Master Data, where an admin maintains it.

    Falls back to the seed rather than to nothing: a dropdown with
    no options stops people closing leads, and an unreadable list
    is a reason to degrade, not to block.
    """
    try:
        from app.intel import master_codes
        found = [c for c in master_codes('lost_reason') if c]
        return found or list(LOST_REASONS_SEED)
    except Exception:
        return list(LOST_REASONS_SEED)


#: The Lead columns the dashboard summary reads — and only these. Loading
#: full Lead objects pulled every email body and extracted-JSON blob for
#: thousands of leads on each dashboard refresh; profiling put most of the
#: 345 ms answer in building those objects.
_SUMMARY_COLUMNS = (
    'stage', 'intro_mail_date', 'phone_call_date', 'meeting_date', 'rfq_date',
    'opp_number', 'cost_million', 'estimated_value_inr', 'quoted_amount_inr',
    'followup_date', 'updated_at', 'industry',
    'procam_vertical', 'mode', 'state', 'source', 'lost_reason', 'assigned_to',
    'assigned_name', 'stage_entered_at', 'created_at',
)


@app.route('/api/dashboard/summary')
@require_auth
def api_dashboard_summary():
    """Everything the dashboard needs to redraw in one round-trip."""
    scoped_q, allowed_codes = _scope_for_current_session()
    q = _apply_dashboard_filters(scoped_q, request.args)
    leads = q.with_entities(*[getattr(Lead, c) for c in _SUMMARY_COLUMNS]).all()
    return jsonify(_dashboard_summary_payload(leads, allowed_codes,
                                              date.today()))


def _dashboard_summary_payload(leads, allowed_codes, today):
    """The summary computed from lead rows (objects or column rows)."""

    def _cnt(pred):
        return sum(1 for l in leads if pred(l))
    from app.services.lead_value import row_value_inr as _value_inr
    def _value_sum(pred):
        return float(sum(_value_inr(l) for l in leads if pred(l)))

    active_stages   = set(STAGES_OPEN)
    terminal_won    = 'Won'
    terminal_lost   = 'Lost'

    # ── Primary KPI cards ────────────────────────────────
    kpis = {
        'total_leads':      len(leads),
        'active_pipeline':  _cnt(lambda l: l.stage in active_stages),
        'intro_emailed':    _cnt(lambda l: l.intro_mail_date is not None),
        'calls_done':       _cnt(lambda l: l.phone_call_date is not None),
        'profile_sent':     _cnt(lambda l: l.stage in ('Profile Sent','Appointment','Visit Done','RFQ Generated','Quoted','Under Negotiation','Won')),
        'appointments':     _cnt(lambda l: l.meeting_date is not None),
        'visits':           _cnt(lambda l: l.stage in ('Visit Done','RFQ Generated','Quoted','Under Negotiation','Won')),
        'rfq_stage':        _cnt(lambda l: l.stage == 'RFQ Generated'),
        'rfqs_generated':   _cnt(lambda l: l.rfq_date is not None),
        'opportunities':    _cnt(lambda l: bool(l.opp_number)),
        'won':              _cnt(lambda l: l.stage == terminal_won),
        'lost':             _cnt(lambda l: l.stage == terminal_lost),
        # Rupees: the quote once there is one, else the opportunity value.
        'won_value_inr':      _value_sum(lambda l: l.stage == terminal_won),
        'pipeline_value_inr': _value_sum(lambda l: l.stage in active_stages),
        'followup_due':     _cnt(lambda l: l.followup_date is not None and l.followup_date == today),
        'followup_overdue': _cnt(lambda l: l.followup_date is not None and l.followup_date < today
                                            and l.stage in active_stages),
        'no_activity_7':    _cnt(lambda l: (l.updated_at is not None and
                                            (today - l.updated_at.date()).days > 7
                                            and l.stage in active_stages)),
        'no_activity_15':   _cnt(lambda l: (l.updated_at is not None and
                                            (today - l.updated_at.date()).days > 15
                                            and l.stage in active_stages)),
        'no_activity_30':   _cnt(lambda l: (l.updated_at is not None and
                                            (today - l.updated_at.date()).days > 30
                                            and l.stage in active_stages)),
    }
    # Kept for older readers, in millions.
    kpis['won_value_m'] = kpis['won_value_inr'] / 1_000_000
    kpis['pipeline_value_m'] = kpis['pipeline_value_inr'] / 1_000_000
    total = kpis['total_leads'] or 1
    kpis['conversion_pct'] = round(100 * kpis['won'] / total, 1)
    kpis['rfq_won_pct'] = round(
        100 * kpis['won'] / kpis['rfqs_generated'], 1) \
        if kpis['rfqs_generated'] else 0

    # ── Distributions ────────────────────────────────────
    def _dist(getter):
        out = {}
        for l in leads:
            k = getter(l) or '—'
            out[k] = out.get(k, 0) + 1
        return out

    stages_dist    = _dist(lambda l: l.stage)
    industry_dist  = {k: v for k, v in _dist(lambda l: l.industry).items() if k != '—'}
    vertical_dist  = {k: v for k, v in _dist(lambda l: l.procam_vertical).items() if k != '—'}
    # Freight Forwarding only. Reported as its own breakdown rather
    # than folded into the vertical one: Sea and Air used to be
    # verticals and showing them beside the seven again would
    # reinstate exactly the confusion CRM-VERTICAL-MASTER-01 ended.
    mode_dist      = {k: v for k, v in _dist(lambda l: l.mode).items() if k != '—'}
    state_dist     = {k: v for k, v in _dist(lambda l: l.state).items() if k != '—'}
    source_dist    = _dist(lambda l: l.source)
    lost_reason_dist = {k: v for k, v in _dist(
        lambda l: l.lost_reason if l.stage == terminal_lost else None
    ).items() if k != '—'}

    # ── Person-In-Charge scoreboard ──────────────────────
    pic_map = {}
    for l in leads:
        code = l.assigned_to or '—'
        p = pic_map.setdefault(code, {
            # CRM-COCKPIT-02 §4.4. The "—" row read 883 leads, of
            # which 822 were already Lost, and it is not a person —
            # it is every lead nobody owns. Named for what it is, so
            # a reader stops looking for the employee called "—".
            'emp_code': code,
            'name': ('No owner' if code == '—'
                     else (l.assigned_name or code)),
            'total': 0, 'active': 0, 'calls': 0, 'profile': 0,
            'appts': 0, 'visits': 0, 'rfqs': 0, 'won': 0, 'lost': 0,
            'pipeline_value': 0.0, 'won_value': 0.0,
            'pipeline_value_inr': 0.0, 'won_value_inr': 0.0,
        })
        p['total'] += 1
        if l.stage in active_stages: p['active'] += 1
        if l.phone_call_date:        p['calls']  += 1
        if l.intro_mail_date:        p['profile'] += 1
        if l.meeting_date:           p['appts']  += 1
        if l.stage in ('Visit Done','RFQ Generated','Quoted','Under Negotiation','Won'):
            p['visits'] += 1
        if l.rfq_date:               p['rfqs']   += 1
        if l.stage == terminal_won:  p['won']    += 1;  p['won_value_inr']      += _value_inr(l)
        if l.stage == terminal_lost: p['lost']   += 1
        if l.stage in active_stages: p['pipeline_value_inr'] += _value_inr(l)
    for p in pic_map.values():
        p['won_value'] = p['won_value_inr'] / 1_000_000        # millions, older readers
        p['pipeline_value'] = p['pipeline_value_inr'] / 1_000_000
        p['conversion_pct'] = round(100 * p['won'] / p['total'], 1) if p['total'] else 0.0
    # §4.4 — a scoreboard is about work in play, so it sorts on open
    # leads. Sorting on `won` put a person with two won deals and no
    # pipeline above somebody carrying forty live ones.
    pic_board = sorted(pic_map.values(),
                       key=lambda x: (-x['active'], -x['won']))

    # ── Funnel counts (cumulative — each stage counts anyone who ≥ reached it) ──
    funnel_order = [
        ('lead',         lambda l: True),
        ('call',         lambda l: l.phone_call_date is not None or l.stage != 'New'),
        ('profile_sent', lambda l: l.intro_mail_date is not None or
                                     l.stage in ('Profile Sent','Appointment','Visit Done','RFQ Generated','Quoted','Under Negotiation','Won')),
        ('appointment',  lambda l: l.meeting_date is not None or
                                     l.stage in ('Appointment','Visit Done','RFQ Generated','Quoted','Under Negotiation','Won')),
        ('visit',        lambda l: l.stage in ('Visit Done','RFQ Generated','Quoted','Under Negotiation','Won')),
        ('rfq',          lambda l: l.rfq_date is not None or l.stage in ('RFQ Generated','Quoted','Under Negotiation','Won')),
        ('won',          lambda l: l.stage == terminal_won),
    ]
    funnel = []
    prev_n = None
    for key, pred in funnel_order:
        n = _cnt(pred)
        step_conv = round(100 * n / prev_n, 1) if prev_n else None
        funnel.append({'key': key, 'count': n, 'step_conversion': step_conv})
        prev_n = n

    # ── Ageing buckets (stage_entered_at fallback → updated_at) ──
    def _age_days(l):
        ref = l.stage_entered_at or l.updated_at or l.created_at
        return (today - ref.date()).days if ref else 0
    buckets = {'0-7': 0, '8-15': 0, '16-30': 0, '31-60': 0, '60+': 0}
    for l in leads:
        if l.stage not in active_stages:
            continue
        d = _age_days(l)
        if   d <= 7:  buckets['0-7']  += 1
        elif d <= 15: buckets['8-15'] += 1
        elif d <= 30: buckets['16-30'] += 1
        elif d <= 60: buckets['31-60'] += 1
        else:         buckets['60+']  += 1

    # ── Available filter option lists (for the filter bar dropdowns) ──
    options = {
        'verticals':  sorted({l.procam_vertical for l in leads if l.procam_vertical}),
        'modes':         list(_lead_mode_mod().MODES),
        'mode_vertical': _lead_mode_mod().screen_vertical(),
        'industries': sorted({l.industry for l in leads if l.industry}),
        'states':     sorted({l.state for l in leads if l.state}),
        'stages':     STAGES_ALL,
        'lost_reasons': lost_reasons(),
        'pic':        [{'emp_code': e.emp_code, 'name': e.name}
                        for e in Employee.query
                                 .filter(Employee.emp_code.in_(allowed_codes))
                                 .filter_by(is_active=True)
                                 .order_by(Employee.name).all()],
    }

    return ({
        'scope': {
            'role': session.get('role'),
            'emp_code': session.get('emp_code'),
            'allowed_emp_codes': sorted(allowed_codes),
        },
        'filters_applied': {k: v for k, v in request.args.items() if v},
        'kpis': kpis,
        'distributions': {
            'stages': stages_dist,
            'industries': industry_dist,
            'verticals': vertical_dist,
            'modes': mode_dist,
            'states': state_dist,
            'sources': source_dist,
            'lost_reasons': lost_reason_dist,
        },
        'pic_board': pic_board,
        'funnel': funnel,
        'ageing': buckets,
        'options': options,
    })


@app.route('/api/my-work')
@require_auth
def api_my_work():
    """Each employee's own pendency — what is done and what is outstanding.

    Deliberately built off lead stages and activity dates rather than the
    kpi_targets framework: that one scores appraisals over a period, while
    this answers "what do I need to act on today". Admins and vertical
    heads see their whole scope; an individual sees only their own leads.

    CRM-TIDY-01 — the five pendency tiles used to be five SQL queries
    written here, beside five predicates written in
    `app.workbench.filters` that meant almost but not quite the same
    things. "Overdue" here was `followup_date < today`; on the
    Workbench it was any date gone by on anything still open, so a
    quote the customer had been sitting on past its validity counted
    on one screen and not the other. Two screens, two numbers, one
    question, and no way to tell which to believe.

    They now come from the registry, through the same `board()` the
    Workbench draws. Clicking a tile opens the Workbench on that
    filter and finds exactly that many rows, because it is the same
    predicate over the same population.

    `open_leads`, `needs_review`, the month-to-date figures and the
    stage breakdown stay as queries: none of them is a Workbench view,
    and inventing registry keys so that they could be would be the
    same mistake in the other direction.
    """
    from app.access import scope as _sc_mod
    from app.workbench import filters as _wf
    from app.workbench import service as _wb

    scoped, _codes = _scope_for_current_session()
    today = date.today()
    # CRM-COCKPIT-02 §4.3. This endpoint feeds the My Work strip and
    # was the one lead endpoint the front end did NOT append
    # `?scope=mailbox` to, which is the whole of the 154-versus-128
    # discrepancy: the strip counted every team lead and the KPI row
    # counted mailbox leads, with nothing on screen to say so. Both
    # now read the same scope and both report which one it was.
    from app.services import screen_scope as _ss
    _scope = _ss.wanted()
    scoped = _ss.apply(scoped, _scope)
    mine = scoped.filter(Lead.stage.notin_(STAGES_TERMINAL))

    #: One board build, shared by every tile below. per_page=1 because
    #: this endpoint wants the counts, not the page — the list it
    #: returns is its own, ordered by follow-up date.
    _board = _wb.board(_sc_mod.current(), per_page=1, screen=_scope)
    _counts = _board['counts']

    def _count(q):
        try:
            return q.count()
        except Exception:                                        # noqa: BLE001
            return 0

    # Still a query: the list below is ordered by follow-up date and
    # has to come off the database, and these two are the rows it
    # draws from.
    overdue   = mine.filter(Lead.followup_date.isnot(None),
                            Lead.followup_date < today)
    due_today = mine.filter(Lead.followup_date == today)
    # Email leads still needing a human to fill in the contact. Not a
    # Workbench view — it is an inbox chore, not a sales one.
    needs_review = scoped.filter(Lead.source == 'email',
                                 db.or_(Lead.email.is_(None), Lead.email == ''))

    # ── Done, this month ──────────────────────────────────────────────
    month_start = today.replace(day=1)
    won_mtd  = scoped.filter(Lead.stage == 'Won',
                             Lead.updated_at >= datetime.combine(
                                 month_start, datetime.min.time()))
    new_mtd  = scoped.filter(Lead.created_at >= datetime.combine(
                                 month_start, datetime.min.time()))

    # ── Stage-wise open pipeline ──────────────────────────────────────
    stages = []
    for st in STAGES_PIPELINE:
        # The retired names draw on the row of the stage they mean,
        # rather than vanishing from the list because the heading is
        # the new name.
        names = [st] + [a for a in _stage_map.OPEN_ALIASES
                        if _stage_map.ALIASES[a] == st]
        n = _count(scoped.filter(Lead.stage.in_(names)))
        if n:
            stages.append({'stage': st, 'count': n})

    # ── The actual list to work through, most overdue first ───────────
    def _row(l):
        return {
            'id': l.id, 'company': l.company or '', 'pic': l.pic or '',
            'stage': l.stage or '', 'email': l.email or '',
            'phone': l.phone or '',
            'followup': str(l.followup_date) if l.followup_date else '',
            'days_idle': ((datetime.utcnow() - l.updated_at).days
                          if l.updated_at else None),
            'assigned_name': l.assigned_name or '',
        }

    action_list = (overdue.order_by(Lead.followup_date.asc()).limit(50).all()
                   + due_today.order_by(Lead.company.asc()).limit(25).all())
    seen, actions = set(), []
    for l in action_list:
        if l.id not in seen:
            seen.add(l.id)
            actions.append(_row(l))

    return jsonify({
        'ok': True,
        'scope': ('mine' if _scope_is_own() else 'team'),
        # CRM-COCKPIT-02 §4.3 — which population these numbers are
        # over, in the words the screen prints beside them. `scope`
        # above is a different question (whose records the viewer may
        # see) and keeps its meaning so nothing reading it breaks.
        'data_scope': _ss.described(_scope),
        'as_of': str(today),
        'pending': {
            'open_leads':      _count(mine),
            # `overdue` stays as the two added together, so anything
            # reading this payload from before the split keeps working.
            # The tiles below show the two separately, because 97% of
            # the combined number was the task backlog.
            'overdue':         _counts.get('overdue', 0),
            'overdue_leads':   _counts.get('overdue_leads', 0),
            'overdue_tasks':   _counts.get('overdue_tasks', 0),
            'due_today':       _counts.get('due_today', 0),
            'untouched_3d':    _counts.get('quiet_3d', 0),
            'never_actioned':  _counts.get('never_actioned', 0),
            'awaiting_quote':  _counts.get('rfqs_awaiting_quote', 0),
            'in_negotiation':  _counts.get('in_negotiation', 0),
            'needs_review':    _count(needs_review),
        },
        #: The tiles, labelled and keyed from the registry, so the
        #: screen stops holding its own list of them. Each `key` is a
        #: Workbench filter: `/my-work?filter=<key>` lists exactly
        #: `count` rows for this viewer.
        'tiles': _wf.overview_tiles(_counts),
        'done': {
            'won_mtd': _count(won_mtd),
            'new_mtd': _count(new_mtd),
        },
        'stages':  stages,
        'actions': actions[:50],
    })


@app.route('/api/dashboard/records')
@require_auth
def api_dashboard_records():
    """The dynamic detail table. Honours the same filter set as summary.
    Paginated; default page size 25, max 500."""
    scoped_q, _ = _scope_for_current_session()
    q = _apply_dashboard_filters(scoped_q, request.args)

    # Sort — most recent activity first by default.
    sort = (request.args.get('sort') or 'updated_desc').lower()
    if   sort == 'created_desc':  q = q.order_by(Lead.created_at.desc())
    elif sort == 'value_desc':
        from app.services.lead_value import value_inr_sql
        q = q.order_by(value_inr_sql().desc().nullslast(),
                       Lead.cost_million.desc().nullslast())
    elif sort == 'ageing_desc':
        q = q.order_by(db.func.coalesce(Lead.stage_entered_at, Lead.updated_at).asc())
    else:
        q = q.order_by(Lead.updated_at.desc())

    try:    page = max(1, int(request.args.get('page', 1)))
    except: page = 1
    try:    size = min(500, max(1, int(request.args.get('size', 25))))
    except: size = 25

    total = q.count()
    rows  = q.offset((page - 1) * size).limit(size).all()
    return jsonify({
        'total': total, 'page': page, 'size': size,
        'rows': [l.to_dict() for l in rows],
    })


@app.route('/api/dashboard/options')
@require_auth
def api_dashboard_options():
    """Lightweight — filter-bar picklists without running the summary."""
    _, allowed = _scope_for_current_session()
    pic_list = [{'emp_code': e.emp_code, 'name': e.name}
                for e in Employee.query
                         .filter(Employee.emp_code.in_(allowed))
                         .filter_by(is_active=True)
                         .order_by(Employee.name).all()]
    from app.access import scope as _scope
    if _scope.current().codes is not None and \
            len(_scope.current().codes) <= 1:
        # Own scope sees only themselves (their own emp_code, which they know).
        my_code = session.get('emp_code')
        pic_list = [p for p in pic_list if p['emp_code'] == my_code]
    from app.services import vertical_heads as _vh_opts
    _managed = _vh_opts.managed()
    return jsonify({
        # The managed verticals (Admin > Vertical heads); the values on
        # old leads only when nothing is set up there yet.
        'verticals':  _managed or sorted({v[0] for v in db.session.query(Lead.procam_vertical)
                              .filter(Lead.procam_vertical.isnot(None)).distinct()}),
        'industries': sorted({v[0] for v in db.session.query(Lead.industry)
                              .filter(Lead.industry.isnot(None)).distinct()}),
        'states':     sorted({v[0] for v in db.session.query(Lead.state)
                              .filter(Lead.state.isnot(None)).distinct()}),
        'stages':     STAGES_ALL,
        'lost_reasons': lost_reasons(),
        'pic':        pic_list,
        # Served rather than written into the page, for the same
        # reason the vertical list is: a second copy of a vocabulary
        # is a copy that goes stale. `mode_vertical` is the one
        # vertical that asks for a mode — the screen reads it instead
        # of hard-coding 'Freight Forwarding'.
        'modes':         list(_lead_mode_mod().MODES),
        'mode_vertical': _lead_mode_mod().screen_vertical(),
    })


@app.route('/api/workflow/stages')
@require_auth
def api_workflow_stages():
    """Expose stage vocabulary + transitions for the UI."""
    return jsonify({
        'pipeline': STAGES_PIPELINE,
        'terminal': STAGES_TERMINAL,
        'all':      STAGES_ALL,
        'open':     STAGES_OPEN,
        'next':     STAGE_NEXT,
        'decisions': DECISION_OUTCOMES,
    })

# ─────────────────── API: OPP NUMBER ───────────────────

@app.route('/api/opp-next-number')
@require_auth
def api_opp_number():
    """Return the next opportunity number by looking at the DB, NOT a counter.
    The Opportunity table's UNIQUE constraint is the final guard against dupes;
    this endpoint just suggests the next number for the UI to display."""
    yr = date.today().year
    prefix = f"OPP-{yr}-"
    with _opp_lock:
        # Find highest existing sequence for this year across both Lead.opp_number
        # (legacy) and Opportunity.opp_number (new).
        max_seq = 0
        for row in db.session.query(Opportunity.opp_number).filter(
                Opportunity.opp_number.like(f'{prefix}%')).all():
            try: max_seq = max(max_seq, int(str(row[0]).split('-')[-1]))
            except (ValueError, IndexError): pass
        for row in db.session.query(Lead.opp_number).filter(
                Lead.opp_number.like(f'{prefix}%')).all():
            try: max_seq = max(max_seq, int(str(row[0]).split('-')[-1]))
            except (ValueError, IndexError): pass
        num = f"{prefix}{str(max_seq + 1).zfill(4)}"
    return jsonify({'number': num})


# ═══════════════════════════════════════════════════════════════════════════
# v3.1 API — Company · OverseasAgent · Opportunity · Activity · Outreach ·
#           smarter import (fuzzy header + preview → commit)
# ═══════════════════════════════════════════════════════════════════════════

# ---------- Companies ----------
@app.route('/api/companies', methods=['GET'])
@require_auth
def api_companies():
    q = (request.args.get('q') or '').strip().lower()
    query = Company.query.filter_by(is_active=True)
    if q:
        query = query.filter(db.or_(
            db.func.lower(Company.name).like(f'%{q}%'),
            db.func.lower(Company.industry).like(f'%{q}%'),
            db.func.lower(Company.city).like(f'%{q}%'),
        ))
    rows = query.order_by(Company.name).limit(500).all()
    return jsonify([c.to_dict() for c in rows])


@app.route('/api/companies', methods=['POST'])
@require_auth
def api_create_company():
    """§10, §11 — create the organisation once, then classify it.

    Deduplication uses the shared matcher rather than an exact lowercase
    name, so "Siemens Ltd" resolves to an existing "Siemens Limited"
    instead of creating the duplicate de-duplication would then have to
    merge away. A name that matches is UPDATED with any new
    classifications and returned, rather than refused — a salesperson
    adding a competitor they have just met should not be stopped because
    the company is already a customer.
    """
    from app.services.company_match import build_index, match
    from app.master_data import service as md
    from presales.models import AccountRelationshipTag

    d = request.get_json(force=True) or {}
    name = (d.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'name required'}), 400
    from app.services import restriction_gate as _gate
    _refusal = _gate.guard(d, what='new account', company_name=name)
    if _refusal:
        return _refusal

    wanted = [t.strip() for t in (d.get('classifications') or [])
              if t and t.strip()]
    if wanted:
        allowed = {i.label for i in md.items('relationship')}
        unknown = [t for t in wanted if t not in allowed]
        if unknown:
            return jsonify({'error': f'Not a known relationship type: '
                                     f'{", ".join(unknown)}. Add it under '
                                     f'Master Data first.'}), 400

    index = build_index(Company.query.filter(Company.is_active.is_(True)).all())
    existing, _reason, _cands = match(name, index)

    created = existing is None
    if created:
        c = Company(name=name, industry=d.get('industry'),
                    website=d.get('website'), country=d.get('country'),
                    state=d.get('state'), city=d.get('city'),
                    address=d.get('address'),
                    phone=d.get('phone'), email=d.get('email'),
                    linkedin=d.get('linkedin'), tier=d.get('tier'),
                    notes=d.get('notes'),
                    pic_emp_code=(d.get('pic_emp_code')
                                  or session.get('emp_code')),
                    created_by=session.get('emp_code'))
        db.session.add(c)
        db.session.flush()
    else:
        c = existing

    have = {t.tag for t in AccountRelationshipTag.query.filter_by(
        account_id=c.id).all()}
    added = [t for t in wanted if t not in have]
    for tag in added:
        db.session.add(AccountRelationshipTag(account_id=c.id, tag=tag))
    db.session.commit()

    body = c.to_dict()
    body.update({
        'created': created,
        'matched_existing': not created,
        'classifications_added': added,
        'message': ('Created' if created else
                    f'"{name}" matched the existing "{c.name}" — '
                    f'classifications were added to that record rather '
                    f'than creating a second one.'),
    })
    return jsonify(body), (201 if created else 200)


@app.route('/api/companies/<int:cid>', methods=['PUT'])
@require_auth
def api_update_company(cid):
    c = Company.query.get_or_404(cid)
    from app.access import scope as _scope
    sc = _scope.current()
    # An account with no recorded creator used to be editable by anyone.
    # Now: company-wide scope, the account's own owners (or someone whose
    # scope reaches them), or the person who created it.
    allowed = (sc.codes is None
               or _scope.companies(sc=sc).filter(Company.id == c.id).first()
               or (getattr(c, 'created_by', None)
                   and c.created_by == session.get('emp_code')))
    if not allowed:
        return jsonify({'error': 'Forbidden — only the account owner or an '
                                 'administrator can edit'}), 403
    d = request.get_json(force=True) or {}
    for f in ('name', 'industry', 'website', 'country', 'state', 'city',
              'address', 'phone', 'email', 'linkedin', 'tier', 'notes'):
        if f in d: setattr(c, f, d[f])
    db.session.commit()
    return jsonify(c.to_dict())


@app.route('/api/companies/<int:cid>', methods=['DELETE'])
@require_auth
@require_permission('admin.master')
def api_delete_company(cid):
    c = Company.query.get_or_404(cid)
    c.is_active = False
    db.session.commit()
    return jsonify({'ok': True})


# ---------- Overseas Agents ----------
@app.route('/api/agents', methods=['GET'])
@require_auth
def api_agents():
    return jsonify([a.to_dict() for a in
                    OverseasAgent.query.filter_by(is_active=True)
                    .order_by(OverseasAgent.name).all()])


@app.route('/api/agents', methods=['POST'])
@require_auth
def api_create_agent():
    d = request.get_json(force=True) or {}
    if not (d.get('name') or '').strip():
        return jsonify({'error': 'name required'}), 400
    a = OverseasAgent(name=d['name'].strip(), country=d.get('country'),
                      city=d.get('city'), website=d.get('website'),
                      contact_person=d.get('contact_person'),
                      phone=d.get('phone'), email=d.get('email'),
                      address=d.get('address'), notes=d.get('notes'))
    db.session.add(a); db.session.commit()
    return jsonify(a.to_dict()), 201


@app.route('/api/agents/<int:aid>', methods=['PUT'])
@require_auth
def api_update_agent(aid):
    a = OverseasAgent.query.get_or_404(aid)
    from app.access import scope as _scope
    from app.access.service import can as _can
    # Agents have no owner column, so the old "creator may edit" rule let
    # anyone edit any agent. Master data rights, or company-wide scope.
    if not (_scope.current().codes is None or _can('admin.master')):
        return jsonify({'error': 'Forbidden — overseas agents are master '
                                 'data'}), 403
    d = request.get_json(force=True) or {}
    for f in ('name', 'country', 'city', 'website', 'contact_person',
              'phone', 'email', 'address', 'notes'):
        if f in d: setattr(a, f, d[f])
    db.session.commit()
    return jsonify(a.to_dict())


@app.route('/api/agents/<int:aid>', methods=['DELETE'])
@require_auth
@require_permission('admin.master')
def api_delete_agent(aid):
    a = OverseasAgent.query.get_or_404(aid)
    a.is_active = False
    db.session.commit()
    return jsonify({'ok': True})


# ---------- Opportunities ----------
@app.route('/api/opportunities', methods=['GET'])
@require_auth
def api_opportunities():
    role, emp = session.get('role'), session.get('emp_code')
    q = Opportunity.query
    if role not in ('admin',):
        q = q.filter(Opportunity.owner_emp_code == emp)
    rows = q.order_by(Opportunity.id.desc()).limit(500).all()
    return jsonify([o.to_dict() for o in rows])


@app.route('/api/opportunities', methods=['POST'])
@require_auth
def api_create_opportunity():
    d = request.get_json(force=True) or {}
    from app.services import restriction_gate as _gate
    _refusal = _gate.guard(d, what='new opportunity',
                           company_name=(d.get('company')
                                         or d.get('account_name')))
    if _refusal:
        return _refusal
    with _opp_lock:
        opp_no = (d.get('opp_number') or '').strip()
        if not opp_no:
            # Auto-mint if not supplied. Re-fetch max to avoid gaps.
            yr = date.today().year
            prefix = f"OPP-{yr}-"
            max_seq = 0
            for row in db.session.query(Opportunity.opp_number).filter(
                    Opportunity.opp_number.like(f'{prefix}%')).all():
                try: max_seq = max(max_seq, int(str(row[0]).split('-')[-1]))
                except (ValueError, IndexError): pass
            for row in db.session.query(Lead.opp_number).filter(
                    Lead.opp_number.like(f'{prefix}%')).all():
                try: max_seq = max(max_seq, int(str(row[0]).split('-')[-1]))
                except (ValueError, IndexError): pass
            opp_no = f"{prefix}{str(max_seq + 1).zfill(4)}"
        # Guard against dupe (DB unique constraint would also catch this)
        if Opportunity.query.filter_by(opp_number=opp_no).first():
            return jsonify({'error': f'Opportunity {opp_no} already exists'}), 409
        def _to_date(v):
            if not v: return None
            try: return datetime.strptime(v, '%Y-%m-%d').date()
            except (ValueError, TypeError): return None
        requested_owner = d.get('owner_emp_code') or session.get('emp_code')
        if requested_owner != session.get('emp_code') and \
                not _matrix_can('admin.triage'):
            return jsonify({'error': 'Only admin can assign opportunity ownership to another rep'}), 403
        opp = Opportunity(
            opp_number=opp_no, lead_id=d.get('lead_id'),
            company_id=d.get('company_id'), title=d.get('title'),
            stage=d.get('stage', 'RFQ'),
            value_inr=d.get('value_inr'), currency=d.get('currency', 'INR'),
            probability=d.get('probability', 50),
            expected_close_date=_to_date(d.get('expected_close_date')),
            owner_emp_code=requested_owner,
            rfq_received_date=_to_date(d.get('rfq_received_date')),
            notes=d.get('notes'))
        db.session.add(opp)
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            app.logger.exception('Unhandled error in api_create_opportunity')
            return jsonify({'error': 'Internal server error'}), 500
    # v2026-09-04 — Task engine: opportunity created
    _fire_task_hook(opp, 'Opportunity', None, '__created__')
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
    return jsonify(opp.to_dict()), 201


@app.route('/api/opportunities/<int:oid>', methods=['PUT'])
@require_auth
def api_update_opportunity(oid):
    o = Opportunity.query.get_or_404(oid)
    if not _scope_reaches(o.owner_emp_code):
        return jsonify({'error': 'Forbidden'}), 403
    _old_stage_opp = o.stage
    d = request.get_json(force=True) or {}
    # owner_emp_code is a privileged transfer — admin only.
    if 'owner_emp_code' in d and d['owner_emp_code'] != o.owner_emp_code:
        if not _matrix_can('admin.triage'):
            return jsonify({'error': 'Only admin can transfer opportunity ownership'}), 403
    for f in ('title', 'stage', 'value_inr', 'currency', 'probability',
              'owner_emp_code', 'notes', 'lost_reason'):
        if f in d: setattr(o, f, d[f])
    if 'expected_close_date' in d and d['expected_close_date']:
        try: o.expected_close_date = datetime.strptime(d['expected_close_date'], '%Y-%m-%d').date()
        except (ValueError, TypeError): pass
    if d.get('stage') == 'Won' and not o.won_at:
        o.won_at = datetime.utcnow()
    if d.get('stage') == 'Lost' and not o.lost_at:
        o.lost_at = datetime.utcnow()
    db.session.commit()
    # v2026-09-04 — Task engine: opportunity stage change
    if _old_stage_opp != o.stage:
        _fire_task_hook(o, 'Opportunity', _old_stage_opp, o.stage)
        # v2026-09-05 — Phase 8: auto-queue WonHandover on Won.
        if o.stage == 'Won':
            try:
                from app.quote.routes import _autocreate_handover
                _autocreate_handover(o)
            except Exception:
                app.logger.exception(
                    'won_handover autocreate failed for opp #%s', o.id)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
    return jsonify(o.to_dict())


# ---------- Lead activities + stage history ----------
@app.route('/api/leads/<int:lid>/activities', methods=['GET'])
@require_auth
def api_lead_activities(lid):
    _require_lead_access(lid)
    acts = (LeadActivity.query.filter_by(lead_id=lid)
            .order_by(LeadActivity.occurred_at.desc()).all())
    return jsonify([a.to_dict() for a in acts])


@app.route('/api/leads/<int:lid>/activities', methods=['POST'])
@require_auth
def api_add_activity(lid):
    _require_lead_access(lid)
    d = request.get_json(force=True) or {}
    if not d.get('kind'):
        return jsonify({'error': 'kind required (call/email/meeting/rfq/note/visit)'}), 400
    occ = datetime.utcnow()
    if d.get('occurred_at'):
        try: occ = datetime.strptime(d['occurred_at'], '%Y-%m-%dT%H:%M')
        except (ValueError, TypeError):
            try: occ = datetime.strptime(d['occurred_at'], '%Y-%m-%d')
            except (ValueError, TypeError): pass
    lead = db.session.get(Lead, lid)
    # CRM-COCKPIT-02 §3.1 — an activity save must leave a next
    # follow-up date. The payload may carry it, and the screen
    # pre-fills it with the proposal, so the usual case is one tap
    # rather than a refusal.
    from app.services import cockpit02_gate as _c2
    if d.get('followup'):
        try:
            lead.followup_date = datetime.strptime(
                str(d['followup'])[:10], '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return jsonify({'error': 'I could not read that follow-up '
                                     'date.', 'needs': 'followup'}), 400
    _dates = _c2.refusal(lead, payload=d)
    if _dates:
        db.session.rollback()
        _body, _status = _dates
        return jsonify(_body), _status
    a = LeadActivity(lead_id=lid, kind=d['kind'], subject=d.get('subject'),
                     body=d.get('body'), occurred_at=occ,
                     performed_by=session.get('emp_code'))
    db.session.add(a); db.session.commit()
    return jsonify(a.to_dict()), 201


@app.route('/api/leads/<int:lid>/stage-history', methods=['GET'])
@require_auth
def api_lead_stage_history(lid):
    _require_lead_access(lid)
    hist = (LeadStageHistory.query.filter_by(lead_id=lid)
            .order_by(LeadStageHistory.changed_at.desc()).all())
    return jsonify([h.to_dict() for h in hist])


# ─── Notes / call summary ────────────────────────────────────────────
# Its own store, its own endpoints. The Notes box must never be able to
# touch email content again: that is enforced here by there being no
# email field these handlers can write.
@app.route('/api/leads/<int:lid>/notes', methods=['GET'])
@require_auth
def api_lead_notes(lid):
    _require_lead_access(lid)
    rows = (LeadNote.query
            .filter_by(lead_id=lid, is_deleted=False)
            .order_by(LeadNote.created_at.desc()).all())
    return jsonify([r.to_dict() for r in rows])


@app.route('/api/leads/<int:lid>/notes', methods=['POST'])
@require_auth
def api_lead_note_add(lid):
    _require_lead_access(lid)
    d = request.get_json(silent=True) or {}
    text_ = (d.get('note_text') or '').strip()
    if not text_:
        return jsonify({'error': 'A note cannot be empty'}), 400
    kind = (d.get('note_type') or 'general').strip()
    if kind not in ('call', 'meeting', 'email_followup', 'general'):
        kind = 'general'
    emp = Employee.query.filter_by(emp_code=session.get('emp_code')).first()
    row = LeadNote(lead_id=lid, note_text=text_, note_type=kind,
                   author=session.get('emp_code'),
                   author_name=emp.name if emp else session.get('name'))
    db.session.add(row)
    db.session.commit()
    return jsonify({'ok': True, 'note': row.to_dict()})


@app.route('/api/leads/<int:lid>/notes/<int:note_id>', methods=['PUT'])
@require_auth
def api_lead_note_edit(lid, note_id):
    _require_lead_access(lid)
    row = LeadNote.query.filter_by(id=note_id, lead_id=lid).first_or_404()
    if row.is_deleted:
        return jsonify({'error': 'That note was deleted'}), 404
    # A note is its author's record of a conversation. Seeing the lead is
    # not permission to rewrite a colleague's account of a call; the
    # author, or someone whose scope reaches the author, may edit.
    from app.access import scope as _scope
    _sc = _scope.current()
    if not (_sc.codes is None or (row.author or '') == session.get('emp_code')
            or (row.author and _sc.reaches(row.author))):
        return jsonify({'error': 'Only the author of a note can edit it'}), 403
    d = request.get_json(silent=True) or {}
    text_ = (d.get('note_text') or '').strip()
    if not text_:
        return jsonify({'error': 'A note cannot be empty'}), 400
    new_type = (d['note_type'] if d.get('note_type') in
                ('call', 'meeting', 'email_followup', 'general')
                else row.note_type)
    if text_ == (row.note_text or '') and new_type == row.note_type:
        return jsonify({'ok': True, 'note': row.to_dict()})

    # Keep what is being replaced. Family A requires the note history to
    # be append-only; an edit that overwrote the text in place lost the
    # earlier version with no trace that it had ever existed.
    import json as _json
    history = row.revision_list()
    history.append({'note_text': row.note_text or '',
                    'note_type': row.note_type or 'general',
                    'replaced_at': datetime.utcnow().isoformat()[:19],
                    'replaced_by': session.get('emp_code') or ''})
    row.revisions = _json.dumps(history)
    row.note_text = text_
    row.note_type = new_type
    db.session.commit()
    return jsonify({'ok': True, 'note': row.to_dict()})


@app.route('/api/leads/<int:lid>/notes/<int:note_id>/revisions',
           methods=['GET'])
@require_auth
def api_lead_note_revisions(lid, note_id):
    """Every earlier version of a note, oldest first — read-only."""
    _require_lead_access(lid)
    row = LeadNote.query.filter_by(id=note_id, lead_id=lid).first_or_404()
    return jsonify({'ok': True, 'current': row.to_dict(),
                    'revisions': row.revision_list(),
                    'versions': _note_versions(row)})


def _note_versions(row):
    """The note's life as numbered versions, oldest first.

    revisions[] stores each replaced text with who replaced it and when,
    so version 1 was written by the author at creation and version k+1 by
    whoever replaced version k. The last version is the current text."""
    history = row.revision_list()
    texts = [(h.get('note_text') or '', h.get('note_type') or 'general')
             for h in history] + [(row.note_text or '',
                                   row.note_type or 'general')]
    writers = [(row.author or '', str(row.created_at)[:19]
                if row.created_at else '')]
    writers += [(h.get('replaced_by') or '', h.get('replaced_at') or '')
                for h in history]
    codes = {w for w, _ in writers if w}
    names = {e.emp_code: e.name for e in Employee.query.filter(
        Employee.emp_code.in_(codes)).all()} if codes else {}
    out = []
    for i, ((text_, kind), (who, when)) in enumerate(zip(texts, writers)):
        out.append({'version': i + 1, 'note_text': text_, 'note_type': kind,
                    'written_by': who, 'written_by_name': names.get(who, who),
                    'written_at': when, 'current': i == len(texts) - 1})
    return out


@app.route('/api/leads/<int:lid>/classification', methods=['GET'])
@require_auth
def api_lead_classification(lid):
    """How this lead came to be: the intake decision that created it and
    the vertical recommendation, in words a salesperson can check."""
    lead = _require_lead_access(lid)
    row = (EmailClassification.query
           .filter(EmailClassification.created_lead_id == lid)
           .order_by(EmailClassification.id.desc()).first())
    decision = None
    if row is not None:
        from app.services.lead_intake import Klass
        payload = dict(row.payload or {})
        cls = row.corrected_to or row.classification
        decision = {
            'classification': cls,
            'label': Klass.LABELS.get(cls, cls or ''),
            'decided_by': row.decided_by or '',
            'reason': row.reason or '',
            'confidence': row.confidence,
            'corrected': bool(row.corrected_to),
            'correction_reason': row.correction_reason or '',
            'keywords': payload.get('keywords') or [],
            'score_parts': payload.get('score_parts') or {},
        }
    return jsonify({'ok': True, 'decision': decision, 'vertical': {
        'value': lead.procam_vertical or '',
        'confidence': lead.vertical_confidence,
        'reason': lead.vertical_reason or '',
    }})


@app.route('/api/notes/search', methods=['GET'])
@require_auth
def api_notes_search():
    """Search the notes the viewer may see.

    Keyword search ranks by how many query words a note contains, how
    often, and how recent it is. With an internal embedder configured the
    Copilot index adds notes that match by meaning rather than wording.
    Filters: author, date range, lead."""
    from app.notes_search import search_notes
    a = request.args
    try:
        limit = max(1, min(int(a.get('limit') or 50), 200))
    except ValueError:
        limit = 50
    result = search_notes(a.get('q') or '', author=a.get('author') or None,
                          date_from=a.get('from') or None,
                          date_to=a.get('to') or None,
                          lead_id=a.get('lead_id') or None, limit=limit)
    return jsonify(ok=True, **result)


@app.route('/api/leads/<int:lid>/notes/<int:note_id>', methods=['DELETE'])
@require_auth
def api_lead_note_delete(lid, note_id):
    """Deletes one note and nothing else.

    Scoped by lead_id as well as id so a note cannot be deleted through
    the wrong lead, and soft so a mis-click is recoverable. There is
    deliberately no endpoint that deletes an email.
    """
    _require_lead_access(lid)
    row = LeadNote.query.filter_by(id=note_id, lead_id=lid).first_or_404()
    row.is_deleted = True
    db.session.commit()
    return jsonify({'ok': True})


# ─── Email trail ─────────────────────────────────────────────────────
@app.route('/api/leads/<int:lid>/emails', methods=['GET'])
@require_auth
def api_lead_emails(lid):
    """The whole thread, oldest first — read-only.

    Falls back to the preserved original_email_* columns when no trail
    row exists yet, so a lead that predates the trail still shows its
    enquiry rather than an empty thread.
    """
    lead = _require_lead_access(lid)
    q = LeadEmail.query.filter_by(lead_id=lid)
    # §7 — ?kind=rate_sourcing gives the supplier correspondence on its
    # own, ?kind=customer gives the conversation without it. Same rows,
    # separated by the class that filed them.
    kind = (request.args.get('kind') or '').strip()
    rows = q.order_by(LeadEmail.sent_or_received_at.asc(),
                      LeadEmail.id.asc()).all()
    # §11. The split is decided on the evidence rather than on the
    # stored class alone: a message that arrived from this lead's own
    # customer is customer mail whatever the classifier called it, and
    # a company that both supplies us and buys from us is how it came
    # to be called something else. `mail_filing` holds the one rule.
    if kind in ('rate_sourcing', 'customer'):
        from app.services import mail_filing
        supplier = [r for r in rows if mail_filing.is_supplier_facing(lead, r)]
        rows = (supplier if kind == 'rate_sourcing'
                else [r for r in rows if r not in supplier])
    out = [r.to_dict() for r in rows]
    # CRM-MAIL-2026-11-11 §11. The fallback below is for a lead whose
    # trail has no rows yet; it synthesises the enquiry out of the
    # original_email_* columns. It was running for EVERY kind, so on
    # a lead with no trail rows the customer's own RFQ appeared under
    # "Rate sourcing — what we asked suppliers, kept out of the
    # customer thread" as well as under the Email trail. It is the
    # customer's first message by definition: nothing we asked a
    # supplier is in those columns.
    if kind == 'rate_sourcing':
        return jsonify(out)
    if not out and lead.original_email_body:
        out.append({
            'id': None, 'lead_id': lid, 'direction': 'inbound',
            'from_addr': lead.original_email_from or '',
            'to_addr': '', 'cc': '',
            'subject': lead.original_email_subject or '',
            'body': lead.original_email_body,
            'at': (str(lead.original_email_received_at)[:19]
                   if lead.original_email_received_at else ''),
            'created_by': '', 'source': lead.original_email_source or '',
            'status': 'received',
        })
    return jsonify(out)


@app.route('/api/leads/<int:lid>/emails', methods=['POST'])
@require_auth
def api_lead_email_add(lid):
    """Append an outbound email — a draft, or one recorded as sent.

    Append-only by construction: this creates a row and never updates
    one, so a reply cannot overwrite the enquiry it answers.
    """
    _require_lead_access(lid)
    d = request.get_json(silent=True) or {}
    body = (d.get('body') or '').strip()
    if not body:
        return jsonify({'error': 'An email needs a body'}), 400
    status = 'sent' if d.get('status') == 'sent' else 'draft'
    row = LeadEmail(
        lead_id=lid, direction='outbound',
        from_addr=(d.get('from_addr') or '').strip() or None,
        to_addr=(d.get('to_addr') or '').strip() or None,
        cc=(d.get('cc') or '').strip() or None,
        subject=(d.get('subject') or '').strip() or None,
        body=body,
        sent_or_received_at=datetime.utcnow(),
        created_by=session.get('emp_code'),
        source='sent_in_crm' if status == 'sent' else 'drafted_in_crm',
        status=status)
    db.session.add(row)
    # CRM-MAIL-2026-11-11 §3+§5. Writing to the customer answers a
    # chase; a draft does not. Same event, same transaction, so
    # "we replied" and "the flag cleared" cannot drift apart.
    if status == 'sent':
        try:
            from app.services import mail_chase
            mail_chase.answered(Lead.query.get(lid),
                                actor=session.get('emp_code') or 'system')
        except Exception:
            app.logger.exception('could not clear the chase on lead %s', lid)
    db.session.commit()
    return jsonify({'ok': True, 'email': row.to_dict()})


@app.route('/api/leads/<int:lid>/emails/<int:email_id>/sent',
           methods=['POST'])
@require_auth
def api_lead_email_mark_sent(lid, email_id):
    """Move one outbound draft to sent. The only change a trail row allows.

    Recording a draft and then recording "sent" as a second row left the
    trail holding the same email twice. This is a state transition on the
    draft itself — and only that: subject, body, recipients and author
    are not accepted here and cannot change, so the trail stays
    append-only in every sense that matters.

    Refused for inbound mail (a customer's email is never "sent" by us),
    for a row already sent, and for a row belonging to another lead.
    """
    _require_lead_access(lid)
    row = LeadEmail.query.filter_by(id=email_id, lead_id=lid).first_or_404()
    if row.direction != 'outbound':
        return jsonify({'ok': False,
                        'error': 'Only an outbound draft can be marked sent'}), 400
    if row.status == 'sent':
        return jsonify({'ok': True, 'email': row.to_dict(),
                        'already': True})
    if row.status != 'draft':
        return jsonify({'ok': False,
                        'error': f'A {row.status} email cannot be marked sent'}), 400
    row.status = 'sent'
    row.source = 'sent_in_crm'
    row.sent_or_received_at = datetime.utcnow()
    db.session.commit()
    return jsonify({'ok': True, 'email': row.to_dict()})


@app.route('/api/leads/<int:lid>/history', methods=['GET'])
@require_auth
def api_lead_history(lid):
    """Combined activity + stage-history timeline for the Sales Pipeline
    drawer. Returns a chronologically-sorted single feed so the frontend
    can render one list instead of two."""
    _require_lead_access(lid)
    acts = (LeadActivity.query.filter_by(lead_id=lid)
            .order_by(LeadActivity.occurred_at.desc()).all())
    hist = (LeadStageHistory.query.filter_by(lead_id=lid)
            .order_by(LeadStageHistory.changed_at.desc()).all())
    events = []
    for a in acts:
        events.append({
            'kind': 'activity', 'sub_kind': a.kind,
            'when': str(a.occurred_at)[:16] if a.occurred_at else '',
            'subject': a.subject or '', 'body': a.body or '',
            'by': a.performed_by or '',
        })
    for h in hist:
        events.append({
            'kind': 'stage',
            'when': str(h.changed_at)[:16] if h.changed_at else '',
            'from_stage': h.from_stage or '',
            'to_stage': h.to_stage or '',
            'note': h.note or '', 'by': h.changed_by or '',
        })
    # Reassignments belong in the same timeline: "why did this stall?" is
    # usually answered by when it changed hands.
    for a in (LeadAssignmentHistory.query.filter_by(lead_id=lid)
              .order_by(LeadAssignmentHistory.changed_at.desc()).all()):
        events.append({
            'kind': 'assignment',
            'when': str(a.changed_at)[:16] if a.changed_at else '',
            'from_primary': a.from_primary or '',
            'to_primary': a.to_primary or '',
            'from_secondary': a.from_secondary or '',
            'to_secondary': a.to_secondary or '',
            'note': a.note or '', 'by': a.changed_by or '',
        })
    # UAT 9 Dec: history showed employee codes. Names, as the journey
    # tab does; a code nobody maps to stays a code.
    from app.services.rfq_board import name_of as _name_of
    for e in events:
        for k in ('by', 'from_primary', 'to_primary',
                  'from_secondary', 'to_secondary'):
            if e.get(k):
                e[k] = _name_of(e[k])
    events.sort(key=lambda x: x.get('when') or '', reverse=True)
    return jsonify(events)


# ---------- AI Outreach ----------
@app.route('/api/outreach/generate', methods=['POST'])
@require_auth
@limiter.limit("20/hour")
def api_outreach_generate():
    api_key = os.environ.get('ANTHROPIC_API_KEY')
    if not api_key:
        # The user sees this. BRAND-NEUTRAL-01, and rule 0.6 of
        # PROCAM-DECISIONS-02NOV: no provider or model name in an error.
        # Naming the environment variable named the vendor, in the one
        # place a salesperson would have read it — and told them to go
        # and set a server variable, which is not their job either.
        return jsonify({'error':
            'AI Outreach is not switched on yet. The tech team sets it '
            'up on the server — raise a ticket and it will be done.'}), 503
    d = request.get_json(force=True) or {}
    lead_id = d.get('lead_id')
    channel = d.get('channel', 'email')
    tone = d.get('tone', 'professional')
    goal = d.get('goal', 'introduce Procam and request a meeting')

    # Through the caller's scope: this context goes to an external model,
    # and a lead the caller cannot open is not theirs to send.
    lead = (leads_for_user().filter(Lead.id == lead_id).first()
            if lead_id else None)
    if lead_id and lead is None:
        return jsonify({'error': 'Lead not found'}), 404
    company = None
    if d.get('company_id'):
        company = Company.query.get(d['company_id'])

    ctx = []
    if lead:
        # Lead model uses `pic` (contact person) + `designation_pic`.
        # Older code referenced `lead.contact_person` which doesn't exist and
        # raised AttributeError → 502 to every UI call.
        ctx.append(f"Lead: {lead.company or ''} · {lead.pic or ''}")
        if lead.designation_pic:
            ctx.append(f"Designation: {lead.designation_pic}")
        if lead.industry:      ctx.append(f"Industry: {lead.industry}")
        if lead.procam_vertical: ctx.append(f"Procam vertical: {lead.procam_vertical}")
        if lead.stage:         ctx.append(f"Stage: {lead.stage}")
        if lead.city or lead.state:
            ctx.append(f"Location: {', '.join(filter(None, [lead.city, lead.state]))}")
        # Prefer AI-extracted rich context if available (email leads)
        if getattr(lead, 'email_extracted_json', None):
            try:
                x = json.loads(lead.email_extracted_json)
                if x.get('one_line_summary'):
                    ctx.append(f"Their inquiry: {x['one_line_summary']}")
                if x.get('cargo_type'):
                    ctx.append(f"Cargo: {x.get('cargo_type')} "
                               f"{x.get('cargo_weight_mt','')} MT".strip())
                if x.get('origin') or x.get('destination'):
                    ctx.append(f"Route: {x.get('origin','—')} → {x.get('destination','—')}")
            except Exception:
                pass
        elif lead.notes:
            ctx.append(f"Notes: {lead.notes[:400]}")
    if company:
        ctx.append(f"Company: {company.name} · {company.industry or ''}")
        if company.notes: ctx.append(f"Company notes: {company.notes[:400]}")
    context = "\n".join(ctx) or "(no lead/company context provided)"

    # Frontend may pass a fully composed prompt (rich, Procam-specific) as
    # `extra_prompt`. Prefer it, otherwise fall back to a generic template.
    extra_prompt = (d.get('extra_prompt') or '').strip()[:1000]
    if extra_prompt:
        prompt = extra_prompt + "\n\nContext:\n" + context
    else:
        prompt = (
            f"You are drafting an outreach {channel} on behalf of Procam Logistics — "
            f"a heavy-haulage, project-freight, installation and warehousing firm.\n\n"
            f"Context:\n{context}\n\n"
            f"Goal: {goal}\n"
            f"Tone: {tone}\n\n"
            f"Write a short {channel} draft. If email, include Subject on the first line "
            f"prefixed 'Subject:'. Keep it under 180 words. No emojis."
        )
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=api_key)
        resp = client.messages.create(
            model=os.environ.get('ANTHROPIC_MODEL', 'claude-sonnet-4-5-20250929'),
            max_tokens=600,
            messages=[{'role': 'user', 'content': prompt}])
        text = ''.join(b.text for b in resp.content if hasattr(b, 'text')).strip()
    except Exception as e:
        app.logger.exception('Unhandled error in api_outreach_generate')
        return jsonify({'error': 'Internal server error'}), 502

    subject, body = '', text
    if channel == 'email' and text.lower().startswith('subject:'):
        first, _, rest = text.partition('\n')
        subject = first.split(':', 1)[1].strip()
        body = rest.strip()

    from hashlib import sha256
    draft = OutreachDraft(
        lead_id=lead_id, company_id=d.get('company_id'), channel=channel,
        subject=subject, body=body,
        model=os.environ.get('ANTHROPIC_MODEL', 'claude-sonnet-4-5-20250929'),
        prompt_hash=sha256(prompt.encode()).hexdigest()[:32],
        status='draft', generated_by=session.get('emp_code'))
    db.session.add(draft); db.session.commit()
    return jsonify(draft.to_dict()), 201


# ---------- Smarter import — fuzzy header + preview → commit ----------
_HEADER_SYNONYMS = {
    'company':        ['company', 'company name', 'organisation', 'organization',
                       'org', 'client', 'account', 'firm', 'business'],
    'contact_person': ['contact', 'contact person', 'contact name', 'name',
                       'person', 'poc', 'point of contact'],
    'email':          ['email', 'e-mail', 'mail', 'email id', 'email address'],
    'phone':          ['phone', 'mobile', 'cell', 'contact number', 'tel',
                       'telephone', 'phone number'],
    'designation':    ['designation', 'title', 'role', 'position', 'job title'],
    'industry':       ['industry', 'sector', 'vertical', 'segment'],
    'city':           ['city', 'location'],
    'country':        ['country'],
    'stage':          ['stage', 'status', 'lead stage', 'pipeline stage'],
    'source':         ['source', 'lead source', 'referred by'],
    'notes':          ['notes', 'remarks', 'comments', 'description'],
    'opp_number':     ['opp number', 'opportunity number', 'opp no',
                       'opportunity no', 'opp id'],
    'website':        ['website', 'web', 'url', 'homepage'],
    'linkedin':       ['linkedin', 'linkedin url', 'linkedin profile'],
    'address':        ['address', 'street', 'street address'],
}


def _fuzzy_map_headers(headers, target_fields=None):
    """Map spreadsheet headers → our canonical field names using fuzzy matching."""
    target_fields = target_fields or list(_HEADER_SYNONYMS.keys())
    try:
        from rapidfuzz import fuzz
        def score(a, b): return fuzz.token_set_ratio(a, b)
    except ImportError:
        def score(a, b): return int(difflib.SequenceMatcher(None, a, b).ratio() * 100)

    result = {}
    used = set()
    lowered = [(h, (h or '').strip().lower()) for h in headers]
    for canon in target_fields:
        candidates = _HEADER_SYNONYMS.get(canon, [canon])
        best_hdr, best_score = None, 0
        for hdr, hl in lowered:
            if hdr in used: continue
            s = max(score(hl, c) for c in candidates)
            if s > best_score:
                best_score = s; best_hdr = hdr
        if best_hdr and best_score >= 82:
            result[best_hdr] = canon
            used.add(best_hdr)
    return result


def _parse_upload(f):
    """Return (headers, list-of-dict-rows) from an .xlsx/.xls/.csv upload."""
    name = (f.filename or '').lower()
    data = f.read()
    if name.endswith('.csv'):
        import csv as csvmod
        rdr = csvmod.DictReader(io.StringIO(data.decode('utf-8-sig', errors='replace')))
        headers = rdr.fieldnames or []
        rows = list(rdr)
    else:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
        ws = wb.active
        rows_iter = ws.iter_rows(values_only=True)
        headers = [str(v).strip() if v is not None else '' for v in next(rows_iter, [])]
        rows = []
        for r in rows_iter:
            if all(v is None or str(v).strip() == '' for v in r):
                continue
            rows.append({headers[i]: r[i] for i in range(min(len(headers), len(r)))})
    return headers, rows


@app.route('/api/leads/import/preview', methods=['POST'])
@require_auth
def api_leads_import_preview():
    if 'file' not in request.files:
        return jsonify({'error': 'No file uploaded'}), 400
    f = request.files['file']
    if len(f.read()) > 15 * 1024 * 1024:
        return jsonify({'error': 'File too large (max 15 MB)'}), 400
    f.stream.seek(0)
    from app.utils.file_validation import UploadRejected, ext_of, validate
    _ext = ext_of(f.filename)
    if _ext not in ('.csv', '.txt', '.xlsx', '.xls'):
        return jsonify({'error': 'Upload a .csv or .xlsx file'}), 400
    try:
        validate(f.stream, _ext)
    except UploadRejected as exc:
        return jsonify({'error': str(exc)}), 400
    try:
        headers, rows = _parse_upload(f)
    except Exception as e:
        app.logger.exception('Unhandled error in api_leads_import_preview')
        return jsonify({'error': 'Could not parse uploaded file'}), 400
    mapping = _fuzzy_map_headers(headers)
    preview = []
    errors = []
    dupes = []
    seen = set()
    for i, r in enumerate(rows, 1):
        norm = {mapping[h]: r[h] for h in mapping if h in r and r[h] not in (None, '')}
        errs = []
        if not norm.get('company') and not norm.get('contact_person'):
            errs.append('Missing company + contact')
        if norm.get('email') and '@' not in str(norm['email']):
            errs.append('Invalid email')
        dupe_key = ((norm.get('company') or '').strip().lower(),
                    (norm.get('email') or '').strip().lower())
        is_dupe = False
        if dupe_key in seen:
            is_dupe = True; dupes.append(i)
        seen.add(dupe_key)
        if norm.get('company') and Lead.query.filter(
                db.func.lower(Lead.company) == dupe_key[0]).first():
            is_dupe = True
        preview.append({'row': i, 'data': norm, 'errors': errs,
                        'duplicate': is_dupe, 'raw': dict(r)})
        if errs: errors.append(i)

    batch = ImportBatch(kind='leads', filename=f.filename,
                       header_map=json.dumps(mapping),
                       total_rows=len(rows),
                       valid_rows=len(rows) - len(errors) - len(dupes),
                       error_rows=len(errors),
                       duplicate_rows=len(dupes),
                       preview_data=json.dumps(preview[:500]),
                       created_by=session.get('emp_code'))
    db.session.add(batch); db.session.commit()

    return jsonify({
        'batch_id': batch.id, 'headers': headers, 'header_map': mapping,
        'total': len(rows),
        'valid': batch.valid_rows, 'errors': batch.error_rows,
        'duplicates': batch.duplicate_rows,
        'preview': preview[:200],
        'note': 'Review the preview then POST /api/leads/import/commit with '
                '{"batch_id": <id>, "skip_duplicates": true} to import.'
    })


@app.route('/api/leads/import/commit', methods=['POST'])
@require_auth
def api_leads_import_commit():
    d = request.get_json(force=True) or {}
    batch = ImportBatch.query.get_or_404(d.get('batch_id'))
    # Batch ids are sequential. Without this, anyone could commit a sheet
    # another person uploaded — and the leads land assigned to them.
    if batch.created_by != session.get('emp_code') and \
            not _matrix_can('admin.master'):
        return jsonify({'error': 'Import batch not found'}), 404
    if batch.committed:
        return jsonify({'error': 'Batch already committed'}), 400
    skip_dupes = bool(d.get('skip_duplicates', True))
    preview = json.loads(batch.preview_data or '[]')
    added = skipped = 0
    for row in preview:
        n = row.get('data') or {}
        if row.get('errors'): skipped += 1; continue
        if row.get('duplicate') and skip_dupes: skipped += 1; continue
        # Canonical field names (from _HEADER_SYNONYMS) → actual Lead columns.
        # Lead uses `pic` / `designation_pic` (legacy) — keep both worlds happy.
        lead = Lead(
            company=(n.get('company') or '').strip() or 'Unknown',
            pic=n.get('contact_person'),
            designation_pic=n.get('designation'),
            email=n.get('email'), phone=n.get('phone'),
            industry=n.get('industry'),
            city=n.get('city'), country=n.get('country') or 'India',
            stage=n.get('stage') or 'New',
            source=n.get('source') or 'import',
            notes=n.get('notes'), opp_number=n.get('opp_number'),
            linkedin=n.get('linkedin'),
            assigned_to=session.get('emp_code'),
        )
        db.session.add(lead); added += 1
    batch.committed = True
    batch.committed_at = datetime.utcnow()
    from app.services import audit as _audit
    _audit.record('import.commit', 'import_batch', batch.id,
                  new={'filename': batch.filename, 'imported': added,
                       'skipped': skipped})
    db.session.commit()
    return jsonify({'imported': added, 'skipped': skipped,
                    'batch_id': batch.id})


# ─────────────────── INIT DB ───────────────────

SEED_EMPLOYEES_CSV = os.environ.get('SEED_EMPLOYEES_CSV') or os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    'data', 'private', 'seed_employees.csv')


def _load_seed_employees(path=SEED_EMPLOYEES_CSV):
    """Rows for the first-boot employee seed, read from a private CSV.

    The Employee Master holds real names, so it is kept out of git. The
    file is produced by exporting the Employee Master, one row per
    employee, with the header
    emp_code,name,email,department,designation,vertical,role
    and saved as data/private/seed_employees.csv (git-ignored).

    When the file is absent no employees are seeded; init_db then seeds
    PCM001 from ADMIN_INITIAL_PASSWORD so a fresh install can still be
    opened. Returns (emp_code, name, email, department, designation,
    vertical, role) tuples.
    """
    if not os.path.exists(path):
        return []
    import csv
    rows = []
    with open(path, newline='', encoding='utf-8-sig') as fh:
        for rec in csv.DictReader(fh):
            val = {k.strip().lower(): (v or '').strip()
                   for k, v in rec.items() if k}
            if not val.get('emp_code'):
                continue
            rows.append((val['emp_code'], val.get('name', ''),
                         val.get('email', ''), val.get('department', ''),
                         val.get('designation', ''), val.get('vertical', ''),
                         val.get('role') or 'user'))
    return rows


#: (index name, table, column) — see init_db.
BOOT_INDEXES = (
    ('ix_leads_assigned_to', 'leads', 'assigned_to'),
    ('ix_leads_stage', 'leads', 'stage'),
    ('ix_leads_created_at', 'leads', 'created_at'),
    ('ix_leads_updated_at', 'leads', 'updated_at'),
    ('ix_leads_followup_date', 'leads', 'followup_date'),
    ('ix_contacts_assigned_to', 'contacts', 'assigned_to'),
    ('ix_opportunities_stage', 'opportunities', 'stage'),
)


def init_db():
    with app.app_context():
        # Models that live in app/models are otherwise imported lazily, so
        # create_all would not know about them on a fresh database.
        # Order matters: a table's foreign keys must find the tables
        # they point at already on the metadata, so the long-standing
        # modules load before the newer ones that reference them.
        for _m in ('app.models.access', 'app.models.audit',
                   'app.models.data_quality',
                   'presales.models', 'presales.models_projects',
                   'app.models.rfq', 'app.models.quote',
                   'app.models.tms_handover', 'app.models.competitor',
                   'app.models.public_source', 'app.models.task_engine',
                   'app.models.notification', 'app.models.review',
                   'app.models.mailops', 'app.models.restriction',
                   'app.models.ingest_log', 'app.models.integration',
                   # CRM-USER-ISSUES-02NOV §3 — every notification the
                   # CRM tried, including the ones that never reached
                   # the outbox, which is where §3's silence lived.
                   'app.models.notification_log',
                   # CRM-WA-01 §2 — what a lead merge moved, by row id,
                   # so the merge can be reversed. The old merge
                   # recorded counts, which made it auditable and still
                   # irreversible.
                   'app.models.lead_merge',
                   'app.models.email_admin', 'app.models.assignment',
                   'app.models.escalation', 'app.models.intel',
                   # After rfq and quote: ff_rate_requests points at
                   # both rfqs and rate_sourcing_lines.
                   'app.models.ff',
                   # After quote: both tables point at quotes.id.
                   'app.models.quote_terms',
                   # CRM-RSA-01 — the rate-sourcing vendor master.
                   'app.models.rate_vendor',
                   'app.directory.models'):
            try:
                __import__(_m)
            except Exception as _exc:              # pragma: no cover
                app.logger.warning('model import %s failed: %s', _m, _exc)
        try:
            db.create_all()
        except Exception as _exc:
            # A model whose foreign key cannot be resolved must not stop
            # the CRM booting: the tables that do resolve are created,
            # and the missing one is named in the log and by the
            # preflight's schema drift check.
            db.session.rollback()
            app.logger.error('create_all stopped early: %s', _exc)
        # Additive column autoheal — safe to run every boot (Postgres
        # ADD COLUMN IF NOT EXISTS + SQLite's ALTER TABLE won't error if
        # column exists thanks to the try/except).
        from sqlalchemy import text as _sql
        # SQLite doesn't accept `BOOLEAN DEFAULT FALSE` as a literal
        # (booleans aren't a SQL type there) — use INTEGER 0/1 instead,
        # which SQLAlchemy's Boolean adapter reads back as Python bool.
        _is_sqlite = db.engine.dialect.name == 'sqlite'
        _bool_ddl  = 'INTEGER DEFAULT 0' if _is_sqlite else 'BOOLEAN DEFAULT FALSE'
        _adds = [
            ('companies',     'state',            'VARCHAR(80)'),
            ('companies',     'aliases',          'JSON'),
            ('leads',         'value_source',     'VARCHAR(24)'),
            ('leads',         'value_confirmed',  'BOOLEAN'),
            ('quotes',        'terms_version_id', 'INTEGER'),
            ('ff_handover_packs', 'client_po_number', 'VARCHAR(60)'),
            ('companies',     'default_gst_treatment', 'VARCHAR(24)'),
            ('quotes',        'incoterm_place',   'VARCHAR(160)'),
            ('quotes',        'gst_treatment',    'VARCHAR(24)'),
            ('rfqs',          'direction',        'VARCHAR(12)'),
            ('employees',     'left_on',          'DATE'),
            ('employees',     'left_note',        'VARCHAR(200)'),
            ('rfqs',          'shipper_name',     'VARCHAR(200)'),
            ('rfqs',          'shipper_address',  'TEXT'),
            ('rfqs',          'consignee_name',   'VARCHAR(200)'),
            ('rfqs',          'consignee_address', 'TEXT'),
            ('leads',         'origin',           'VARCHAR(200)'),
            ('leads',         'destination',      'VARCHAR(200)'),
            ('leads',         'site_location',    'VARCHAR(200)'),
            ('quote_lines',   'vehicle_source',   'VARCHAR(10)'),
            ('rfqs',          'pol_code',         'VARCHAR(10)'),
            ('rfqs',          'pol_name',         'VARCHAR(120)'),
            ('rfqs',          'pod_code',         'VARCHAR(10)'),
            ('rfqs',          'pod_name',         'VARCHAR(120)'),
            ('rfqs',          'hs_code',          'VARCHAR(20)'),
            ('rfqs',          'package_count',    'INTEGER'),
            ('rfqs',          'package_kind',     'VARCHAR(60)'),
            ('rfqs',          'gross_weight_kg',  'NUMERIC(14,3)'),
            ('rfqs',          'volume_cbm',       'NUMERIC(12,3)'),
            ('rfqs',          'container_count',  'INTEGER'),
            ('rfqs',          'is_dangerous',     'BOOLEAN'),
            ('rfqs',          'dg_class',         'VARCHAR(20)'),
            ('rfqs',          'un_number',        'VARCHAR(12)'),
            ('leads',         'forwarded_by_email', 'VARCHAR(320)'),
            ('leads',         'forwarded_by_name', 'VARCHAR(160)'),
            ('leads',         'forwarded_subject', 'VARCHAR(500)'),
            ('leads',         'lead_type',        'VARCHAR(32)'),
            ('leads',         'lead_platform',    'VARCHAR(40)'),
            ('leads',         'bid_outcome',      'VARCHAR(16)'),
            ('leads',         'bid_reason',       'VARCHAR(300)'),
            ('contacts',      'state',            'VARCHAR(80)'),
            # CRM-RSA-01 — columns added to the sourcing-line vendor pick
            # after the table shipped, so create_all will not add them.
            ('rate_sourcing_line_vendors', 'sent_at', 'TIMESTAMP'),
            ('rate_sourcing_line_vendors', 'rate_amount', 'NUMERIC(15,2)'),
            ('rate_sourcing_line_vendors', 'rate_currency', 'VARCHAR(6)'),
            ('rate_sourcing_line_vendors', 'rate_validity_until', 'DATE'),
            ('rate_sourcing_line_vendors', 'rate_remarks', 'TEXT'),
            ('rate_sourcing_line_vendors', 'responded_at', 'TIMESTAMP'),
            ('rate_sourcing_line_vendors', 'reply_received_at', 'TIMESTAMP'),
            ('rate_sourcing_line_vendors', 'reply_subject', 'VARCHAR(500)'),
            ('rate_sourcing_line_vendors', 'reply_from', 'VARCHAR(320)'),
            ('rate_sourcing_line_vendors', 'follow_up_count', 'INTEGER DEFAULT 0'),
            ('rate_sourcing_line_vendors', 'last_followup_at', 'TIMESTAMP'),
            ('rate_sourcing_line_vendors', 'award_reason', 'VARCHAR(400)'),
            ('rate_sourcing_line_vendors', 'awarded_at', 'TIMESTAMP'),
            ('rate_sourcing_line_vendors', 'reply_raw_id', 'INTEGER'),
            ('rate_sourcing_line_vendors', 'reply_body', 'TEXT'),
            ('rate_sourcing_line_vendors', 'surcharges_json', 'TEXT'),
            ('rate_sourcing_lines', 'units', 'INTEGER'),
            ('rate_sourcing_lines', 'buy_all_in_inr', 'NUMERIC(16,2)'),
            ('rate_sourcing_lines', 'buy_surcharges_json', 'TEXT'),
            ('rate_sourcing_line_vendors', 'suggested_json', 'TEXT'),
            ('rate_sourcing_line_vendors', 'suggested_at', 'TIMESTAMP'),
            # CRM-SEARCH-SCAN-01 Part 2 — what a business card carries
            # and the contact row had nowhere to put: the department,
            # the street and postal code, and the photograph of the
            # card itself, which stays with the person it names.
            ('contacts',      'department',       'VARCHAR(120)'),
            ('contacts',      'address',          'TEXT'),
            ('contacts',      'postal_code',      'VARCHAR(16)'),
            ('contacts',      'card_image_path',  'TEXT'),
            # UAT 19 Nov — the desk, editable on the contact card.
            ('contacts',      'vertical',         'VARCHAR(80)'),
            ('business_card_imports', 'back_image_path', 'TEXT'),
            ('business_card_imports', 'confidence_json', 'JSON'),
            ('business_card_imports', 'prep_notes',      'TEXT'),
            ('opportunities', 'won_project_ref',  'VARCHAR(60)'),
            ('opportunities', 'won_project_at',   'TIMESTAMP'),
            # Dashboard v2 (Phase 1-3)
            ('leads',         'lost_reason',      'VARCHAR(60)'),
            # CRM-TIDY-01 — Sea / Air / Multimodal on forwarding leads
            ('leads',         'mode',             'VARCHAR(20)'),
            # CRM-MAIL-2026-11-11 §3+§5 — the customer is chasing us
            ('leads',         'chasing_since',    'TIMESTAMP'),
            ('leads',         'chase_count',      'INTEGER DEFAULT 0'),
            # CRM-FINAL-13NOV item 11 — where the vertical came from,
            # as a word, so a rule can refuse to route on a guess
            ('leads',         'vertical_source',  'VARCHAR(16)'),
            # Escalation folded onto the task instead of a second row
            ('task_instances', 'escalated',    _bool_ddl),
            ('task_instances', 'escalated_to', 'VARCHAR(40)'),
            ('task_instances', 'escalated_at', 'TIMESTAMP'),
            # FF-COMMS-01 R2 — the client reference number
            ('leads',               'crn',                   'VARCHAR(24)'),
            ('leads',               'business_unit',         'VARCHAR(5)'),
            ('rfqs',                'crn',                   'VARCHAR(24)'),
            ('rfqs',                'vendor_crn',            'VARCHAR(24)'),
            ('quotes',              'crn',                   'VARCHAR(24)'),
            # FF-COMMS-01 R1 — charge groups, cost and the CHA mode
            ('quote_lines',         'charge_group',          'VARCHAR(24)'),
            ('quote_lines',         'cost_amount',           'NUMERIC(15,2)'),
            ('quote_lines',         'cost_currency',         'VARCHAR(6)'),
            ('quote_lines',         'cost_inr',              'NUMERIC(15,2)'),
            ('quote_lines',         'source_rate_request_id', 'INTEGER'),
            ('quotes',              'incoterm',              'VARCHAR(8)'),
            ('quotes',              'client_party',          'VARCHAR(12)'),
            ('rate_sourcing_lines', 'cha_mode',              'VARCHAR(12)'),
            ('rate_sourcing_lines', 'charge_group',          'VARCHAR(24)'),
            # The Lost dialog captures what the retired tasks asked for
            ('leads', 'lost_to_competitor_id', 'INTEGER'),
            ('leads', 'debrief_note',          'TEXT'),
            ('leads', 'hold_note',             'TEXT'),
            ('leads',         'stage_entered_at', 'TIMESTAMP'),
            ('employees',     'is_vertical_head', _bool_ddl),
            ('employees',     'vertical_head_id', 'INTEGER'),
            # 2026-10 production hardening — sessions and sign-in
            ('employees',     'session_version',  'INTEGER DEFAULT 0'),
            ('employees',     'failed_logins',    'INTEGER DEFAULT 0'),
            ('employees',     'locked_until',     'TIMESTAMP'),
            ('employees',     'temp_password_expires_at', 'TIMESTAMP'),
            # Vendor Master
            ('vendor_domains', 'name',       'VARCHAR(200)'),
            ('vendor_domains', 'notes',      'TEXT'),
            ('vendor_domains', 'updated_at', 'TIMESTAMP'),
            ('vendor_domains', 'updated_by', 'VARCHAR(20)'),
            # v2026-10 final audit. A model column the database lacks breaks
            # EVERY query on that table, so a restart that lands before the
            # migration script runs would take the lead list and the notes
            # panel down. These make the boot self-sufficient; the scripts
            # remain for --check and --down.
            ('leads',         'vertical_confidence', 'INTEGER'),
            ('leads',         'vertical_reason',     'VARCHAR(200)'),
            # Lead commercial values — also scripts/2026_10_05_lead_commercial_values.py
            ('leads', 'value_currency',        "VARCHAR(3) DEFAULT 'INR'"),
            ('leads', 'opportunity_value_num', 'NUMERIC(15,2)'),
            ('leads', 'opportunity_fx_rate',   'NUMERIC(12,4)'),
            ('leads', 'value_basis',           'VARCHAR(20)'),
            ('leads', 'quote_no',              'VARCHAR(40)'),
            ('leads', 'quote_value_num',       'NUMERIC(15,2)'),
            ('leads', 'quote_fx_rate',         'NUMERIC(12,4)'),
            ('leads', 'quote_date',            'DATE'),
            ('leads', 'quote_validity_date',   'DATE'),
            ('leads', 'quote_cost_num',        'NUMERIC(15,2)'),
            ('leads', 'quote_revision',        'INTEGER DEFAULT 0'),
            ('leads', 'quote_revisions',       'JSON'),
            ('leads', 'quote_recorded_by',     'VARCHAR(20)'),
            ('leads', 'quote_recorded_at',     'TIMESTAMP'),
            ('leads', 'next_action',           'VARCHAR(200)'),
            ('lead_notes',    'revisions',           'TEXT'),
            ('copilot_log',   'answer',              'VARCHAR(500)'),
            # Email admin: which recipient policy chose the addresses,
            # and what the mail server actually said when it refused.
            ('email_outbox',  'reply_to',            'VARCHAR(320)'),
            ('email_outbox',  'policy_version',      'INTEGER'),
            ('email_outbox',  'smtp_code',           'INTEGER'),
            # Mail visibility: re-render a delayed message from the
            # record, and tell a repeat notification from a different
            # one about the same lead.
            ('email_outbox',  'render_json',         'TEXT'),
            ('notifications', 'content_hash',        'VARCHAR(32)'),
            ('mail_ingest_log', 'forwarded_by',        'VARCHAR(200)'),
            ('mail_ingest_log', 'forwarded_by_emp',    'VARCHAR(20)'),
            ('mail_ingest_log', 'lead_stage_at_ingest', 'VARCHAR(40)'),
        ]
        # Indexes for the filters nearly every page uses. Named as the
        # models declare them, so create_all on a new database and this on
        # an existing one produce the same schema (and the preflight's
        # drift check agrees). IF NOT EXISTS makes it free after the first
        # boot; building them on tens of thousands of rows takes moments.
        for _ix, _tbl, _col in BOOT_INDEXES:
            try:
                db.session.execute(_sql(
                    f'CREATE INDEX IF NOT EXISTS {_ix} ON {_tbl} ({_col})'))
                db.session.commit()
            except Exception as _exc:
                db.session.rollback()
                app.logger.warning('index %s not created: %s', _ix, _exc)
        for tbl, col, dtype in _adds:
            try:
                # Postgres path — supports IF NOT EXISTS on ALTER.
                db.session.execute(_sql(
                    f'ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {dtype}'))
                db.session.commit()
                app.logger.info('autoheal added %s.%s', tbl, col)
            except Exception as exc1:
                db.session.rollback()
                # SQLite path — retry without IF NOT EXISTS. Duplicate-
                # column errors are the expected case on re-boot; log
                # anything else so we notice a real failure.
                try:
                    db.session.execute(_sql(
                        f'ALTER TABLE {tbl} ADD COLUMN {col} {dtype}'))
                    db.session.commit()
                    app.logger.info('autoheal added %s.%s (retry)', tbl, col)
                except Exception as exc2:
                    db.session.rollback()
                    msg = str(exc2).lower()
                    # A table that does not exist yet is not a failure:
                    # the script that creates it creates the column too
                    # (copilot_log before its migration has run).
                    if 'no such table' in msg or 'does not exist' in msg:
                        continue
                    if 'duplicate' not in msg and 'already exists' not in msg:
                        app.logger.warning('autoheal FAILED %s.%s: %s',
                                            tbl, col, exc2)
        # Dashboard v2 — KPI tables autoheal (idempotent). Boot-time
        # create so /api/kpi/* work even before the standalone migration
        # script runs.
        for _ddl in (
            "CREATE TABLE IF NOT EXISTS kpi_settings ("
            "  id INTEGER PRIMARY KEY, kpi_key VARCHAR(60) UNIQUE NOT NULL,"
            "  name VARCHAR(200) NOT NULL, category VARCHAR(40) NOT NULL,"
            "  unit VARCHAR(20) DEFAULT 'count', source_expr TEXT,"
            "  warning_threshold NUMERIC(5,2) DEFAULT 80,"
            "  success_threshold NUMERIC(5,2) DEFAULT 100,"
            "  default_weightage NUMERIC(5,2) DEFAULT 10,"
            "  is_active BOOLEAN DEFAULT TRUE,"
            "  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            "  updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS kpi_targets ("
            "  id INTEGER PRIMARY KEY, kpi_key VARCHAR(60) NOT NULL,"
            "  scope_type VARCHAR(20) NOT NULL, scope_key VARCHAR(60),"
            "  period_type VARCHAR(20) NOT NULL, period_start DATE NOT NULL,"
            "  period_end DATE NOT NULL, target_value NUMERIC(15,2) NOT NULL,"
            "  weightage NUMERIC(5,2) DEFAULT 10, notes TEXT,"
            "  created_by VARCHAR(20), updated_by VARCHAR(20),"
            "  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            "  updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
        ):
            try:
                # Postgres needs SERIAL, but 'INTEGER PRIMARY KEY' works on
                # SQLite. For Postgres we substitute at runtime.
                if db.engine.dialect.name == 'postgresql':
                    _ddl = _ddl.replace('INTEGER PRIMARY KEY',
                                        'SERIAL PRIMARY KEY')
                db.session.execute(_sql(_ddl))
                db.session.commit()
            except Exception:
                db.session.rollback()
        # Seed default KPI catalog if empty.
        try:
            has_any = db.session.execute(_sql('SELECT 1 FROM kpi_settings LIMIT 1')).fetchone()
            if not has_any:
                _defaults = [
                    ('calls_done','Calls Done','activity','count'),
                    ('profile_sent','Profiles Sent','activity','count'),
                    ('appointments','Appointments','activity','count'),
                    ('visits','Visits','activity','count'),
                    ('rfqs_generated','RFQs Generated','activity','count'),
                    ('new_leads','New Leads','pipeline','count'),
                    ('active_pipeline','Active Pipeline','pipeline','count'),
                    ('opportunities','Opportunities','pipeline','count'),
                    ('won_count','Deals Won','pipeline','count'),
                    ('lost_count','Deals Lost','pipeline','count'),
                    ('conversion_pct','Lead → Won Conversion %','conversion','percent'),
                    ('rfq_won_pct','RFQ → Won %','conversion','percent'),
                    ('won_value','Business Won (INR M)','commercial','inr'),
                    ('pipeline_value','Pipeline Value (INR M)','commercial','inr'),
                    ('followup_compliance','Follow-up Compliance %','activity','percent'),
                ]
                for k, n, c, u in _defaults:
                    db.session.execute(_sql(
                        'INSERT INTO kpi_settings (kpi_key, name, category, unit, '
                        'warning_threshold, success_threshold, default_weightage, is_active) '
                        'VALUES (:k, :n, :c, :u, 80, 100, 10, TRUE)'),
                        {'k': k, 'n': n, 'c': c, 'u': u})
                db.session.commit()
        except Exception:
            db.session.rollback()
        # Create employees from PRERNA Employee Master if none exist
        _seeded_now = False
        if Employee.query.count() == 0:
            EMPLOYEES = _load_seed_employees(SEED_EMPLOYEES_CSV)
            _seeded_now = bool(EMPLOYEES)
            for ec, nm, em, dept, desig, vert, role in EMPLOYEES:
                e = Employee(
                    emp_code=ec, name=nm,
                    # A MISSING ADDRESS IS LEFT MISSING. This used to be
                    # `em or f"{ec.lower()}@procamgroup.in"`, which gave
                    # every employee the master had no address for an
                    # address that was never a mailbox -- 110 of 117
                    # rows here, 88 of 132 on the server. It looked like
                    # an address and `email` is unique, so nothing ever
                    # complained; every notification the CRM sent those
                    # people went nowhere, and the one screen that shows
                    # a PIC's address showed a string that cannot
                    # receive mail.
                    #
                    # None, not '': `email` is unique, so two empty
                    # strings are a duplicate while two NULLs are not,
                    # and the second employee without an address used to
                    # fail with a server error for exactly that reason
                    # (see api_create_employee).
                    #
                    # scripts/2026_11_19_staff_email_fix.py finds the
                    # real ones from the mail the CRM has already read,
                    # and lists whoever is left for HR.
                    email=(em or '').strip() or None,
                    department=dept, designation=desig,
                    vertical=vert, role=role,
                    is_active=True, industries='[]',
                    must_change_pw=True
                )
                # No usable password. The employee code used to be the
                # password, and one director account was exempt from
                # changing it — a guessable credential on every fresh
                # install. An administrator issues each person a temporary
                # password from Employees; PCM001 (below) is the way in.
                e.set_password(secrets.token_urlsafe(32))
                db.session.add(e)
            db.session.commit()
            if EMPLOYEES:
                print(f"✓ {len(EMPLOYEES)} employees seeded from Employee Master")
            else:
                print("✓ No employee seed file at data/private/seed_employees.csv "
                      "— no employees seeded")
        else:
            print(f"✓ {Employee.query.count()} employees already in database")

        # ─── PCM001 Super Admin ───
        # Seeded from the ADMIN_INITIAL_PASSWORD env var. This runs on every boot
        # but is idempotent — after the first boot it only fixes must_change_pw
        # if the admin never logged in yet. Password is NEVER exposed in source.
        pcm = Employee.query.filter_by(emp_code='PCM001').first()
        # Only bootstrap when there is genuinely no way in. PCM001 exists
        # so a fresh install can be opened at all; once real
        # administrators exist it is a standing credential nobody owns,
        # and recreating it on every boot would silently undo a decision
        # to remove it.
        _real_admin = (Employee.query
                       .filter(Employee.emp_code != 'PCM001',
                               Employee.is_active.is_(True),
                               Employee.role.in_(('admin', 'procam_admin')))
                       .first())
        # Employees seeded in this boot cannot sign in yet (see above), so
        # their administrators do not count as a way in.
        if not pcm and _real_admin is not None and not _seeded_now:
            app.logger.info(
                'PCM001 absent and %s is an active admin — not re-seeding '
                'the bootstrap account.', _real_admin.emp_code)
        elif not pcm:
            initial_pw = os.environ.get('ADMIN_INITIAL_PASSWORD')
            if not initial_pw or len(initial_pw) < 12:
                raise RuntimeError(
                    "ADMIN_INITIAL_PASSWORD must be set in .env (>=12 chars) "
                    "before first boot. Refusing to seed PCM001 with a default."
                )
            pcm = Employee(
                emp_code='PCM001', name='Procam Super Admin',
                email='admin@procamgroup.in', mobile='',
                department='Corporate', designation='Super Admin',
                vertical='All', role='admin',
                is_active=True, industries='[]',
                must_change_pw=True,
            )
            pcm.set_password(initial_pw)
            db.session.add(pcm)
            db.session.commit()
            print("✓ PCM001 Super Admin seeded from ADMIN_INITIAL_PASSWORD "
                  "(force-change on first login)")

# ═════════════════════════════════════════════════════════════════════
#  KPI MASTER + TARGETS + PERFORMANCE
#  Admin manages KPI catalog and per-scope targets. Actuals are computed
#  live off `Lead` — no manual data entry, no double-counting.
# ═════════════════════════════════════════════════════════════════════
def _kpi_actual_for(kpi_key, scope_type, scope_key, period_start, period_end):
    """Compute the live actual for a KPI over (scope, period).

    scope_type ∈ {'company', 'vertical', 'user'} — 'team' treated as
    vertical for now (Phase 2 will add teams). Actuals are pulled from
    `Lead` using the same field semantics as /api/dashboard/summary so
    every screen agrees.
    """
    q = Lead.query.filter(
        Lead.onboarded_date >= period_start,
        Lead.onboarded_date <= period_end,
    )
    if scope_type == 'vertical' and scope_key:
        q = q.filter(Lead.procam_vertical == scope_key)
    elif scope_type == 'user' and scope_key:
        q = q.filter(Lead.assigned_to == scope_key)

    if kpi_key == 'calls_done':
        return q.filter(Lead.phone_call_date.isnot(None)).count()
    if kpi_key == 'profile_sent':
        return q.filter(Lead.intro_mail_date.isnot(None)).count()
    if kpi_key == 'appointments':
        return q.filter(Lead.meeting_date.isnot(None)).count()
    if kpi_key == 'visits':
        return q.filter(Lead.stage.in_(
            ('Visit Done','RFQ Generated','Quoted','Under Negotiation','Won'))).count()
    if kpi_key == 'rfqs_generated':
        return q.filter(Lead.rfq_date.isnot(None)).count()
    if kpi_key == 'new_leads':
        return q.count()
    if kpi_key == 'active_pipeline':
        return q.filter(Lead.stage.in_(STAGES_OPEN)).count()
    if kpi_key == 'opportunities':
        return q.filter(Lead.opp_number.isnot(None)).count()
    if kpi_key == 'won_count':
        return q.filter(Lead.stage == 'Won').count()
    if kpi_key == 'lost_count':
        return q.filter(Lead.stage == 'Lost').count()
    if kpi_key == 'conversion_pct':
        tot = q.count() or 1
        won = q.filter(Lead.stage == 'Won').count()
        return round(100.0 * won / tot, 2)
    if kpi_key == 'rfq_won_pct':
        rfq = q.filter(Lead.rfq_date.isnot(None)).count() or 1
        won = q.filter(Lead.stage == 'Won').count()
        return round(100.0 * won / rfq, 2)
    if kpi_key == 'won_value':
        from app.services.lead_value import value_inr_sql
        # KPI targets for value are set in INR millions.
        return float(db.session.query(
            db.func.coalesce(db.func.sum(value_inr_sql()), 0) / 1000000.0
        ).filter(Lead.stage == 'Won').filter(
            Lead.onboarded_date >= period_start,
            Lead.onboarded_date <= period_end,
        ).scalar() or 0)
    if kpi_key == 'pipeline_value':
        from app.services.lead_value import value_inr_sql
        # KPI targets for value are set in INR millions.
        return float(db.session.query(
            db.func.coalesce(db.func.sum(value_inr_sql()), 0) / 1000000.0
        ).filter(Lead.stage.in_(STAGES_OPEN)).filter(
            Lead.onboarded_date >= period_start,
            Lead.onboarded_date <= period_end,
        ).scalar() or 0)
    if kpi_key == 'followup_compliance':
        due  = q.filter(Lead.followup_date.isnot(None)).count() or 1
        done = q.filter(Lead.stage.in_(STAGES_TERMINAL)).count()
        return round(100.0 * done / due, 2)
    return 0


def _kpi_row_dict(row):
    """Convert a raw DB row (sqlalchemy Row) into JSON-friendly dict."""
    return {k: v for k, v in row._mapping.items()} if hasattr(row, '_mapping') else dict(row)


@app.route('/api/kpi/settings', methods=['GET'])
@require_auth
def api_kpi_settings():
    """Return the KPI Master (catalog)."""
    from sqlalchemy import text as _sql
    rows = db.session.execute(_sql(
        'SELECT kpi_key, name, category, unit, warning_threshold, '
        'success_threshold, default_weightage, is_active FROM kpi_settings '
        'WHERE is_active = TRUE ORDER BY category, name')).fetchall()
    return jsonify([_kpi_row_dict(r) for r in rows])


@app.route('/api/kpi/targets', methods=['GET', 'POST'])
@require_auth
def api_kpi_targets():
    """List (GET) or create/upsert (POST) KPI targets. Admin only."""
    if request.method == 'POST' and not _matrix_can('admin.master'):
        return jsonify({'ok': False, 'error': 'admin only'}), 403
    from sqlalchemy import text as _sql
    if request.method == 'GET':
        rows = db.session.execute(_sql(
            'SELECT id, kpi_key, scope_type, scope_key, period_type, '
            'period_start, period_end, target_value, weightage, notes '
            'FROM kpi_targets ORDER BY period_start DESC, kpi_key')).fetchall()
        return jsonify([{
            **_kpi_row_dict(r),
            'period_start': str(r._mapping['period_start']) if r._mapping['period_start'] else '',
            'period_end':   str(r._mapping['period_end'])   if r._mapping['period_end']   else '',
        } for r in rows])
    d = request.get_json() or {}
    required = ('kpi_key', 'scope_type', 'period_type', 'period_start',
                'period_end', 'target_value')
    for k in required:
        if k not in d or d[k] in (None, ''):
            return jsonify({'ok': False, 'error': f'missing {k}'}), 400
    db.session.execute(_sql(
        'INSERT INTO kpi_targets (kpi_key, scope_type, scope_key, period_type, '
        'period_start, period_end, target_value, weightage, notes, created_by) '
        'VALUES (:k, :st, :sk, :pt, :ps, :pe, :tv, :w, :n, :cb)'
    ), {'k': d['kpi_key'], 'st': d['scope_type'],
        'sk': d.get('scope_key') or '', 'pt': d['period_type'],
        'ps': d['period_start'], 'pe': d['period_end'],
        'tv': d['target_value'], 'w': d.get('weightage') or 10,
        'n': d.get('notes') or '', 'cb': session.get('emp_code') or ''})
    from app.services import audit as _audit
    _audit.record('config.kpi_target_add', 'kpi_target', d['kpi_key'],
                  new={k: d.get(k) for k in (
                      'kpi_key', 'scope_type', 'scope_key', 'period_type',
                      'period_start', 'period_end', 'target_value',
                      'weightage')})
    db.session.commit()
    return jsonify({'ok': True})


@app.route('/api/kpi/performance')
@require_auth
def api_kpi_performance():
    """Target-vs-Actual for every KPI target the current user can see.

    Scoping: admin → all targets. Vertical head → targets whose
    scope_type='vertical' matches their vertical OR scope_type='user' for
    their reports. Individual → own user targets only.
    """
    from sqlalchemy import text as _sql
    rows = db.session.execute(_sql(
        'SELECT id, kpi_key, scope_type, scope_key, period_type, '
        'period_start, period_end, target_value, weightage FROM kpi_targets'
    )).fetchall()

    role = session.get('role')
    my_code = session.get('emp_code') or ''
    me = Employee.query.filter_by(emp_code=my_code).first() if my_code else None
    my_vertical = me.vertical if me else ''
    _, allowed = _scope_for_current_session()

    catalog = {r._mapping['kpi_key']: _kpi_row_dict(r) for r in db.session.execute(_sql(
        'SELECT kpi_key, name, unit, warning_threshold, success_threshold '
        'FROM kpi_settings')).fetchall()}

    out = []
    today = date.today()
    for r in rows:
        m = r._mapping
        # Filter by scope
        if role != 'admin':
            if m['scope_type'] == 'company':      pass  # everyone sees company-wide
            elif m['scope_type'] == 'vertical'  and m['scope_key'] != my_vertical: continue
            elif m['scope_type'] in ('user', 'team') and m['scope_key'] not in allowed: continue
        target = float(m['target_value'] or 0)
        # SQLite returns period_start/end as strings; Postgres as date.
        # Normalise both to date so arithmetic works everywhere.
        def _asdate(x):
            if isinstance(x, date): return x
            try:    return datetime.strptime(str(x), '%Y-%m-%d').date()
            except Exception: return today
        ps = _asdate(m['period_start']); pe = _asdate(m['period_end'])
        actual = _kpi_actual_for(m['kpi_key'], m['scope_type'], m['scope_key'],
                                 ps, pe)
        pct = round(100.0 * actual / target, 1) if target else 0.0
        # Time pace
        span = max(1, (pe - ps).days)
        elapsed = max(0, min(span, (today - ps).days))
        time_pct = round(100.0 * elapsed / span, 1)
        cat = catalog.get(m['kpi_key'], {})
        w = float(cat.get('warning_threshold') or 80)
        s = float(cat.get('success_threshold') or 100)
        status = 'green' if pct >= s else ('amber' if pct >= w else 'red')
        out.append({
            'id': m['id'], 'kpi_key': m['kpi_key'],
            'name': cat.get('name') or m['kpi_key'],
            'unit': cat.get('unit') or 'count',
            'scope_type': m['scope_type'], 'scope_key': m['scope_key'] or '',
            'period_start': str(ps), 'period_end': str(pe),
            'target': target, 'actual': actual, 'achievement_pct': pct,
            'time_elapsed_pct': time_pct, 'status': status,
            'weightage': float(m['weightage'] or 10),
        })
    # Composite score = sum(pct * weightage) / sum(weightage)
    tot_w = sum(x['weightage'] for x in out) or 1
    composite = round(sum(x['achievement_pct'] * x['weightage'] for x in out) / tot_w, 1)
    return jsonify({'rows': out, 'composite_score': composite})


# Every change to a watched record writes an audit event, on every path.
from app.services import audit_listener as _audit_listener  # noqa: E402,F401

# CRM-COCKPIT-02. The two new models are imported here, at boot,
# rather than only inside the services that use them: an unimported
# model is not in `db.metadata`, so `db.create_all()` silently does
# not create its table — and the first save that writes a due-date
# history row answers 500 with "no such table". The migration script
# imports it too; this is for every other way a database gets made.
# `from ... import` and not `import app.models.cockpit02`: the latter
# binds the name `app` in this module and shadows the Flask app
# object, and the next `app.app_context()` fails with "partially
# initialized module".
from app.models import cockpit02 as _cockpit02_models      # noqa: E402,F401

# §4.1 — `leads.last_activity_at`, kept by the session rather than by
# each route. Installed beside the audit listener and for the same
# reason: a rule that depends on every caller remembering is a rule
# that is already wrong somewhere.
from app.services import last_activity as _last_activity  # noqa: E402
_last_activity.install()

with app.app_context():
    init_db()
    try:
        from app.services import config_audit as _config_audit
        _config_audit.record_if_changed(db)
    except Exception as _exc:                          # pragma: no cover
        db.session.rollback()
        app.logger.warning('configuration audit skipped: %s', _exc)



# ═════════════════════════════════════════════════════════════════════
# v2026-08 — MAILBOX / WEBHOOK INGESTION ROUTES
# The webhook is the primary path when EMAIL_INGESTION_MODE=mailbox.
# Existing Azure-API poll pipeline continues untouched otherwise.
# ═════════════════════════════════════════════════════════════════════
from email_ingest import service as _mail_service


@app.route('/api/email/webhook', methods=['POST', 'GET'])
@limiter.limit("120/minute")
def api_email_webhook():
    """Graph subscription callback.

    * validationToken present — Graph's subscription handshake. Echo it
             back verbatim as text/plain, whatever the method.
    * POST — Actual notification. Payload = { value: [ ...notifications ] }.
             Processed inside handle_notification(); status recorded per
             message on the EmailEvent table.
    """
    # 1. Handshake. Graph sends this as a POST with the token in the query
    #    string, not a GET — and it is sent when creating *and* renewing a
    #    subscription. Answering it only on GET meant every create and
    #    renew failed with "did not return the expected validation token",
    #    and the leads mailbox subscription has been dead since 2 Sept.
    #
    #    It is answered before any mode check: this is Graph verifying the
    #    endpoint exists, and refusing it because ingestion happens to be
    #    paused would make the subscription unrecoverable.
    token = (request.args.get('validationToken') or '')[:1024]
    if token:
        from flask import Response
        return Response(token, mimetype='text/plain', status=200)
    if request.method == 'GET':
        return ('', 400)

    # 2. Notification body.
    if not _mail_service.webhook_should_run():
        return jsonify(ok=False, error='mailbox mode not active'), 400
    try:
        from email_ingest.webhook import handle_notification
        stats = handle_notification(request.get_json(silent=True) or {})
        return jsonify(ok=True, stats=stats), 200
    except Exception as e:
        app.logger.exception('email webhook failed')
        return jsonify(ok=False, error='Internal server error'), 500


@app.route('/api/email/subscribe', methods=['POST'])
def api_email_subscribe():
    """Admin-only: create the Graph subscription that ties the mailbox
    to the webhook URL. Called once after CRM_INBOX_EMAIL is configured,
    then whenever a subscription expires (every ~3 days)."""
    if not _matrix_can('admin.email'):
        return jsonify(ok=False, error='admin only'), 403
    try:
        from email_ingest import subscription as _sub
        res = _sub.create()
        from app.services import audit as _audit
        _audit.record('config.email_subscription_create', 'graph_subscription',
                      (res or {}).get('id'), new={'expires': (res or {}).get(
                          'expirationDateTime')}, commit=True)
        return jsonify(ok=True, subscription=res)
    except Exception as e:
        app.logger.exception('Unhandled error in api_email_subscribe')
        return jsonify(ok=False, error='Internal server error'), 500


@app.route('/api/email/subscribe/renew/<sub_id>', methods=['POST'])
def api_email_subscribe_renew(sub_id):
    if not _matrix_can('admin.email'):
        return jsonify(ok=False, error='admin only'), 403
    try:
        from email_ingest import subscription as _sub
        res = _sub.renew(sub_id)
        from app.services import audit as _audit
        _audit.record('config.email_subscription_renew', 'graph_subscription',
                      sub_id, new={'expires': (res or {}).get(
                          'expirationDateTime')}, commit=True)
        return jsonify(ok=True, subscription=res)
    except Exception as e:
        app.logger.exception('Unhandled error in api_email_subscribe_renew')
        return jsonify(ok=False, error='Internal server error'), 500


@app.route('/api/email/subscriptions')
def api_email_subscriptions_list():
    if not _matrix_can('admin.email'):
        return jsonify(ok=False, error='admin only'), 403
    try:
        from email_ingest import subscription as _sub
        return jsonify(ok=True, subscriptions=_sub.list_active(),
                       mode=_mail_service.current_mode(),
                       mailbox=_mail_service.crm_inbox_email())
    except RuntimeError as e:
        # Graph is not configured (missing MS_* env vars).  That is a
        # deployment state, not a crash — say so instead of "Internal
        # server error", which sends admins hunting for a bug.
        app.logger.warning('email subscriptions unavailable: %s', e)
        return jsonify(ok=False, error=str(e), configured=False,
                       mode=_mail_service.current_mode()), 503
    except Exception:
        app.logger.exception('Unhandled error in api_email_subscriptions_list')
        return jsonify(ok=False, error='Internal server error', mode=_mail_service.current_mode()), 500


@app.route('/api/email/inbox')
def api_email_inbox():
    """Admin visibility of every notification received on the mailbox.
    Filter by ?status=lead_created (or skipped / failed / ...)."""
    if not _matrix_can('admin.email'):
        return jsonify(ok=False, error='admin only'), 403
    q = EmailEvent.query
    st = (request.args.get('status') or '').strip().lower()
    if st:
        q = q.filter_by(status=st)
    limit = min(int(request.args.get('limit', 100)), 500)
    rows = q.order_by(EmailEvent.received_at.desc()).limit(limit).all()
    return jsonify(ok=True,
                   mode=_mail_service.current_mode(),
                   mailbox=_mail_service.crm_inbox_email(),
                   count=len(rows),
                   events=[r.to_dict() for r in rows])


@app.route('/api/email/inbox/<int:evt_id>')
def api_email_inbox_detail(evt_id):
    if not _matrix_can('admin.email'):
        return jsonify(ok=False, error='admin only'), 403
    evt = EmailEvent.query.get_or_404(evt_id)
    out = evt.to_dict()
    out['payload_json'] = evt.payload_json
    return jsonify(ok=True, event=out)


@app.route('/api/email/inbox/<int:evt_id>/retry', methods=['POST'])
def api_email_inbox_retry(evt_id):
    """Re-process a specific email.

    Modes:
      * default    — idempotent; skips if a Lead already exists for the
                     message (returns 'already ingested').
      * ?upgrade=1 — if a Lead already exists, RE-RUN parser + AI enricher
                     over the same message and UPDATE the existing Lead's
                     enriched fields (email_extracted_json, procam_vertical,
                     pic, etc.). Safe backfill for leads created before the
                     enricher deploy.
    """
    if not _matrix_can('admin.email'):
        return jsonify(ok=False, error='admin only'), 403
    evt = EmailEvent.query.get_or_404(evt_id)
    if not evt.internet_message_id or not evt.mailbox:
        return jsonify(ok=False, error='cannot retry; no message id / mailbox'), 400

    upgrade = request.args.get('upgrade', '').lower() in ('1', 'true', 'yes')

    try:
        from email_ingest.graph_client import GraphClient
        from email_ingest.webhook import _get_message
        from email_ingest.single_message import process_single_message
        from email_ingest import parser as email_parser
        from email_ingest import enrich as enrich_mod

        graph = GraphClient()
        msg = _get_message(graph, evt.mailbox, evt.internet_message_id)

        if not upgrade:
            result = process_single_message(graph, mailbox=evt.mailbox, msg=msg,
                                            force=True)
            evt.status = ('lead_created' if result['status'] == 'created'
                          else result['status'])
            evt.reason = result.get('reason')
            evt.lead_id = result.get('lead_id') or evt.lead_id
            db.session.commit()
            return jsonify(ok=True, result=result)

        # ── Upgrade path: find the existing lead, re-run enricher, update.
        imid = msg.get('internetMessageId') or msg.get('id')
        lead = (Lead.query.filter_by(email_message_id=imid).first()
                or (Lead.query.get(evt.lead_id) if evt.lead_id else None))
        if lead is None:
            # Nothing to upgrade — fall through to normal creation.
            result = process_single_message(graph, mailbox=evt.mailbox, msg=msg,
                                            force=True)
            evt.status = ('lead_created' if result['status'] == 'created'
                          else result['status'])
            evt.reason = result.get('reason')
            evt.lead_id = result.get('lead_id') or evt.lead_id
            db.session.commit()
            return jsonify(ok=True, result=result, upgraded=False)

        # Re-parse + re-enrich the message from scratch. extract_lead()
        # unwraps the forward itself, so the enricher sees the ORIGINAL
        # customer message rather than the employee's covering note.
        extracted = email_parser.extract_lead(msg)
        if not extracted:
            return jsonify(ok=False, error='parser returned nothing',
                           lead_id=lead.id), 400
        sender_email  = (extracted.get('email') or '').strip().lower()
        sender_domain = sender_email.split('@', 1)[1] if '@' in sender_email else ''
        forwarded_by  = extracted.get('forwarded_by') or msg.get('_forwarded_by')
        kwargs = enrich_mod.build_enriched_lead_kwargs(
            msg, extracted,
            sender_email=sender_email, sender_domain=sender_domain,
            forwarded_by=forwarded_by,
        )
        # Merge into the existing Lead — never blank out fields the user
        # may have already edited by hand. Only overwrite empty fields.
        touched = []
        for k, v in kwargs.items():
            cur = getattr(lead, k, None)
            if v and (not cur or k in ('email_extracted_json', 'opp_notes')):
                setattr(lead, k, v)
                touched.append(k)
        db.session.commit()
        evt.status  = 'lead_created'
        evt.reason  = f'upgraded existing lead {lead.id}'
        evt.lead_id = lead.id
        db.session.commit()
        return jsonify(ok=True, upgraded=True, lead_id=lead.id,
                       fields_touched=touched)
    except Exception as e:
        app.logger.exception('inbox retry failed')
        return jsonify(ok=False, error='Internal server error'), 500


# ═════════════════════════════════════════════════════════════════════
# v2026-08 — Pre-Sales Intelligence Layer (Phase 1)
# Adds Account Master + Assignment history + Activity timeline via the
# presales/ package. See docs/PRE_SALES_INTELLIGENCE_ARCHITECTURE.md.
# ═════════════════════════════════════════════════════════════════════
try:
    from presales import bp as _presales_bp
    from presales import models as _presales_models  # noqa: F401 — register tables
    app.register_blueprint(_presales_bp)
    app.logger.info('Pre-Sales blueprint registered (accounts / activities).')
except Exception as _e:                                              # pragma: no cover
    app.logger.exception('Pre-Sales blueprint failed to register: %s', _e)


# Machine-to-machine endpoints — Microsoft Graph authenticates via clientState,
# not CSRF. Exempt only these.
csrf.exempt(api_email_webhook)

# The TMS integration API, for the same reason: a bearer token from
# another server, no cookie, no browser. Exempted as a blueprint so a
# route added to it later is not silently refused — and it is a
# separate blueprint precisely so this exemption cannot widen to
# anything a person's session can reach.
try:
    from app.integration.routes import bp as _integration_bp
    csrf.exempt(_integration_bp)
    app.logger.info('integration API exempted from CSRF (token auth).')
except Exception as _e:
    app.logger.warning('could not exempt the integration API: %s', _e)


# ═════════════════════════════════════════════════════════════════════
# v2026-09-04 — CRM Foundation blueprints (Phases 2-5).
#   * app/my_work        — role-aware landing page (/my-work).
#   * app/notifications  — in-app bell dropdown + /notifications inbox.
# Register additively; failures are logged but never block boot.
# ═════════════════════════════════════════════════════════════════════
try:
    from app.workbench.routes import bp as workbench_bp
    app.register_blueprint(workbench_bp)
    app.logger.info('CRM Foundation: workbench blueprint registered.')
except Exception as _e:
    app.logger.warning('workbench blueprint failed to load: %s', _e)

try:
    from app.my_work.routes import bp as my_work_bp
    app.register_blueprint(my_work_bp)
    app.logger.info('CRM Foundation: my_work blueprint registered.')
except Exception as _e:
    app.logger.warning('my_work blueprint failed to load: %s', _e)

try:
    from app.notifications.routes import bp as notifications_bp
    app.register_blueprint(notifications_bp)
    app.logger.info('CRM Foundation: notifications blueprint registered.')
except Exception as _e:
    app.logger.warning('notifications blueprint failed to load: %s', _e)


# ═════════════════════════════════════════════════════════════════════
# v2026-09-05 — CRM Phases 6-8 blueprints (RFQ, Quote, Handover).
# ═════════════════════════════════════════════════════════════════════
for _mod_path, _bp_name in [
    ('app.rfq.routes',           'rfq_bp'),
    ('app.quote.routes',         'quote_bp'),
    ('app.handover.routes',      'handover_bp'),
    ('app.competitor.routes',    'competitor_bp'),
    ('app.funnel.routes',        'funnel_bp'),
    ('app.business_card.routes', 'business_card_bp'),
    ('app.help.routes',          'help_bp'),
    ('app.reports_v2.routes',    'reports_v2_bp'),
    ('app.access.routes',        'access_bp'),
    ('app.master_data.routes',   'master_data_bp'),
    ('app.data_mapping.routes',  'data_mapping_bp'),
    ('app.company360.routes',    'company360_bp'),
    ('app.data_quality.routes',  'data_quality_bp'),
    ('app.pic360.routes',        'pic360_bp'),
    ('app.excel_io.routes',      'excel_io_bp'),
    ('app.bulk_admin.routes',    'bulk_admin_bp'),
    ('app.training.routes',      'training_bp'),
    ('app.triage.routes',        'triage_bp'),
    ('app.intake.routes',        'intake_bp'),
    ('app.copilot.routes',       'copilot_bp'),
    ('app.ops.routes',           'ops_bp'),
    # The daily operating system (Workbench is registered above, before
    # my_work, because it owns /my-work).
    ('app.review.routes',        'review_bp'),
    ('app.management.routes',    'management_bp'),
    ('app.directory.routes',     'directory_bp'),
    ('app.hygiene.routes',       'hygiene_bp'),
    ('app.intel.routes',         'intel_bp'),
    ('app.mailops.routes',       'mailops_bp'),
    ('app.restrictions.routes',  'restrictions_bp'),
    # Finishing a task. Until 19 October there was no way to: every
    # task route was a GET, and tasks closed only as a side effect of
    # something else reaching a state. See RELEASE_2026_10_TASKS.md.
    ('app.tasks.routes',         'tasks_bp'),
    # Freight forwarding rates and quoting. Every route answers 404
    # while FEATURE_FF_CRM is off.
    ('app.ff.routes',            'ff_bp'),
    # CRM 2.0: the cockpit, global search and the stage map. Every
    # route answers 404 while FEATURE_CRM2 is off, and nothing on the
    # existing screens changes while it is.
    ('app.crm2.routes',          'crm2_bp'),
    # Account check: the queue of leads with no confirmed customer.
    # Every route answers 404 while FEATURE_ACCOUNT_FIRST is off.
    ('app.account_check.routes', 'account_check_bp'),
    # The 12-step RFQ chain. Every route answers 404 while
    # FEATURE_RFQ_CHAIN is off.
    ('app.rfq_chain.routes',     'rfq_chain_bp'),
    # One lead record and the pre-RFQ funnel. 404 while
    # FEATURE_LEAD_JOURNEY / FEATURE_PRE_RFQ_FUNNEL are off.
    ('app.journey.routes',       'journey_bp'),
    # The RFQ reports. 404 while FEATURE_RFQ_REPORTS is off.
    ('app.rfq_reports.routes',   'rfq_reports_bp'),
    # Admin -> CRM rules: what the pilot still needs. Read-only,
    # and not behind a feature flag: a readiness check that is
    # itself switched off tells nobody anything.
    ('app.admin_rules.routes',   'admin_rules_bp'),
    # Delete – not relevant, and the Admin bin that makes every one
    # of them reversible. 404 while FEATURE_JUNK_DELETE is off.
    ('app.junk.routes',          'junk_bp'),
    # The account, reachable from the lead sheet: link it, create it,
    # or correct who owns it. 404 while FEATURE_LEAD_ACCOUNT is off.
    ('app.lead_account.routes',  'lead_account_bp'),
    ('app.account_merge.routes', 'account_merge_bp'),
    # The lead screen and the two-step new lead. 404 while
    # FEATURE_LEAD_POPUP_V2 is off, and templates/app.html is
    # untouched, so everybody else has yesterday's screen.
    ('app.lead_v2.routes',      'lead_v2_bp'),
    # The TMS integration API. Exempted from CSRF below, because it is
    # authenticated by a bearer token rather than by a session cookie —
    # a CSRF token is a defence against a browser being used as a
    # confused deputy, and there is no browser here.
    ('app.integration.routes',   'integration_bp'),
    # CRM-COCKPIT-02 §2 — the quote submission due date: setting it,
    # confirming the one the CRM read, extending it with a reason,
    # taking the date a later mail proposed, and recording Bid / Not
    # bid when a deadline passed. Not behind a feature switch (§0.1):
    # live for everybody the moment it is deployed.
    ('app.quote_due.routes',     'quote_due_bp'),
    # §5 — what the CRM fills in and the person confirms: the fields
    # read off the mail, the one-tap call log, and the accounts whose
    # industry, state or city is blank.
    ('app.minimum_entry.routes', 'minimum_entry_bp'),
    # PROCAM-DECISIONS-02NOV Module 1 — the Procam Standard T&C, the
    # vertical annexures, the client's or tender's own T&C uploaded
    # against a quote, and the special conditions that override a
    # standard clause. Not behind a feature switch.
    ('app.quote_terms.routes',   'quote_terms_bp'),
    # Module 3 — the monthly RFQ target per salesperson per vertical,
    # pre-filled from the last four months and editable on one screen
    # with its history kept.
    ('app.rfq_targets.routes',   'rfq_targets_bp'),
    # CRM-USER-ISSUES-02NOV §1 — archiving one lead, with a reason,
    # and putting it back. The columns and the writer already existed;
    # this is the door onto them. Not behind a feature switch: the
    # issue reported is that there is no way in at all.
    ('app.lead_archive.routes',  'lead_archive_bp'),
    # CRM-FINAL-CLOSEOUT-01 §5 §6 §7 — the three things the lead
    # screen could not say: when each milestone happened and how we
    # know, who is on the lead and by what right, and the quotation
    # that was made in Excel. Not behind a feature switch: all three
    # are reported absences.
    ('app.lead_facts.routes',    'lead_facts_bp'),
    # CRM-WA-01 §5 — why a named colleague cannot sign in. Read-only,
    # admin only. The reset itself already exists on the employee
    # screen; what was missing was being told which of the five
    # conditions the sign-in tripped.
    ('app.signin_admin.routes',  'signin_admin_bp'),
    # CRM-WA-01 §2 — the possible-duplicate warning at creation, the
    # admin lead-merge screen, and the reversal. Separate from
    # /admin/account-duplicates: one customer with two account rows
    # and one enquiry entered twice are different problems.
    ('app.lead_dupes.routes',    'lead_dupes_bp'),
    ('app.account_link.routes',  'account_link_bp'),
    # CRM-SEARCH-SCAN-01 Part 1 — find a person by name, company,
    # country, location, vertical or industry, across the contacts
    # AND the lead PICs, which is where this book's contact data
    # actually is.
    ('app.contact_search.routes', 'contact_search_bp'),
    ('app.pending_xlsx.routes',  'pending_xlsx_bp'),
    # CRM-RSA-01 — the rate-sourcing vendor master. /vendors was a 404;
    # the Rate Sourcing Agent reads this register to suggest whom to ask
    # and to send one mail per vendor.
    ('app.vendors.routes',       'vendors_bp'),
]:
    try:
        _mod = __import__(_mod_path, fromlist=['bp'])
        app.register_blueprint(_mod.bp)
        app.logger.info('CRM blueprint: %s registered.', _mod_path)
    except Exception as _e:
        app.logger.warning('%s failed to load: %s', _mod_path, _e)


def _per_user_key():
    """Limit by the signed-in person, not the office's shared IP."""
    return session.get('emp_code') or get_remote_address()


# Each Copilot question scores up to thousands of passages; one script in
# a loop could keep every worker busy. Blueprint views are wrapped here,
# where the limiter lives, rather than in the blueprint module.
for _endpoint, _limit in (('copilot.api_ask', '40/minute;600/hour'),
                          ('copilot.api_ask_stream', '40/minute;600/hour'),
                          ('api_notes_search', '60/minute')):
    if _endpoint in app.view_functions:
        app.view_functions[_endpoint] = limiter.limit(
            _limit, key_func=_per_user_key)(app.view_functions[_endpoint])


# ═════════════════════════════════════════════════════════════════════
# v2026-09-07 — Phase 14 PWA routes (service worker + offline page).
# The SW must be served at the same scope it needs to control.  When
# URL_PREFIX is set (e.g. `/CRM`), the ProxyFix + force_script_name
# combo already rewrites `/sw.js` to `/CRM/sw.js`, so registering the
# route bare here is correct in both bare and prefixed deployments.
# ═════════════════════════════════════════════════════════════════════
@app.route('/sw.js')
def _pwa_service_worker():
    from flask import send_from_directory
    resp = send_from_directory(app.static_folder or 'static', 'sw.js',
                               mimetype='application/javascript')
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp


@app.route('/offline')
def _pwa_offline():
    return render_template('offline.html')


if __name__ == '__main__':
    app.run(debug=os.environ.get('DEBUG','false').lower()=='true',
            host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))