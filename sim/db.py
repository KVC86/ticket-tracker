"""SQLite storage for simulator attempts.

One row in `attempts` is one learner's run at one scenario. Everything else
hangs off it: the actions they performed in the simulated admin centers, the
chat transcript with the end user, what they submitted, and how it scored.

The action log matters more than it looks — it is the evidence the assessment
is graded against, so a learner cannot claim in prose to have checked sign-in
logs they never opened.
"""

import json
import sqlite3
from datetime import datetime, timezone

from . import config

STATUS_ACTIVE = "active"
STATUS_SUBMITTED = "submitted"
STATUS_ABANDONED = "abandoned"


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def init_db() -> None:
    with connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS attempts (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_no    TEXT    NOT NULL UNIQUE,
                learner      TEXT    NOT NULL,
                scenario_id  TEXT    NOT NULL,
                status       TEXT    NOT NULL DEFAULT 'active',
                started_at   TEXT    NOT NULL,
                submitted_at TEXT,
                hints_used   INTEGER NOT NULL DEFAULT 0,
                revealed     TEXT    NOT NULL DEFAULT '[]',
                tenant_state TEXT    NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS actions (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                attempt_id INTEGER NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
                console    TEXT    NOT NULL,
                action     TEXT    NOT NULL,
                target     TEXT,
                params     TEXT    NOT NULL DEFAULT '{}',
                outcome    TEXT,
                at         TEXT    NOT NULL
            );

            CREATE TABLE IF NOT EXISTS messages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                attempt_id INTEGER NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
                role       TEXT    NOT NULL,
                body       TEXT    NOT NULL,
                at         TEXT    NOT NULL
            );

            CREATE TABLE IF NOT EXISTS submissions (
                attempt_id     INTEGER PRIMARY KEY REFERENCES attempts(id) ON DELETE CASCADE,
                diagnosis      TEXT NOT NULL DEFAULT '',
                root_cause     TEXT NOT NULL DEFAULT '',
                resolution     TEXT NOT NULL DEFAULT '',
                customer_reply TEXT NOT NULL DEFAULT '',
                at             TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS evaluations (
                attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id) ON DELETE CASCADE,
                overall    REAL NOT NULL,
                verdict    TEXT NOT NULL,
                dimensions TEXT NOT NULL DEFAULT '[]',
                feedback   TEXT NOT NULL DEFAULT '{}',
                source     TEXT NOT NULL,
                model      TEXT,
                usage      TEXT NOT NULL DEFAULT '{}',
                at         TEXT NOT NULL
            );

            -- Sessions live here rather than in memory so a learner stays
            -- signed in across a service restart and does not have to re-enter
            -- the access code every time the browser closes.
            CREATE TABLE IF NOT EXISTS sessions (
                token      TEXT PRIMARY KEY,
                learner    TEXT    NOT NULL,
                instructor INTEGER NOT NULL DEFAULT 0,
                created_at TEXT    NOT NULL,
                seen_at    TEXT    NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_actions_attempt  ON actions(attempt_id);
            CREATE INDEX IF NOT EXISTS idx_messages_attempt ON messages(attempt_id);
            CREATE INDEX IF NOT EXISTS idx_attempts_learner ON attempts(learner);
            """
        )


# --------------------------------------------------------------------------- #
#  Attempts
# --------------------------------------------------------------------------- #
def next_ticket_no(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT MAX(id) AS n FROM attempts").fetchone()
    return f"INC-{(row['n'] or 0) + 1:06d}"


def create_attempt(learner: str, scenario_id: str, tenant_state: dict) -> int:
    with connect() as conn:
        no = next_ticket_no(conn)
        cur = conn.execute(
            """INSERT INTO attempts
               (ticket_no, learner, scenario_id, status, started_at, tenant_state)
               VALUES (?,?,?,?,?,?)""",
            (no, learner, scenario_id, STATUS_ACTIVE, now_str(),
             json.dumps(tenant_state)),
        )
        return cur.lastrowid


def get_attempt(attempt_id: int):
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM attempts WHERE id = ?", (attempt_id,)
        ).fetchone()


def active_attempt_for(learner: str, scenario_id: str):
    """Resuming beats starting over — a learner who navigates away and comes
    back should land in the run they already had open."""
    with connect() as conn:
        return conn.execute(
            """SELECT * FROM attempts
               WHERE learner = ? AND scenario_id = ? AND status = ?
               ORDER BY id DESC LIMIT 1""",
            (learner, scenario_id, STATUS_ACTIVE),
        ).fetchone()


def attempts_for(learner: str) -> list:
    with connect() as conn:
        return list(conn.execute(
            """SELECT a.*, e.overall, e.verdict
               FROM attempts a LEFT JOIN evaluations e ON e.attempt_id = a.id
               WHERE a.learner = ? ORDER BY a.id DESC""",
            (learner,),
        ).fetchall())


def all_attempts(limit: int = 200) -> list:
    with connect() as conn:
        return list(conn.execute(
            """SELECT a.*, e.overall, e.verdict
               FROM attempts a LEFT JOIN evaluations e ON e.attempt_id = a.id
               ORDER BY a.id DESC LIMIT ?""",
            (limit,),
        ).fetchall())


def save_tenant_state(attempt_id: int, state: dict, revealed: list) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE attempts SET tenant_state = ?, revealed = ? WHERE id = ?",
            (json.dumps(state), json.dumps(sorted(set(revealed))), attempt_id),
        )


def bump_hints(attempt_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE attempts SET hints_used = hints_used + 1 WHERE id = ?",
            (attempt_id,),
        )


def set_status(attempt_id: int, status: str) -> None:
    submitted = now_str() if status == STATUS_SUBMITTED else None
    with connect() as conn:
        conn.execute(
            "UPDATE attempts SET status = ?, submitted_at = ? WHERE id = ?",
            (status, submitted, attempt_id),
        )


# --------------------------------------------------------------------------- #
#  Actions, messages, submissions, evaluations
# --------------------------------------------------------------------------- #
def log_action(attempt_id: int, console: str, action: str,
               target: str = "", params: dict = None, outcome: str = "") -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO actions (attempt_id, console, action, target, params, outcome, at)
               VALUES (?,?,?,?,?,?,?)""",
            (attempt_id, console, action, target,
             json.dumps(params or {}), outcome, now_str()),
        )


def actions_for(attempt_id: int) -> list:
    with connect() as conn:
        return list(conn.execute(
            "SELECT * FROM actions WHERE attempt_id = ? ORDER BY id", (attempt_id,)
        ).fetchall())


def add_message(attempt_id: int, role: str, body: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO messages (attempt_id, role, body, at) VALUES (?,?,?,?)",
            (attempt_id, role, body, now_str()),
        )


def messages_for(attempt_id: int) -> list:
    with connect() as conn:
        return list(conn.execute(
            "SELECT * FROM messages WHERE attempt_id = ? ORDER BY id", (attempt_id,)
        ).fetchall())


def save_submission(attempt_id: int, d: dict) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO submissions
               (attempt_id, diagnosis, root_cause, resolution, customer_reply, at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(attempt_id) DO UPDATE SET
                 diagnosis=excluded.diagnosis, root_cause=excluded.root_cause,
                 resolution=excluded.resolution, customer_reply=excluded.customer_reply,
                 at=excluded.at""",
            (attempt_id, d.get("diagnosis", ""), d.get("root_cause", ""),
             d.get("resolution", ""), d.get("customer_reply", ""), now_str()),
        )


def get_submission(attempt_id: int):
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM submissions WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()


def save_evaluation(attempt_id: int, ev: dict) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO evaluations
               (attempt_id, overall, verdict, dimensions, feedback, source, model, usage, at)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(attempt_id) DO UPDATE SET
                 overall=excluded.overall, verdict=excluded.verdict,
                 dimensions=excluded.dimensions, feedback=excluded.feedback,
                 source=excluded.source, model=excluded.model,
                 usage=excluded.usage, at=excluded.at""",
            (attempt_id, ev["overall"], ev["verdict"],
             json.dumps(ev.get("dimensions", [])), json.dumps(ev.get("feedback", {})),
             ev.get("source", "rubric"), ev.get("model"),
             json.dumps(ev.get("usage", {})), now_str()),
        )


def get_evaluation(attempt_id: int):
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM evaluations WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()


# --------------------------------------------------------------------------- #
#  Sessions
# --------------------------------------------------------------------------- #
def create_session(token: str, learner: str, instructor: bool = False) -> None:
    now = now_str()
    with connect() as conn:
        conn.execute(
            """INSERT INTO sessions (token, learner, instructor, created_at, seen_at)
               VALUES (?,?,?,?,?)""",
            (token, learner, int(instructor), now, now),
        )


def get_session(token: str, max_age_days: int = 30):
    """Look up a session, refreshing its last-seen stamp.

    Returns None once a session passes `max_age_days`, so an abandoned cookie
    on a shared training machine does not stay valid forever.
    """
    if not token:
        return None
    with connect() as conn:
        row = conn.execute(
            """SELECT * FROM sessions
               WHERE token = ?
                 AND julianday('now') - julianday(created_at) < ?""",
            (token, max_age_days),
        ).fetchone()
        if row:
            conn.execute("UPDATE sessions SET seen_at = ? WHERE token = ?",
                         (now_str(), token))
        return row


def delete_session(token: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def purge_sessions(max_age_days: int = 30) -> int:
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM sessions WHERE julianday('now') - julianday(created_at) >= ?",
            (max_age_days,))
        return cur.rowcount


def leaderboard(limit: int = 25) -> list:
    with connect() as conn:
        return list(conn.execute(
            """SELECT a.learner,
                      COUNT(e.attempt_id) AS solved,
                      ROUND(AVG(e.overall), 1) AS avg_score,
                      MAX(e.overall) AS best,
                      MAX(a.submitted_at) AS last_at
               FROM attempts a JOIN evaluations e ON e.attempt_id = a.id
               GROUP BY a.learner ORDER BY avg_score DESC, solved DESC LIMIT ?""",
            (limit,),
        ).fetchall())


def graded_attempts_for(learner: str) -> list:
    """Every assessed attempt by one analyst, newest first, with its feedback.

    The leaderboard summarises; this is what the profile page reads to explain
    a score rather than just report it.
    """
    with connect() as conn:
        return list(conn.execute(
            """SELECT a.id, a.ticket_no, a.scenario_id, a.started_at,
                      a.submitted_at, a.hints_used,
                      e.overall, e.verdict, e.dimensions, e.feedback,
                      e.source, e.model,
                      s.diagnosis, s.root_cause, s.resolution, s.customer_reply
               FROM attempts a
               JOIN evaluations e ON e.attempt_id = a.id
               LEFT JOIN submissions s ON s.attempt_id = a.id
               WHERE a.learner = ?
               ORDER BY a.submitted_at DESC, a.id DESC""",
            (learner,),
        ).fetchall())


def action_counts_for(learner: str) -> dict:
    """How much investigating this analyst does, across all their attempts."""
    with connect() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS actions,
                      COUNT(DISTINCT c.attempt_id) AS attempts
               FROM actions c JOIN attempts a ON a.id = c.attempt_id
               WHERE a.learner = ?""",
            (learner,),
        ).fetchone()
        messages = conn.execute(
            """SELECT COUNT(*) AS n FROM messages m
               JOIN attempts a ON a.id = m.attempt_id
               WHERE a.learner = ? AND m.role = 'learner'""",
            (learner,),
        ).fetchone()
    return {"actions": row["actions"], "attempts": row["attempts"],
            "questions": messages["n"]}
