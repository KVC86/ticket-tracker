#!/usr/bin/env python3
"""
Repair Ticket Station
=====================
A simple ticket tracking system to record, track, and manage daily computer
repair, troubleshooting, maintenance, and PC-building projects from start to
completion.

Zero-install: uses only the Python standard library (http.server + sqlite3).

Run:
    python app.py                # serves on http://127.0.0.1:8000
    python app.py 9000           # serve on a different port

To reach it from phones/laptops on the same network (Wi-Fi or Ethernet),
bind every interface instead of loopback:

    TICKET_HOST=0.0.0.0 python app.py       # macOS/Linux
    set TICKET_HOST=0.0.0.0 && python app.py    # Windows cmd
    $env:TICKET_HOST="0.0.0.0"; python app.py   # PowerShell

The startup banner then prints the URLs other devices should open. Traffic is
plain HTTP, so only do this on a network you trust. The default stays
127.0.0.1 so a reverse-proxied deployment is never exposed directly.

The SQLite database (tickets.db) is created automatically next to this file.
"""

import hmac
import html
import http.server
import os
import secrets
import socket
import socketserver
import sqlite3
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "tickets.db"
CSS_PATH = BASE_DIR / "assets" / "style.css"

# --- Roles / authentication -------------------------------------------------
# Everyone can VIEW tickets (read-only). Creating, editing, deleting, and
# changing status require signing in as admin with this password.
# Change it here, or override with the TICKET_ADMIN_PASSWORD environment
# variable (recommended):  set TICKET_ADMIN_PASSWORD=your-secret
ADMIN_PASSWORD = os.environ.get("TICKET_ADMIN_PASSWORD", "admin")
COOKIE_NAME = "ticket_session"
_SESSIONS = set()  # active admin session tokens (in memory; cleared on restart)

CATEGORIES = ["Repair", "Troubleshooting", "Maintenance", "PC Build"]
PRIORITIES = ["Low", "Medium", "High", "Urgent"]
STATUSES = ["Open", "In Progress", "Awaiting Parts", "Completed", "Cancelled"]

# Ordering weights so active/urgent work floats to the top of the log.
STATUS_ORDER = {s: i for i, s in enumerate(STATUSES)}
PRIORITY_ORDER = {p: i for i, p in enumerate(reversed(PRIORITIES))}


# --------------------------------------------------------------------------- #
#  Database
# --------------------------------------------------------------------------- #
def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tickets (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_no   TEXT NOT NULL UNIQUE,
                client_name TEXT NOT NULL,
                contact     TEXT,
                device      TEXT,
                category    TEXT NOT NULL DEFAULT 'Repair',
                priority    TEXT NOT NULL DEFAULT 'Medium',
                status      TEXT NOT NULL DEFAULT 'Open',
                description TEXT,
                diagnosis   TEXT,
                resolution  TEXT,
                cost        REAL,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
            """
        )


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def next_ticket_no(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT ticket_no FROM tickets ORDER BY id DESC LIMIT 1").fetchone()
    n = 0
    if row:
        digits = "".join(ch for ch in row["ticket_no"] if ch.isdigit())
        if digits:
            n = int(digits)
    return f"TKT-{n + 1:04d}"


def get_tickets(filters: dict) -> list:
    sql = "SELECT * FROM tickets WHERE 1=1"
    params = []
    if filters.get("status"):
        sql += " AND status = ?"
        params.append(filters["status"])
    if filters.get("category"):
        sql += " AND category = ?"
        params.append(filters["category"])
    if filters.get("q"):
        sql += " AND (client_name LIKE ? OR device LIKE ? OR ticket_no LIKE ? OR description LIKE ?)"
        like = f"%{filters['q']}%"
        params += [like, like, like, like]
    with connect() as conn:
        rows = list(conn.execute(sql, params).fetchall())
    # Stable sort, least-significant key first: newest within each
    # status/priority bucket, buckets ordered by status then priority.
    rows.sort(key=lambda r: r["created_at"], reverse=True)
    rows.sort(key=lambda r: (STATUS_ORDER.get(r["status"], 99),
                             PRIORITY_ORDER.get(r["priority"], 99)))
    return rows


def get_ticket(ticket_id: int):
    with connect() as conn:
        return conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()


def create_ticket(d: dict) -> int:
    ts = now_str()
    with connect() as conn:
        no = next_ticket_no(conn)
        cur = conn.execute(
            """INSERT INTO tickets
               (ticket_no, client_name, contact, device, category, priority,
                status, description, diagnosis, resolution, cost, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (no, d["client_name"], d["contact"], d["device"], d["category"],
             d["priority"], d["status"], d["description"], d["diagnosis"],
             d["resolution"], d["cost"], ts, ts),
        )
        return cur.lastrowid


def update_ticket(ticket_id: int, d: dict) -> None:
    with connect() as conn:
        conn.execute(
            """UPDATE tickets SET
                 client_name=?, contact=?, device=?, category=?, priority=?,
                 status=?, description=?, diagnosis=?, resolution=?, cost=?, updated_at=?
               WHERE id=?""",
            (d["client_name"], d["contact"], d["device"], d["category"], d["priority"],
             d["status"], d["description"], d["diagnosis"], d["resolution"], d["cost"],
             now_str(), ticket_id),
        )


def set_status(ticket_id: int, status: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE tickets SET status=?, updated_at=? WHERE id=?",
                     (status, now_str(), ticket_id))


def delete_ticket(ticket_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM tickets WHERE id=?", (ticket_id,))


def stats() -> dict:
    with connect() as conn:
        rows = conn.execute("SELECT status, COUNT(*) c FROM tickets GROUP BY status").fetchall()
        by = {r["status"]: r["c"] for r in rows}
        today = datetime.now().strftime("%Y-%m-%d")
        done_today = conn.execute(
            "SELECT COUNT(*) FROM tickets WHERE status='Completed' AND substr(updated_at,1,10)=?",
            (today,),
        ).fetchone()[0]
    return {
        "total": sum(by.values()),
        "open": by.get("Open", 0),
        "in_progress": by.get("In Progress", 0) + by.get("Awaiting Parts", 0),
        "completed": by.get("Completed", 0),
        "completed_today": done_today,
    }


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #
def e(s) -> str:
    return html.escape("" if s is None else str(s), quote=True)


def slug(s: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in str(s).lower()).strip("-")


def fmt_date(s: str, with_time: bool = False) -> str:
    if not s:
        return "—"
    try:
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return e(s)
    # Built without %-d/%-I so it works on Windows too.
    date_part = f"{dt:%b} {dt.day}, {dt.year}"
    if not with_time:
        return date_part
    hour = dt.hour % 12 or 12
    return f"{date_part} {hour}:{dt:%M} {dt:%p}"


def fmt_cost(c) -> str:
    if c is None or c == "":
        return "—"
    try:
        return "₱" + f"{float(c):,.2f}"
    except (TypeError, ValueError):
        return e(c)


def read_ticket_form(fields: dict):
    """Pull, trim and validate ticket fields from a parsed POST body."""
    keys = ["client_name", "contact", "device", "category", "priority",
            "status", "description", "diagnosis", "resolution", "cost"]
    d = {k: (fields.get(k, [""])[0]).strip() for k in keys}

    errors = []
    if not d["client_name"]:
        errors.append("Client name is required.")
    if d["category"] not in CATEGORIES:
        errors.append("Please choose a valid category.")
    if d["priority"] not in PRIORITIES:
        errors.append("Please choose a valid priority.")
    if d["status"] not in STATUSES:
        errors.append("Please choose a valid status.")
    if d["cost"]:
        try:
            float(d["cost"])
        except ValueError:
            errors.append("Cost must be a number (e.g. 2500.00).")
    # Normalise cost to float or None for storage.
    d["cost"] = float(d["cost"]) if (d["cost"] and not errors) else (d["cost"] or None)
    return d, errors


# --------------------------------------------------------------------------- #
#  Authentication (viewer vs. admin)
# --------------------------------------------------------------------------- #
def parse_cookies(header: str) -> dict:
    cookies = {}
    if header:
        for part in header.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                cookies[k] = v
    return cookies


def check_password(pw: str) -> bool:
    """Constant-time comparison against the admin password."""
    return hmac.compare_digest(pw or "", ADMIN_PASSWORD)


def start_session() -> str:
    token = secrets.token_urlsafe(32)
    _SESSIONS.add(token)
    return token


def session_cookie(token: str) -> str:
    return f"{COOKIE_NAME}={token}; HttpOnly; Path=/; SameSite=Strict"


def clear_cookie() -> str:
    return f"{COOKIE_NAME}=; HttpOnly; Path=/; SameSite=Strict; Max-Age=0"


# --------------------------------------------------------------------------- #
#  HTML rendering
# --------------------------------------------------------------------------- #
def page(title: str, body: str, is_admin: bool = False) -> str:
    head_title = (e(title) + " — " if title else "") + "Repair Ticket Station"
    if is_admin:
        nav = ('<a class="top-link" href="/">Dashboard</a>'
               '<a class="top-link" href="/new">New Ticket &rarr;</a>'
               '<form method="post" action="/logout" style="display:inline;">'
               '<button class="top-link" type="submit" '
               'style="background:none;border:0;border-bottom:2px solid;cursor:pointer;'
               'font:inherit;padding:0 0 1px;">Log out</button></form>')
        role = '<span class="role-tag admin">Admin</span>'
    else:
        nav = ('<a class="top-link" href="/">Dashboard</a>'
               '<a class="top-link" href="/login">Admin log in &rarr;</a>')
        role = '<span class="role-tag">Viewer &middot; read-only</span>'
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{head_title}</title>
<link rel="stylesheet" href="/assets/style.css">
</head>
<body>
<div class="container">
    <header class="page-header">
        <div>
            <h1>Repair Ticket Station</h1>
            <p class="subtitle">Record, track, and manage your daily computer repair and PC-building projects</p>
            {role}
        </div>
        <nav class="top-nav">
            {nav}
        </nav>
    </header>
    {body}
    <footer class="page-footer">Repair Ticket Station &middot; {datetime.now():%Y}</footer>
</div>
</body>
</html>"""


def badge(kind: str, value: str) -> str:
    return f'<span class="badge {kind}-{slug(value)}">{e(value)}</span>'


def options(values, selected) -> str:
    out = []
    for v in values:
        sel = " selected" if v == selected else ""
        out.append(f"<option{sel}>{e(v)}</option>")
    return "".join(out)


def render_dashboard(filters: dict, is_admin: bool = False) -> str:
    s = stats()
    tickets = get_tickets(filters)

    # Ticket rows
    if not tickets:
        empty_cta = ' <a href="/new">Log your first ticket →</a>' if is_admin \
            else ' <a href="/login">Log in as admin to add tickets →</a>'
        rows_html = f'<p class="empty">No tickets found.{empty_cta}</p>'
    else:
        trs = []
        for t in tickets:
            device = e(t["device"]) if t["device"] else '<span class="empty">—</span>'
            actions = f'<a class="btn btn-sm" href="/ticket?id={t["id"]}">View</a>'
            if is_admin:
                actions += f'<a class="btn btn-sm" href="/edit?id={t["id"]}">Edit</a>'
            trs.append(f"""<tr>
                <td><strong>{e(t['ticket_no'])}</strong></td>
                <td>{e(t['client_name'])}</td>
                <td>{device}</td>
                <td>{e(t['category'])}</td>
                <td>{badge('prio', t['priority'])}</td>
                <td>{badge('status', t['status'])}</td>
                <td>{fmt_date(t['created_at'])}</td>
                <td class="actions">{actions}</td>
            </tr>""")
        rows_html = f"""<div class="table-wrap"><table>
            <thead><tr>
                <th>Ticket #</th><th>Client</th><th>Device</th><th>Category</th>
                <th>Priority</th><th>Status</th><th>Created</th><th>Actions</th>
            </tr></thead>
            <tbody>{''.join(trs)}</tbody>
        </table></div>"""

    # Admin-only actions in the control panel; viewers get a read-only note.
    if is_admin:
        control_actions = """<div class="btn-row">
            <a class="btn btn-primary" href="/new">＋ Log New Ticket</a>
            <a class="btn" href="#ticket-log">View Ticket Log</a>
        </div>"""
    else:
        control_actions = """<div class="btn-row">
            <a class="btn" href="#ticket-log">View Ticket Log</a>
            <a class="btn btn-primary" href="/login">Admin Log In</a>
        </div>
        <div class="note" style="border-left-color:#b35900;">
            <strong>Read-only view.</strong> You can browse and search tickets.
            Logging, editing, deleting, and status changes require an admin log in.
        </div>"""

    body = f"""
    <section class="card">
        <h2 class="card-title"><span class="ico">🕐</span> Current Time</h2>
        <div class="clock" id="clock">--:--:-- --</div>
        <div class="clock-date" id="clock-date">&nbsp;</div>
    </section>

    <section class="card">
        <h2 class="card-title"><span class="ico">🗂️</span> Ticket Control Panel</h2>
        <div class="status-banner">
            Workspace: ACTIVE <span class="sep">—</span>
            Open Jobs: [{s['open']}] <span class="sep">—</span>
            In Progress: [{s['in_progress']}]
        </div>
        {control_actions}
        <div class="sublabel">Quick Filters</div>
        <div class="btn-row">
            <a class="btn btn-sm" href="/?status=Open">Open</a>
            <a class="btn btn-sm" href="/?status=In+Progress">In Progress</a>
            <a class="btn btn-sm" href="/?status=Awaiting+Parts">Awaiting Parts</a>
            <a class="btn btn-sm" href="/?category=PC+Build">PC Builds</a>
            <a class="btn btn-sm" href="/">All</a>
        </div>
        <div class="note">
            <strong>Workflow:</strong> Every job moves through
            <em>Open → In Progress → (Awaiting Parts) → Completed</em>.
            Log a ticket when a device arrives, record your diagnosis and the work done,
            then mark it Completed once the client picks it up.
        </div>
    </section>

    <section class="card">
        <h2 class="card-title"><span class="ico">📊</span> Project Statistics</h2>
        <div class="stat-grid">
            <div class="stat"><div class="num">{s['total']}</div><div class="label">Total Tickets</div></div>
            <div class="stat"><div class="num">{s['open']}</div><div class="label">Open</div></div>
            <div class="stat"><div class="num">{s['in_progress']}</div><div class="label">In Progress</div></div>
            <div class="stat"><div class="num">{s['completed']}</div><div class="label">Completed</div></div>
            <div class="stat"><div class="num">{s['completed_today']}</div><div class="label">Done Today</div></div>
        </div>
    </section>

    <section class="card" id="ticket-log">
        <h2 class="card-title"><span class="ico">🎫</span> Ticket Log</h2>
        <form class="filter-bar" method="get" action="/">
            <input type="text" name="q" placeholder="Search client, device, ticket #…" value="{e(filters.get('q',''))}">
            <select name="status">
                <option value="">All statuses</option>{options(STATUSES, filters.get('status',''))}
            </select>
            <select name="category">
                <option value="">All categories</option>{options(CATEGORIES, filters.get('category',''))}
            </select>
            <button class="btn" type="submit">Filter</button>
            <a class="btn" href="/">Reset</a>
        </form>
        {rows_html}
    </section>

    <script>
    (function () {{
        var t = document.getElementById('clock');
        var d = document.getElementById('clock-date');
        function tick() {{
            var now = new Date();
            t.textContent = now.toLocaleTimeString([], {{ hour: 'numeric', minute: '2-digit', second: '2-digit' }});
            d.textContent = now.toLocaleDateString([], {{ weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' }});
        }}
        tick(); setInterval(tick, 1000);
    }})();
    </script>
    """
    return page("Dashboard", body, is_admin)


def render_form(title: str, action: str, data: dict, errors: list, submit_label: str,
                cancel_href: str = "/") -> str:
    err_html = ""
    if errors:
        items = "".join(f"<li>{e(x)}</li>" for x in errors)
        err_html = f'<div class="alert error"><ul>{items}</ul></div>'

    cost_val = "" if data.get("cost") in (None, "") else data["cost"]
    body = f"""
    <section class="card">
        <h2 class="card-title"><span class="ico">📝</span> {e(title)}</h2>
        {err_html}
        <form class="ticket-form" method="post" action="{e(action)}">
            <div class="grid-2">
                <label>Client Name <span class="req">*</span>
                    <input type="text" name="client_name" value="{e(data.get('client_name',''))}" required>
                </label>
                <label>Contact (phone / email)
                    <input type="text" name="contact" value="{e(data.get('contact',''))}">
                </label>
                <label>Device
                    <input type="text" name="device" placeholder="e.g. Dell Latitude 5420, Custom Ryzen build" value="{e(data.get('device',''))}">
                </label>
                <label>Cost (estimate / final)
                    <input type="text" name="cost" placeholder="e.g. 2500.00" value="{e(cost_val)}">
                </label>
                <label>Category
                    <select name="category">{options(CATEGORIES, data.get('category','Repair'))}</select>
                </label>
                <label>Priority
                    <select name="priority">{options(PRIORITIES, data.get('priority','Medium'))}</select>
                </label>
                <label>Status
                    <select name="status">{options(STATUSES, data.get('status','Open'))}</select>
                </label>
            </div>
            <label>Issue / Description
                <textarea name="description" rows="4" placeholder="What the client reported…">{e(data.get('description',''))}</textarea>
            </label>
            <label>Diagnosis / Findings
                <textarea name="diagnosis" rows="3" placeholder="What you found on inspection…">{e(data.get('diagnosis',''))}</textarea>
            </label>
            <label>Resolution / Work Done
                <textarea name="resolution" rows="3" placeholder="Parts replaced, steps taken, outcome…">{e(data.get('resolution',''))}</textarea>
            </label>
            <div class="form-actions">
                <button class="btn btn-primary" type="submit">{e(submit_label)}</button>
                <a class="btn" href="{e(cancel_href)}">Cancel</a>
            </div>
        </form>
    </section>
    """
    return page(title, body, is_admin=True)


def render_view(t: sqlite3.Row, notice: str = "", is_admin: bool = False) -> str:
    def block(heading, value, empty_text):
        if value and str(value).strip():
            return f'<div class="block"><h3>{heading}</h3><div class="body">{e(value)}</div></div>'
        return f'<div class="block"><h3>{heading}</h3><div class="body empty">{empty_text}</div></div>'

    notice_html = f'<div class="alert success">{notice}</div>' if notice else ""
    device = e(t["device"]) if t["device"] else "—"
    contact = e(t["contact"]) if t["contact"] else "—"

    # Status update + edit/delete are admin-only.
    if is_admin:
        status_control = f"""
        <div class="sublabel">Update Status</div>
        <form class="filter-bar" method="post" action="/status?id={t['id']}">
            <select name="new_status">{options(STATUSES, t['status'])}</select>
            <button class="btn" type="submit">Apply</button>
        </form>"""
        actions = f"""
        <div class="form-actions">
            <a class="btn btn-primary" href="/edit?id={t['id']}">Edit Ticket</a>
            <a class="btn" href="/">← Back to Dashboard</a>
            <form method="post" action="/delete" onsubmit="return confirm('Delete {e(t['ticket_no'])}? This cannot be undone.');" style="display:inline;">
                <input type="hidden" name="id" value="{t['id']}">
                <button class="btn btn-danger" type="submit">Delete</button>
            </form>
        </div>"""
    else:
        status_control = ""
        actions = """
        <div class="form-actions">
            <a class="btn" href="/">← Back to Dashboard</a>
            <a class="btn btn-primary" href="/login">Admin Log In to Manage</a>
        </div>"""

    body = f"""
    {notice_html}
    <section class="card">
        <h2 class="card-title"><span class="ico">🎫</span> {e(t['ticket_no'])} — {e(t['client_name'])}</h2>

        <div class="status-banner">
            Status: {badge('status', t['status'])} <span class="sep">—</span>
            Priority: {badge('prio', t['priority'])} <span class="sep">—</span>
            Category: [{e(t['category'])}]
        </div>
        {status_control}

        <div class="detail-grid">
            <div class="detail"><div class="k">Device</div><div class="v">{device}</div></div>
            <div class="detail"><div class="k">Contact</div><div class="v">{contact}</div></div>
            <div class="detail"><div class="k">Cost</div><div class="v">{fmt_cost(t['cost'])}</div></div>
            <div class="detail"><div class="k">Created</div><div class="v">{fmt_date(t['created_at'], True)}</div></div>
            <div class="detail"><div class="k">Last Updated</div><div class="v">{fmt_date(t['updated_at'], True)}</div></div>
        </div>

        {block('Issue / Description', t['description'], 'No description provided.')}
        {block('Diagnosis / Findings', t['diagnosis'], 'Not recorded yet.')}
        {block('Resolution / Work Done', t['resolution'], 'Not resolved yet.')}
        {actions}
    </section>
    """
    return page(t["ticket_no"], body, is_admin)


def render_login(error: str = "", is_admin: bool = False) -> str:
    err_html = f'<div class="alert error">{e(error)}</div>' if error else ""
    if is_admin:
        body = ('<section class="card"><h2 class="card-title">'
                '<span class="ico">🔓</span> Already signed in</h2>'
                '<p>You are logged in as <strong>admin</strong>.</p>'
                '<div class="form-actions"><a class="btn" href="/">← Back to Dashboard</a>'
                '<form method="post" action="/logout" style="display:inline;">'
                '<button class="btn btn-danger" type="submit">Log out</button></form></div>'
                '</section>')
        return page("Log in", body, is_admin=True)
    body = f"""
    <section class="card" style="max-width:460px;">
        <h2 class="card-title"><span class="ico">🔒</span> Admin Log In</h2>
        {err_html}
        <form class="ticket-form" method="post" action="/login">
            <label>Password
                <input type="password" name="password" autofocus required>
            </label>
            <div class="form-actions">
                <button class="btn btn-primary" type="submit">Log In</button>
                <a class="btn" href="/">Cancel</a>
            </div>
        </form>
        <div class="note">Viewers can browse tickets without logging in.
            Only admins can create, edit, delete, or change ticket status.</div>
    </section>
    """
    return page("Log in", body, is_admin=False)


def render_not_found(is_admin: bool = False) -> str:
    return page("Not found",
                '<section class="card"><h2 class="card-title">Ticket not found</h2>'
                '<p class="empty"><a href="/">← Back to dashboard</a></p></section>',
                is_admin)


# --------------------------------------------------------------------------- #
#  HTTP handler / routing
# --------------------------------------------------------------------------- #
class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "TicketStation/1.0"

    # -- output helpers --
    def send_html(self, body: str, code: int = 200):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, location: str, cookie: str = None):
        self.send_response(303)
        self.send_header("Location", location)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def is_admin(self) -> bool:
        token = parse_cookies(self.headers.get("Cookie")).get(COOKIE_NAME)
        return bool(token and token in _SESSIONS)

    def require_admin_get(self) -> bool:
        """For admin-only GET pages: redirect viewers to the login screen."""
        if self.is_admin():
            return True
        self.redirect("/login")
        return False

    def send_css(self):
        try:
            data = CSS_PATH.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/css; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def query(self):
        parsed = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(parsed.query)
        return parsed.path, {k: v[0] for k, v in q.items()}

    def read_post(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        return urllib.parse.parse_qs(raw, keep_blank_values=True)

    # -- routes --
    def do_GET(self):
        path, q = self.query()
        admin = self.is_admin()

        if path == "/assets/style.css":
            return self.send_css()

        # ---- public (viewer) routes ----
        if path == "/":
            filters = {
                "status": q.get("status", ""),
                "category": q.get("category", ""),
                "q": q.get("q", "").strip(),
            }
            return self.send_html(render_dashboard(filters, admin))

        if path == "/ticket":
            t = get_ticket(int(q.get("id", 0) or 0))
            if not t:
                return self.send_html(render_not_found(admin), 404)
            notice = ""
            if "created" in q:
                notice = f"Ticket <strong>{e(t['ticket_no'])}</strong> created."
            elif "updated" in q:
                notice = f"Ticket <strong>{e(t['ticket_no'])}</strong> updated."
            return self.send_html(render_view(t, notice, admin))

        if path == "/login":
            return self.send_html(render_login(is_admin=admin))

        # ---- admin-only routes ----
        if path == "/new":
            if not self.require_admin_get():
                return
            data = {"category": "Repair", "priority": "Medium", "status": "Open"}
            return self.send_html(render_form("Log New Ticket", "/new", data, [], "Create Ticket"))

        if path == "/edit":
            if not self.require_admin_get():
                return
            t = get_ticket(int(q.get("id", 0) or 0))
            if not t:
                return self.send_html(render_not_found(admin), 404)
            data = dict(t)
            return self.send_html(
                render_form(f"Edit {t['ticket_no']}", f"/edit?id={t['id']}",
                            data, [], "Save Changes", cancel_href=f"/ticket?id={t['id']}"))

        return self.send_html(render_not_found(admin), 404)

    def do_POST(self):
        path, q = self.query()
        fields = self.read_post()
        admin = self.is_admin()

        # ---- auth: login / logout are public ----
        if path == "/login":
            if check_password(fields.get("password", [""])[0]):
                return self.redirect("/", cookie=session_cookie(start_session()))
            return self.send_html(render_login("Incorrect password. Please try again."), 401)

        if path == "/logout":
            token = parse_cookies(self.headers.get("Cookie")).get(COOKIE_NAME)
            _SESSIONS.discard(token)
            return self.redirect("/", cookie=clear_cookie())

        # ---- everything below requires admin ----
        if not admin:
            return self.redirect("/login")

        if path == "/new":
            data, errors = read_ticket_form(fields)
            if errors:
                return self.send_html(render_form("Log New Ticket", "/new", data, errors, "Create Ticket"))
            new_id = create_ticket(data)
            return self.redirect(f"/ticket?id={new_id}&created=1")

        if path == "/edit":
            tid = int(q.get("id", 0) or 0)
            if not get_ticket(tid):
                return self.send_html(render_not_found(admin), 404)
            data, errors = read_ticket_form(fields)
            if errors:
                return self.send_html(
                    render_form(f"Edit ticket #{tid}", f"/edit?id={tid}", data, errors,
                                "Save Changes", cancel_href=f"/ticket?id={tid}"))
            update_ticket(tid, data)
            return self.redirect(f"/ticket?id={tid}&updated=1")

        if path == "/status":
            tid = int(q.get("id", 0) or 0)
            new_status = fields.get("new_status", [""])[0]
            if new_status in STATUSES:
                set_status(tid, new_status)
            return self.redirect(f"/ticket?id={tid}&updated=1")

        if path == "/delete":
            tid = int(fields.get("id", [0])[0] or 0)
            if tid:
                delete_ticket(tid)
            return self.redirect("/")

        return self.send_html(render_not_found(admin), 404)

    def log_message(self, fmt, *args):
        # Quieter console: only show the request line.
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def make_server(host: str, preferred_port: int):
    """Bind to the preferred port, or the next free one if it's in use."""
    last_err = None
    for port in range(preferred_port, preferred_port + 20):
        try:
            server = ThreadingHTTPServer((host, port), Handler)
            if port != preferred_port:
                print(f"Port {preferred_port} was busy — using {port} instead.")
            return server, port
        except OSError as exc:
            last_err = exc
    raise SystemExit(f"Could not bind a port near {preferred_port}: {last_err}")


def lan_addresses():
    """Best-effort list of this machine's LAN IPv4 addresses (Wi-Fi, Ethernet).

    Loopback and link-local (169.254.x, assigned when DHCP fails) are dropped —
    neither is reachable from another device.
    """
    found = []
    # The routable address: connecting a UDP socket sends no packets, it just
    # asks the OS which interface it *would* use to reach the internet.
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        found.append(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()
    # Plus anything else the host is known by, so a machine on both Wi-Fi and
    # Ethernet shows both.
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    return [
        ip for i, ip in enumerate(found)
        if ip not in found[:i]
        and not ip.startswith(("127.", "169.254."))
    ]


def main():
    preferred = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    # Loopback by default: behind nginx the app must not be reachable directly.
    # Set TICKET_HOST=0.0.0.0 to serve the whole local network.
    host = os.environ.get("TICKET_HOST", "127.0.0.1")
    init_db()
    httpd, port = make_server(host, preferred)
    with httpd:
        url = f"http://127.0.0.1:{port}/"
        via_env = "TICKET_ADMIN_PASSWORD" in os.environ
        print(f"Repair Ticket Station running at {url}")
        if host not in ("127.0.0.1", "localhost"):
            addresses = lan_addresses()
            if addresses:
                print("On this network, other devices can open:")
                for ip in addresses:
                    print(f"  http://{ip}:{port}/")
            else:
                print(f"Listening on {host}:{port} "
                      "(no LAN address detected — are you connected?)")
            print("Traffic is unencrypted HTTP — trusted networks only.")
        print(f"Database: {DB_PATH}")
        print("Roles: viewers can browse (read-only); admins can create/edit/delete.")
        if via_env:
            print("Admin password: (from TICKET_ADMIN_PASSWORD environment variable)")
        else:
            print(f"Admin password: '{ADMIN_PASSWORD}'  "
                  "(set TICKET_ADMIN_PASSWORD to change it)")
        print("Press Ctrl+C to stop.")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")


if __name__ == "__main__":
    main()
