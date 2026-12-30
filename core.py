"""The Flask app object plus request-lifecycle glue shared by every route module.

Owns app creation/config, the connection teardown, the auth decorators, and the
template context processor. Imports only constants + db, so route modules can
`from core import app, login_required, ...` without an import cycle (core never
imports routes or app.py).
"""
import logging
import os
import re
import uuid
from functools import wraps

from flask import Flask, abort, flash, g, get_flashed_messages, has_request_context, jsonify, redirect, request, session, url_for
from markupsafe import Markup, escape
from werkzeug.routing import IntegerConverter

from datetime import datetime, timedelta

from constants import PERMISSIONS
from db import get_db, project_role_of
from security import csrf_token, init_security

DEV_SECRET = "dev-secret-change-me"


class _RequestIdFilter(logging.Filter):
    """Every log line names the request it belongs to ("-" outside one)."""
    def filter(self, record):
        record.request_id = request_id() if has_request_context() else "-"
        return True


def configure_logging():
    """Python logging, once per process (the web app on import, the scheduler
    through it): to stderr, at LOG_LEVEL (default INFO), each line with the
    request id. Before the app exists, so Flask adds no handler of its own."""
    root = logging.getLogger()
    if any(isinstance(f, _RequestIdFilter) for h in root.handlers for f in h.filters):
        return
    handler = logging.StreamHandler()
    handler.addFilter(_RequestIdFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s"))
    root.addHandler(handler)
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    root.setLevel(level if level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL") else "INFO")


configure_logging()
app = Flask(__name__)

MAX_ID = 2 ** 63 - 1   # SQLite's largest integer


class _BoundedInt(IntegerConverter):
    """<int:…> in every route, capped at MAX_ID: a longer number in a URL is
    a 404, not an OverflowError deep in a query."""
    def __init__(self, map, *args, **kwargs):
        kwargs.setdefault("max", MAX_ID)
        super().__init__(map, *args, **kwargs)


app.url_map.converters["int"] = _BoundedInt


def _local_secret_key():
    """Dev and UAT (no SECRET_KEY in the environment): a random key kept in
    DATA_DIR/secret_key (0600, never in git), so it is stable for that data
    directory but not the public DEV_SECRET. Production sets SECRET_KEY."""
    import secrets
    import time
    from db import DATA_DIR
    path = os.path.join(DATA_DIR, "secret_key")

    def saved():
        try:
            with open(path) as f:
                return k if len(k := f.read().strip()) >= 32 else None
        except OSError:
            return None

    if key := saved():
        return key
    key = secrets.token_hex(32)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        try:
            # O_EXCL, never O_TRUNC: two first boots at once (the dev reloader, the
            # scheduler) must end up with one key, not each overwrite the other's
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            for _ in range(20):   # the other process is still writing it: use theirs
                time.sleep(0.05)
                if theirs := saved():
                    return theirs
            fd = os.open(path, os.O_WRONLY | os.O_TRUNC)   # a short file nobody fills (an earlier crash): replace it
        with os.fdopen(fd, "w") as f:
            f.write(key)
    except OSError:
        pass   # read-only data dir: a per-run key (sessions end on restart)
    return key


app.secret_key = os.environ.get("SECRET_KEY") or _local_secret_key()
# wsgi.py refuses to boot on this flag — production must supply a real
# SECRET_KEY, not fall back to the per-data-dir key above.
app.config["USING_DEV_SECRET"] = os.environ.get("SECRET_KEY", "") in ("", DEV_SECRET)
# Values sealed with the old public key (UAT before 15 Oct 2026) still open
if app.config["USING_DEV_SECRET"]:
    app.config["LEGACY_SECRET_KEY"] = DEV_SECRET
# Rotating SECRET_KEY (review A11): the old keys, comma-separated, keep signed-in
# sessions and sealed values (services/sealed.py, sealed again at boot) working.
app.config["SECRET_KEY_FALLBACKS"] = [k.strip() for k in os.environ.get("SECRET_KEY_FALLBACKS", "").split(",") if k.strip()]

# cookie hardening + CSRF + security response headers (see security.py)
init_security(app)


@app.before_request
def _idle_lifetime_from_policy():
    """The idle cap is admin policy; the signed cookie's max age follows it."""
    if request.endpoint in ("static", "spa_assets", "favicon"):
        return
    from policies import policy
    app.permanent_session_lifetime = timedelta(minutes=policy("session_idle_minutes"))


@app.template_filter("localdt")
def localdt(value, mode="datetime"):
    """Render a stored UTC timestamp as a <time> the browser localises.

    Everything in the database is `datetime.utcnow().isoformat()` — no zone
    marker — so the raw string reads as someone else's clock. The element
    carries a proper UTC `datetime` attribute for the script in base.html to
    rewrite; with JS off the original UTC text still shows, so nothing is lost.
    """
    if not value:
        return "—"
    iso = value if value.endswith("Z") else f"{value}Z"
    fallback = value[:10] if mode == "date" else value[:16].replace("T", " ")
    return Markup(
        f'<time class="localdt" data-mode="{mode}" datetime="{escape(iso)}" '
        f'title="{escape(fallback)} UTC">{escape(fallback)}</time>'
    )


def public_base():
    """Where links into Odin point: the public address in Settings › General.
    Never the Host header of whoever made the request (a forged Host would put
    an attacker's domain into a sign-in or reset link, P3-1). Blank (dev, UAT,
    bound to 127.0.0.1): this server's own loopback address and the port it
    really listens on, which Settings warns about."""
    from policies import policy
    if base := policy("public_url"):
        return base
    port = request.environ.get("SERVER_PORT", "80") if has_request_context() else "80"
    return "http://localhost" + (f":{port}" if port.isdigit() and port != "80" else "")


def external_url(endpoint, **values):
    """An absolute link for email, Teams, guest links and Microsoft's redirect."""
    return f"{public_base()}{url_for(endpoint, **values)}"


def undo_note():
    """The "(5 min window)" that follows an Undo button, from policy."""
    from policies import policy
    return f"({policy('undo_minutes')} min window)"


def offer_undo(endpoint, **values):
    """Offer an Undo on this reply: json_for_fetch hands the address to the
    React page, which POSTs there (CSRF-protected, never a GET a cross-site
    <img> could trigger)."""
    g.undo_url = url_for(endpoint, **values)


ERROR_COPY = {
    400: ("Bad request", "Odin could not read that request. Reload the page and try again."),
    401: ("Sign in needed", "Sign in, or send a valid API token, and try again."),
    403: ("No access", "Your account doesn't have permission for that."),
    404: ("Page not found", "The link may be old, or the item was deleted."),
    405: ("Not allowed here", "That address doesn't take this kind of request."),
    409: ("Conflict", "Someone changed this at the same moment. Reload and try again."),
    413: ("File too large", "Uploads are limited to {mb} MB per file."),
    422: ("Could not use that", "Odin could not use what was sent. Check it and try again."),
    429: ("Too many requests", "Slow down a little and try again in a minute."),
    500: ("Something went wrong", "The error has been logged. Try again, or tell an admin if it persists."),
}


def wants_json():
    """A fetch caller (the React pages, the API) rather than a browser page."""
    return request.path.startswith("/api/") or request.is_json or "application/json" in request.headers.get("Accept", "")


def _error_page(error):
    from flask import render_template
    code = getattr(error, "code", 500)
    title, hint = ERROR_COPY.get(code, ERROR_COPY[500])
    if code == 413:
        try:
            from policies import policy
            mb = policy("upload_max_mb")
        except Exception:   # the error page renders whatever else is broken
            from security import UPLOAD_CEILING_MB as mb
        hint = hint.format(mb=mb)
    # abort(400, description="…") carries words for the person; werkzeug's stock text does not
    said = getattr(error, "description", None)
    if code < 500 and said and said != type(error).description:
        hint = said
    if code >= 500:   # the reference ties the person's report to the logged traceback (advice A7)
        hint = f"{hint} Reference: {request_id()}."
    if wants_json():
        body = {"error": hint}
        if code >= 500:
            body["ref"] = request_id()
        if g.get("csrf_failed"):
            body["csrf"] = csrf_token()   # the page retries once with the token this session holds
        return jsonify(body), code
    return render_template("error.html", code=code, title=title, hint=hint), code


for _code in ERROR_COPY:
    app.register_error_handler(_code, _error_page)


_GIVEN_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")


def request_id():
    """This request's id (g.request_id): the caller's X-Request-Id when it
    looks like one (a proxy's), else a new one. Made on first use (a log
    line, an error page or the reply's header), so every request has one."""
    if "request_id" not in g:
        given = request.headers.get("X-Request-Id", "")
        g.request_id = given if _GIVEN_ID.fullmatch(given) else uuid.uuid4().hex[:16]
    return g.request_id


@app.before_request
def _record_request_start():
    import time
    g._req_start = time.monotonic()


@app.after_request
def _echo_request_id(response):
    response.headers["X-Request-Id"] = request_id()   # the access log and the person's report quote it
    if request.endpoint not in ("static", "spa_asset", "healthz"):
        import time
        started = g.get("_req_start")
        ms = round((time.monotonic() - started) * 1000, 1) if started is not None else -1
        route = request.url_rule.rule if request.url_rule else request.path
        from gunicorn_logger import redact
        user = session.get("user_id") if has_request_context() else None
        logging.getLogger("odin.access").info(
            "%s %s status=%s ms=%s user=%s",
            request.method,
            redact(route),
            response.status_code,
            ms,
            user if user is not None else "-",
        )
    return response


def json_body():
    """The request's JSON object: {} when there is none, a 400 when it is a
    list, string or number (every caller goes on to .get() from it)."""
    body = request.get_json(silent=True)
    if body is None:
        return {}
    if not isinstance(body, dict):
        abort(400, description="Send a JSON object")
    return body


def as_id(value):
    """A database id from a form field, query string or JSON value: a whole
    number 1..MAX_ID (ASCII digits only, never a bool or a float), else None."""
    if isinstance(value, str):
        value = value.strip()
        if not (value.isascii() and value.isdigit()):
            return None
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 < value <= MAX_ID else None


def as_bool(value):
    """A yes/no from a form field or JSON value: True for true, "1" or "true",
    False for false, "0" or "false", None for anything else (a number, a list)."""
    if isinstance(value, bool):
        return value
    return {"1": True, "true": True, "0": False, "false": False}.get(value) if isinstance(value, str) else None


def text_field(value, limit, label, multiline=False):
    """A text value from a form or JSON body, stripped. Raises ValueError with
    the words to show for a non-string (a list or number is refused, never
    stored as its Python spelling), more than `limit` characters, or a NUL.
    A single-line field turns line breaks into one space: a title saved with
    one before the check existed comes back with the whole item on an edit."""
    import re
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{label}: send text")
    value = value.strip()
    if not multiline:
        value = re.sub(r"\s*[\r\n]+\s*", " ", value)
    if len(value) > limit:
        raise ValueError(f"{label}: at most {limit} characters")
    if "\x00" in value:
        raise ValueError(f"{label}: plain text")
    return value


def parse_date(value):
    """'YYYY-MM-DD' for a date in that form (surrounding spaces ignored), None
    for empty; raises ValueError (the words to show after a label) for any
    other form or a year outside 2000-2100. Every stored date goes through
    here, so the pages that do arithmetic on dates can trust them."""
    import re
    from datetime import date
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("a date like 2026-10-31")
    value = value.strip()
    if not value:
        return None
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("a date like 2026-10-31")
    try:
        d = date.fromisoformat(value)
    except ValueError:
        raise ValueError("a real calendar date, like 2026-10-31") from None
    if not 2000 <= d.year <= 2100:
        raise ValueError("a date between 2000 and 2100")
    return d.isoformat()


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


# Endpoints a user may still reach while a password change is pending.
# The React Account page reads /api/account and the header's bell reads
# /api/notifications: without them the forced-change screen never loads.
PASSWORD_CHANGE_ALLOWED = {"account", "account_email", "logout", "static", "api_account", "api_notifications", "api_logout", "api_activity"}
# Two-step sign-in required but not set up yet: the account page and its setup only.
MFA_SETUP_ALLOWED = PASSWORD_CHANGE_ALLOWED | {"api_two_step", "api_two_step_setup", "api_two_step_confirm"}


def _auth_gate():
    """Shared front half of every auth decorator: not logged in → login page;
    logged in with a forced password change pending → account page. Returns
    the redirect to send, or None to let the view run."""
    if "user_id" not in session:
        return _turned_away("Sign in to carry on", url_for("login", next=request.path), signed_out=True)
    if not _session_still_valid():
        session.clear()
        return _turned_away("Your session has ended — please sign in again", url_for("login", next=request.path), signed_out=True)
    if session.get("must_change_password") and request.endpoint not in PASSWORD_CHANGE_ALLOWED:
        return _turned_away("Set a new password before continuing", url_for("account"))
    if session.get("must_enroll_mfa") and request.endpoint not in MFA_SETUP_ALLOWED:
        return _turned_away("Set up two-step sign-in before continuing", url_for("account"))
    return None


def _turned_away(message, to, signed_out=False):
    """A page load is redirected (with the reason flashed); a fetch from the
    React app gets JSON it can act on. Following a redirect, fetch would
    read the sign-in page as a 200 and a lost save as a success."""
    if request.path.startswith("/api/") or request.headers.get("Accept") == "application/json":
        reply = jsonify(error=message, signed_out=signed_out)
        reply.status_code = 401 if signed_out else 403
        if signed_out:
            reply.headers["X-Odin-Signed-Out"] = "1"   # the client reads it after the body is gone
        return reply
    if message != "Sign in to carry on":   # a plain visit to the sign-in page needs no banner
        flash(message)
    return redirect(to)


def _session_still_valid():
    """Absolute lifetime, plus a per-user epoch so deactivating an account or
    resetting its password ends every live session it has, not just the next
    login. One indexed primary-key lookup per request."""
    login_at = session.get("login_at")
    from policies import policy
    if not login_at or datetime.fromisoformat(login_at) < datetime.utcnow() - timedelta(hours=policy("session_max_hours")):
        return False
    row = get_db().execute(
        "SELECT active, session_epoch FROM users WHERE id = ?", (session["user_id"],)
    ).fetchone()
    if not (bool(row) and bool(row["active"]) and row["session_epoch"] == session.get("epoch", 0)):
        return False
    # signed out: this session (and any copy of its cookie) is over
    return not get_db().execute("SELECT 1 FROM revoked_sessions WHERE user_id = ? AND login_at = ?", (session["user_id"], login_at)).fetchone()


def end_session():
    """Sign out: record this session as ended, so a copied cookie stops working
    too, then clear it. Other sessions of the same person are untouched."""
    from services.audit import audit_log
    if "user_id" in session:
        audit_log("logout", "user", session["user_id"], session.get("user_name"))
        if session.get("login_at"):
            db = get_db()
            now = datetime.utcnow()
            db.execute("INSERT OR IGNORE INTO revoked_sessions (user_id, login_at, revoked_at) VALUES (?, ?, ?)",
                       (session["user_id"], session["login_at"], now.isoformat()))
            db.execute("DELETE FROM revoked_sessions WHERE revoked_at < ?", ((now - timedelta(days=8)).isoformat(),))   # past any session's life
            db.commit()
    session.clear()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        gate = _auth_gate()
        if gate:
            return gate
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        gate = _auth_gate()
        if gate:
            return gate
        if session.get("role") != "Admin":
            abort(403, description="Only an Admin can do that. Ask an Admin to do it for you.")
        return view(*args, **kwargs)

    return wrapped


def is_staff():
    """The signed-in account is our own staff, not a partner or customer."""
    return session.get("kind") != "external"


def staff_required(view):
    """Staff only: an outside account gets 403. Put it under permission_required
    (or login_required), so that check runs first."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not is_staff():
            abort(403, description="This part of Odin is for Protect24x7 staff accounts.")
        return view(*args, **kwargs)

    return wrapped


def role_has_permission(role, permission):
    """Read once per request (g.role_permissions): a page that asks per row,
    as the Flow does for each rollout, ran one query per row (review P3-25)."""
    if "role_permissions" not in g:
        g.role_permissions = {(r["permission"], r["role"]) for r in get_db().execute(
            "SELECT permission, role FROM role_permissions WHERE allowed = 1")}
    return (permission, role) in g.role_permissions


def permission_required(permission):
    """Check if user has a specific permission."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            gate = _auth_gate()
            if gate:
                return gate
            if permission not in PERMISSIONS:
                abort(500)
            user_role = session.get("role", "Viewer")
            if not role_has_permission(user_role, permission):   # the why: which right, so the admin knows what to grant
                abort(403, description=f"Your role ({user_role}) cannot {permission.replace('_', ' ')}. Ask an admin if you need to.")
            return view(*args, **kwargs)
        return wrapped
    return decorator


@app.after_request
def json_for_fetch(response):
    """The React pages post to the same form routes the Jinja pages do. A
    form route answers with a flash and a redirect; when the caller asked
    for JSON, hand back the flashes as JSON instead so the page can show
    them and refetch. The login redirect is left alone so the client sees
    it for what it is. Nothing about the route changes: same permission,
    same audit row, same validation."""
    if (request.method == "POST" and request.headers.get("Accept") == "application/json"
            and 300 <= response.status_code < 400
            # the auth gate's redirect (always ?next=) stays a redirect, so the
            # client can tell "signed out"; a route that finishes on the
            # sign-in page (a password reset) is an ordinary reply
            and "/login?next=" not in (response.headers.get("Location") or "")):
        messages, errors = [], []
        for category, m in get_flashed_messages(with_categories=True):
            messages.append(str(m))
            if category == "error":
                errors.append(messages[-1])
        if errors:   # a refused form (flash(…, "error")): the page shows it as a failure, not a success
            refused = jsonify(ok=False, error=errors[0], messages=messages)
            refused.status_code = 400   # an after_request hook returns a response, not a (body, code) tuple
            return refused
        return jsonify(ok=True, messages=messages, undo=g.get("undo_url"), location=response.headers.get("Location"))
    return response


def sees_po(project_id):
    """The client's PO is ours and the customer's: staff, and the project's
    Customer contact. Partners and contractors never see it."""
    return session.get("kind") != "external" or project_role_of(project_id, session["user_id"]) == "Customer"


def like_any(text):
    """A LIKE pattern that finds `text` anywhere, with % and _ matching
    themselves (the SQL says ESCAPE '\\')."""
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def project_allows(project_id, action):
    """May this session do `action` on this project? Global permission first,
    then the project role (Admins skip the role check). One function for the
    routes, the API flags and the templates."""
    from constants import PROJECT_ACTIONS
    permission, roles = PROJECT_ACTIONS[action]
    role = session.get("role", "Viewer")
    if not role_has_permission(role, permission):
        return False
    return role == "Admin" or project_role_of(project_id, session["user_id"]) in roles


def project_role_required(action):
    """Stacks under permission_required on project-scoped mutations."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            gate = _auth_gate()
            if gate:
                return gate
            if not project_allows(kwargs["project_id"], action):
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


def project_scope():
    """SQL that narrows any `projects p` query to what this session may see:
    nothing extra for staff, only participated projects for an external
    account. Every list/export/board query appends it; load_project applies
    the same rule for single rows."""
    if session.get("kind") != "external":
        return "", []
    return " AND p.id IN (SELECT project_id FROM project_participants WHERE user_id = ?)", [session["user_id"]]


def nav_counts():
    """Badges on the nav bar — the same three numbers whether Jinja or React
    draws the bar."""
    if not session.get("user_id"):
        return {"active_alert_count": 0, "my_open_task_count": 0, "unread_notifications": 0, "projects_nav_url": url_for("projects_list")}
    db = get_db()
    scope_sql, scope_params = project_scope()
    from db import PROJECT_OPEN_SQL
    from services.notifications import visible_clause
    _bell = visible_clause(session.get("user_id"), session.get("kind"))
    return {
        # alerts are internal (the alert list is staff only): an outsider's badge stays empty;
        # staff count the same rows as the Alerts page and My work: live, open projects only
        "active_alert_count": 0 if session.get("kind") == "external" else db.execute(
            f"SELECT COUNT(*) AS count FROM alerts a JOIN projects p ON p.id = a.project_id WHERE a.resolved = 0 AND p.deleted_at IS NULL AND {PROJECT_OPEN_SQL}{scope_sql}",
            scope_params,
        ).fetchone()["count"],
        "unread_notifications": db.execute(
            "SELECT COUNT(*) FROM notifications n WHERE n.user_id = ? AND n.read_at IS NULL" + _bell[0], (session.get("user_id"), *_bell[1])
        ).fetchone()[0],
        "my_open_task_count": db.execute(
            "SELECT COUNT(*) AS count FROM tasks t JOIN projects p ON p.id = t.project_id "
            f"WHERE t.assignee_id = ? AND t.done = 0 AND p.deleted_at IS NULL AND {PROJECT_OPEN_SQL}{scope_sql}",
            (session.get("user_id"), *scope_params),
        ).fetchone()["count"],
        # Nav link back into the project list restores the last filter/sort the
        # user had applied, rather than dumping them on an unfiltered list.
        "projects_nav_url": url_for("projects_list", **session.get("projects_query", {})),
    }


@app.context_processor
def inject_globals():
    # the error page offers "Back to the flow" to someone signed in
    return {"current_user": session.get("user_name")}
