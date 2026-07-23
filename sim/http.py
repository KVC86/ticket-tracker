"""HTTP handler and routing.

Every mutating route is POST and answers with a redirect (post/redirect/get), so
a refresh never re-runs an admin action or re-sends a chat message. The action
result the learner should see after the redirect is carried in the attempt's
stored tenant state rather than in the URL.

Routes that JavaScript calls (`/action`, `/chat`, `/hint`) answer with JSON when
the request asks for it and with a redirect otherwise — the same handler serves
both, so the no-JavaScript path can never drift out of sync with the enhanced
one.
"""

import http.server
import json
import mimetypes
import secrets
import sys
import urllib.parse

from . import ai, config, db, grading, kb, render, scenarios, tenant

ALLOWED_ASSETS = {".css", ".js", ".svg", ".png", ".woff2", ".ico"}


def parse_cookies(header: str) -> dict:
    cookies = {}
    if header:
        for part in header.split(";"):
            if "=" in part:
                key, value = part.strip().split("=", 1)
                cookies[key] = value
    return cookies


def _flags(secure: bool) -> str:
    # `Secure` is set only when the request arrived over HTTPS, so the cookie is
    # never exposed on a plaintext hop behind TLS — but LAN mode (plain HTTP,
    # trusted network) still works, where an unconditional Secure would silently
    # break login.
    return "HttpOnly; Secure; " if secure else "HttpOnly; "


def session_cookie(token: str, secure: bool = False) -> str:
    # Persist for the session lifetime rather than until the browser closes,
    # so a learner enters the access code once per device instead of per visit.
    age = config.SESSION_DAYS * 24 * 60 * 60
    return (f"{config.COOKIE_NAME}={token}; {_flags(secure)}Path=/; "
            f"SameSite=Lax; Max-Age={age}")


def clear_cookie(secure: bool = False) -> str:
    return f"{config.COOKIE_NAME}=; {_flags(secure)}Path=/; SameSite=Lax; Max-Age=0"


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "M365SimulatorStation/2.0"

    # -- plumbing ----------------------------------------------------------
    def session(self) -> dict:
        token = parse_cookies(self.headers.get("Cookie")).get(config.COOKIE_NAME)
        row = db.get_session(token, config.SESSION_DAYS)
        if row is None:
            return {}
        return {"learner": row["learner"], "instructor": bool(row["instructor"])}

    def ctx(self) -> dict:
        session = self.session()
        return {"learner": session.get("learner"),
                "instructor": session.get("instructor", False),
                "ai": ai.status()}

    def wants_json(self) -> bool:
        return ("application/json" in (self.headers.get("Accept") or "")
                or self.headers.get("X-Requested-With") == "fetch")

    def client_ip(self) -> str:
        # Trust X-Real-IP, which nginx sets to the true peer ($remote_addr) and
        # overwrites on every request. X-Forwarded-For is deliberately NOT used:
        # a client can prepend a spoofed value to rotate the identity the AI
        # spend guard keys on, defeating the per-IP cap. Direct/LAN runs have no
        # X-Real-IP and fall back to the real socket peer.
        real = self.headers.get("X-Real-IP")
        return real.strip() if real else self.client_address[0]

    def is_https(self) -> bool:
        # nginx forwards the original scheme; absent (direct/LAN) means plain HTTP.
        return self.headers.get("X-Forwarded-Proto") == "https"

    def end_headers(self):
        # Baseline hardening headers on every response. HSTS and a full CSP are
        # set at nginx, which sees the real TLS scheme and owns the edge.
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        super().end_headers()

    def send_html(self, body: str, code: int = 200, cookie: str = None):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, payload: dict, code: int = 200):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, location: str, cookie: str = None):
        self.send_response(303)
        self.send_header("Location", location)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def query(self):
        parsed = urllib.parse.urlparse(self.path)
        pairs = urllib.parse.parse_qs(parsed.query)
        return parsed.path, {k: v[0] for k, v in pairs.items()}

    def read_post(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        if "application/json" in (self.headers.get("Content-Type") or ""):
            try:
                return {k: [v] for k, v in json.loads(raw or "{}").items()}
            except ValueError:
                return {}
        return urllib.parse.parse_qs(raw, keep_blank_values=True)

    def field(self, fields: dict, name: str, default: str = "") -> str:
        return (fields.get(name, [default])[0] or "").strip()

    def not_found(self, message: str = "That page does not exist."):
        self.send_html(render.render_message(self.ctx(), "Not found", message), 404)

    # -- attempt helpers ---------------------------------------------------
    def load_attempt(self, attempt_id: int, learner: str):
        """Fetch an attempt and its scenario, enforcing ownership.

        Attempt IDs are sequential and guessable, so ownership is checked on
        every access rather than trusted from the URL.
        """
        attempt = db.get_attempt(attempt_id)
        if not attempt or attempt["learner"] != learner:
            return None, None, None
        scenario = scenarios.get(attempt["scenario_id"])
        if not scenario:
            return None, None, None
        state = json.loads(attempt["tenant_state"] or "{}")
        state.setdefault("flags", [])
        state.setdefault("views", {})
        return attempt, scenario, state

    def save_state(self, attempt, state: dict, revealed=None):
        db.save_tenant_state(attempt["id"], state,
                             revealed if revealed is not None
                             else json.loads(attempt["revealed"] or "[]"))

    # -- HEAD --------------------------------------------------------------
    def do_HEAD(self):
        # Answer HEAD (uptime monitors, link checkers) with headers and no body,
        # rather than the stdlib's 501. Kept lightweight: it does not run routes.
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()

    # -- GET ---------------------------------------------------------------
    def do_GET(self):
        path, q = self.query()
        ctx = self.ctx()
        learner = ctx["learner"]

        if path.startswith("/assets/"):
            return self.send_asset(path)

        if path == "/":
            if not learner:
                # An invite link carries the access code, so the learner only
                # has to type their name.
                return self.send_html(
                    render.render_start(ctx, invite=q.get("code", "")))
            filters = {"category": q.get("category", ""),
                       "difficulty": q.get("difficulty", "")}
            items = [s for s in scenarios.all_scenarios()
                     if (not filters["category"] or s["category"] == filters["category"])
                     and (not filters["difficulty"] or s["difficulty"] == filters["difficulty"])]
            best = {}
            for row in db.attempts_for(learner):
                if row["overall"] is not None:
                    key = row["scenario_id"]
                    best[key] = max(best.get(key, 0), row["overall"])
            return self.send_html(render.render_queue(ctx, items, best, filters))

        if path == "/workspace":
            if not learner:
                return self.redirect("/")
            attempt, scenario, state = self.load_attempt(int(q.get("id", 0) or 0), learner)
            if not attempt:
                return self.not_found("That attempt does not exist, or is not yours.")
            if attempt["status"] == db.STATUS_SUBMITTED:
                return self.redirect(f"/report?id={attempt['id']}")
            notice = state.pop("notice", "")
            if notice:
                self.save_state(attempt, state)
            tab = q.get("tab", "ticket")
            return self.send_html(render.render_workspace(
                ctx, scenario, attempt, state, tab,
                db.messages_for(attempt["id"]), db.actions_for(attempt["id"]),
                query=q.get("q", ""), article_id=q.get("article", ""), notice=notice))

        if path == "/report":
            if not learner:
                return self.redirect("/")
            attempt_id = int(q.get("id", 0) or 0)
            attempt = db.get_attempt(attempt_id)
            if not attempt or (attempt["learner"] != learner and not ctx["instructor"]):
                return self.not_found("That report does not exist, or is not yours.")
            evaluation = db.get_evaluation(attempt_id)
            submission = db.get_submission(attempt_id)
            if not evaluation or not submission:
                return self.not_found("That attempt has not been submitted yet.")
            return self.send_html(render.render_report(
                ctx, scenarios.get(attempt["scenario_id"]), attempt,
                evaluation, submission))

        if path == "/history":
            if not learner:
                return self.redirect("/")
            return self.send_html(render.render_history(ctx, db.attempts_for(learner)))

        if path == "/leaderboard":
            return self.send_html(render.render_leaderboard(ctx, db.leaderboard()))

        if path == "/analyst":
            name = q.get("name", "").strip()
            if not name:
                return self.redirect("/leaderboard")
            rows = db.graded_attempts_for(name)
            # Written feedback can be restricted to its owner; scores never are.
            restricted = (config.PRIVATE_FEEDBACK
                          and name != learner and not ctx["instructor"])
            return self.send_html(render.render_analyst(
                ctx, name, grading.profile(rows), rows,
                db.action_counts_for(name), scenarios.get, restricted))

        if path == "/kb":
            article_id = q.get("article", "")
            if article_id:
                article = kb.get(article_id)
                if not article:
                    return self.not_found("No such article.")
                return self.send_html(render.render_article(ctx, article))
            query = q.get("q", "")
            return self.send_html(render.render_kb_index(
                ctx, query, kb.search(query) if query else kb.all_articles()))

        return self.not_found()

    def send_asset(self, path: str):
        name = urllib.parse.unquote(path[len("/assets/"):])
        target = (config.ASSETS_DIR / name).resolve()
        # Confine to the assets directory: `name` comes straight off the URL.
        if config.ASSETS_DIR.resolve() not in target.parents \
                or target.suffix not in ALLOWED_ASSETS or not target.is_file():
            return self.send_error(404)
        data = target.read_bytes()
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # -- POST --------------------------------------------------------------
    def do_POST(self):
        path, q = self.query()
        fields = self.read_post()
        ctx = self.ctx()
        learner = ctx["learner"]

        if path == "/start":
            name = self.field(fields, "learner")[:60]
            if not name:
                return self.send_html(render.render_start(ctx, "Enter a name to begin."))
            if config.ACCESS_CODE and self.field(fields, "code") != config.ACCESS_CODE:
                return self.send_html(render.render_start(ctx, "That access code is not valid."))
            token = secrets.token_urlsafe(32)
            db.create_session(token, name)
            return self.redirect("/", cookie=session_cookie(token, secure=self.is_https()))

        if path == "/signout":
            token = parse_cookies(self.headers.get("Cookie")).get(config.COOKIE_NAME)
            db.delete_session(token)
            return self.redirect("/", cookie=clear_cookie(secure=self.is_https()))

        if not learner:
            return self.redirect("/")

        if path == "/attempt/new":
            return self.start_attempt(fields, learner)
        if path == "/action":
            return self.run_action(fields, learner)
        if path == "/chat":
            return self.chat(fields, learner)
        if path == "/hint":
            return self.give_hint(fields, learner)
        if path == "/submit":
            return self.submit(fields, learner)

        return self.not_found()

    # -- POST handlers -----------------------------------------------------
    def start_attempt(self, fields: dict, learner: str):
        scenario_id = self.field(fields, "scenario_id")
        scenario = scenarios.get(scenario_id)
        if not scenario:
            return self.not_found("No such scenario.")

        existing = db.active_attempt_for(learner, scenario_id)
        if existing and not self.field(fields, "restart"):
            return self.redirect(f"/workspace?id={existing['id']}")
        if existing:
            db.set_status(existing["id"], db.STATUS_ABANDONED)

        attempt_id = db.create_attempt(learner, scenario_id, tenant.new_state())
        return self.redirect(f"/workspace?id={attempt_id}")

    def run_action(self, fields: dict, learner: str):
        attempt, scenario, state = self.load_attempt(
            int(self.field(fields, "attempt_id", "0") or 0), learner)
        if not attempt or attempt["status"] != db.STATUS_ACTIVE:
            return self.not_found("That attempt is not open.")

        action_id = self.field(fields, "action")
        if not tenant.action(action_id):
            return self.not_found("No such action.")

        params = {key[2:]: values[0].strip()
                  for key, values in fields.items() if key.startswith("p_")}
        view, outcome = tenant.run(scenario, state, action_id, params)

        target = params.get("user") or params.get("sku") or params.get("scope") \
            or params.get("message_id") or params.get("tool") or ""
        db.log_action(attempt["id"], tenant.action(action_id)["console"], action_id,
                      target, params, outcome["message"])

        revealed = json.loads(attempt["revealed"] or "[]")
        revealed.extend(outcome["reveals"])
        state["last"] = {"action": action_id, "view": view,
                         "message": outcome["message"]}
        self.save_state(attempt, state, revealed)

        if self.wants_json():
            return self.send_json({"html": render.view_html(view),
                                   "message": outcome["message"],
                                   "mutating": outcome["mutating"]})
        return self.redirect(f"/workspace?id={attempt['id']}&tab=console")

    def chat(self, fields: dict, learner: str):
        attempt, scenario, state = self.load_attempt(
            int(self.field(fields, "attempt_id", "0") or 0), learner)
        if not attempt or attempt["status"] != db.STATUS_ACTIVE:
            return self.not_found("That attempt is not open.")

        message = self.field(fields, "message")[:600]
        if not message:
            return self.redirect(f"/workspace?id={attempt['id']}&tab=chat")

        history = db.messages_for(attempt["id"])
        db.add_message(attempt["id"], "learner", message)

        revealed = json.loads(attempt["revealed"] or "[]")
        minutes = render.minutes_since(attempt["started_at"])
        try:
            reply, fresh = ai.reply_as_user(scenario, history, message, revealed,
                                            attempt["id"], self.client_ip(), minutes)
            revealed.extend(fresh)
            db.add_message(attempt["id"], "user", reply)
            self.save_state(attempt, state, revealed)
            if self.wants_json():
                return self.send_json({"reply": reply, "you": message})
        except ai.AIUnavailable as exc:
            if self.wants_json():
                return self.send_json({"error": str(exc), "you": message}, 503)
            state["notice"] = str(exc)
            self.save_state(attempt, state, revealed)

        return self.redirect(f"/workspace?id={attempt['id']}&tab=chat")

    def give_hint(self, fields: dict, learner: str):
        attempt, scenario, state = self.load_attempt(
            int(self.field(fields, "attempt_id", "0") or 0), learner)
        if not attempt or attempt["status"] != db.STATUS_ACTIVE:
            return self.not_found("That attempt is not open.")

        try:
            text = ai.hint(scenario, db.actions_for(attempt["id"]),
                           attempt["id"], self.client_ip())
        except ai.AIUnavailable:
            text = ai.static_hint(scenario, attempt["hints_used"])

        db.bump_hints(attempt["id"])
        state["notice"] = "Hint: " + text
        self.save_state(attempt, state)
        if self.wants_json():
            return self.send_json({"hint": text})
        return self.redirect(f"/workspace?id={attempt['id']}&tab=ticket")

    def submit(self, fields: dict, learner: str):
        attempt, scenario, state = self.load_attempt(
            int(self.field(fields, "attempt_id", "0") or 0), learner)
        if not attempt:
            return self.not_found("That attempt does not exist.")
        if attempt["status"] == db.STATUS_SUBMITTED:
            return self.redirect(f"/report?id={attempt['id']}")

        submission = {key: self.field(fields, key)
                      for key in ("diagnosis", "root_cause", "resolution",
                                  "customer_reply")}
        db.save_submission(attempt["id"], submission)

        actions = db.actions_for(attempt["id"])
        messages = db.messages_for(attempt["id"])
        evaluation = grading.score(scenario, actions, submission, state,
                                   attempt["hints_used"])
        try:
            evaluation = ai.assess(
                scenario, actions, messages, submission, evaluation,
                attempt["id"], self.client_ip(),
                render.minutes_since(attempt["started_at"]), attempt["hints_used"])
        except (ai.AIUnavailable, ValueError, KeyError) as exc:
            # Falling back is the designed behaviour, not a failure: the rubric
            # evaluation computed above is a complete assessment on its own.
            sys.stderr.write(f"[assess] falling back to rubric: {exc}\n")

        db.save_evaluation(attempt["id"], evaluation)
        db.set_status(attempt["id"], db.STATUS_SUBMITTED)
        return self.redirect(f"/report?id={attempt['id']}")

    # -- misc --------------------------------------------------------------
    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def bootstrap() -> None:
    """Fail loudly at startup rather than on a learner's first click."""
    db.init_db()
    try:
        loaded = scenarios.all_scenarios()
    except (scenarios.ScenarioError, ValueError) as exc:
        raise SystemExit(f"Scenario content is invalid: {exc}")
    if not loaded:
        sys.stderr.write("Warning: no scenarios found in "
                         f"{config.SCENARIO_DIR} — the queue will be empty.\n")
    # Touch the KB so a malformed article surfaces now, not mid-attempt.
    kb.all_articles()
    # Expired sessions serve no purpose and the table should not grow forever.
    db.purge_sessions(config.SESSION_DAYS)
