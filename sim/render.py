"""HTML rendering.

Everything is server-rendered; `assets/app.js` only upgrades the experience
(tab switching without a round trip, chat without a page reload). With
JavaScript off the simulator still works end to end, which matters because it is
used on locked-down training machines.

All interpolated values pass through `e()`. Tenant view blocks come from
scenario JSON, so they are escaped exactly like user input.
"""

import html
import json
import urllib.parse
from datetime import datetime, timezone

from . import config, grading, kb, scenarios, tenant

TABS = [
    ("ticket", "Ticket"),
    ("chat", "Requester"),
    ("console", "Admin center"),
    ("directory", "Directory"),
    ("kb", "Knowledge base"),
    ("resolve", "Resolve"),
]

PRIORITY_TONE = {"Critical": "crit", "High": "high", "Medium": "med", "Low": "low"}


def e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def minutes_since(started_at: str) -> float:
    try:
        start = datetime.strptime(started_at, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, (datetime.now(timezone.utc) - start).total_seconds() / 60)


# --------------------------------------------------------------------------- #
#  Shell
# --------------------------------------------------------------------------- #
def page(title: str, body: str, ctx: dict, wide: bool = False) -> str:
    head_title = (e(title) + " — " if title else "") + "M365 ServiceDesk Simulator"
    learner = ctx.get("learner")

    if learner:
        identity = (f'<span class="chip who">{e(learner)}</span>'
                    '<form method="post" action="/signout" class="inline">'
                    '<button class="linkish" type="submit">Sign out</button></form>')
    else:
        identity = '<a class="linkish" href="/">Start</a>'

    ai = ctx.get("ai", {})
    ai_tone = "ok" if ai.get("ok") else "off"
    ai_label = "AI coaching on" if ai.get("ok") else "Rubric mode"

    nav = "".join(
        f'<a class="navlink{" on" if ctx.get("nav") == key else ""}" href="{href}">{label}</a>'
        for key, href, label in [
            ("queue", "/", "Queue"),
            ("history", "/history", "My attempts"),
            ("board", "/leaderboard", "Leaderboard"),
            ("kb", "/kb", "Knowledge base"),
        ]
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{head_title}</title>
<link rel="stylesheet" href="/assets/style.css">
</head>
<body>
<header class="topbar">
  <a class="brand" href="/">
    <span class="mark" aria-hidden="true">M365</span>
    <span class="wordmark">ServiceDesk<span class="accent">Simulator</span></span>
  </a>
  <nav class="topnav">{nav}</nav>
  <div class="topright">
    <span class="chip {ai_tone}" title="{e(ai.get('detail', ''))}">{ai_label}</span>
    {identity}
  </div>
</header>
<main class="{'wide' if wide else 'shell'}">
{body}
</main>
<footer class="foot">
  Practice environment. The tenant, users and tickets are simulated —
  nothing here touches a real Microsoft 365 tenant.
</footer>
<script src="/assets/app.js" defer></script>
</body>
</html>"""


def alert(kind: str, message: str) -> str:
    return f'<div class="alert {kind}">{message}</div>'


# --------------------------------------------------------------------------- #
#  Start screen
# --------------------------------------------------------------------------- #
def render_start(ctx: dict, error: str = "", invite: str = "") -> str:
    # Only ask for a code when one is configured. Without this the server would
    # reject every learner while giving them nowhere to type it.
    #
    # An invite link (/?code=…) carries the code for them: the field becomes
    # hidden and all they type is their name. Same door, no typing.
    code_field = ""
    if config.ACCESS_CODE:
        if invite == config.ACCESS_CODE:
            code_field = (f'\n    <input type="hidden" name="code" value="{e(invite)}">'
                          '\n    <p class="invited">✓ Access granted by invite link</p>')
        else:
            code_field = """
    <label for="code">Access code</label>
    <input id="code" name="code" required autocomplete="off"
           placeholder="from your instructor" maxlength="40">"""

    body = f"""
<section class="hero">
  <p class="eyebrow">Microsoft 365 service desk training</p>
  <h1>Work real tickets<br>before your first real ticket.</h1>
  <p class="lede">Take a queue of realistic Microsoft 365 incidents. Interview the
  requester, pull evidence from simulated Entra&nbsp;ID, Exchange, Teams,
  SharePoint and Intune consoles, then commit to a diagnosis — and get assessed
  against how M365 support is actually practised.</p>

  {alert("error", e(error)) if error else ""}

  <form class="start" method="post" action="/start">
    <label for="learner">Your name</label>
    <input id="learner" name="learner" autocomplete="name" required autofocus
           placeholder="e.g. Kristhian C." maxlength="60">
    {code_field}
    <button class="btn primary" type="submit">Enter the queue</button>
  </form>

  <div class="feature-grid">
    <div class="feature"><h3>Solve tickets like day one</h3>
      <p>Identity, mail flow, licensing, sync and device compliance incidents drawn
      from the failure modes that actually fill an M365 queue.</p></div>
    <div class="feature"><h3>Interview the requester</h3>
      <p>The user only tells you what you think to ask. Vague questions get vague
      answers, exactly like the phone.</p></div>
    <div class="feature"><h3>Use the real consoles</h3>
      <p>Sign-in logs with genuine AADSTS codes, message trace, quarantine,
      Conditional Access What-If, compliance state.</p></div>
    <div class="feature"><h3>Get assessed, not scored</h3>
      <p>Your audit trail is graded alongside your write-up: investigation,
      root cause, remediation, safety, documentation, communication.</p></div>
  </div>
</section>"""
    return page("", body, ctx)


# --------------------------------------------------------------------------- #
#  Queue
# --------------------------------------------------------------------------- #
def render_queue(ctx: dict, items: list, done: dict, filters: dict) -> str:
    cards = []
    for s in items:
        result = done.get(s["id"])
        badge = ""
        if result is not None:
            tone = "ok" if result >= 70 else "warn"
            badge = f'<span class="chip {tone}">Best {result:.0f}</span>'
        cards.append(f"""
        <form class="ticket-card" method="post" action="/attempt/new">
          <input type="hidden" name="scenario_id" value="{e(s['id'])}">
          <div class="tc-head">
            <span class="pill {PRIORITY_TONE.get(s['priority'], 'med')}">{e(s['priority'])}</span>
            <span class="pill ghost">{e(s['difficulty'])}</span>
            {badge}
          </div>
          <h3>{e(s['title'])}</h3>
          <p class="tc-summary">{e(s['summary'])}</p>
          <div class="tc-foot">
            <span class="who-line">{e(s['requester']['name'])} · {e(s['requester']['department'])}</span>
            <button class="btn small" type="submit">Open ticket</button>
          </div>
        </form>""")

    if not items:
        cards.append('<p class="empty">No tickets match that filter.</p>')

    cat_options = "".join(
        f'<option{" selected" if c == filters.get("category") else ""}>{e(c)}</option>'
        for c in scenarios.categories())
    diff_options = "".join(
        f'<option{" selected" if d == filters.get("difficulty") else ""}>{e(d)}</option>'
        for d in scenarios.DIFFICULTIES)

    body = f"""
<div class="page-head">
  <div>
    <p class="eyebrow">Incident queue</p>
    <h1>Pick a ticket</h1>
  </div>
  <form class="filters" method="get" action="/">
    <select name="category"><option value="">All categories</option>{cat_options}</select>
    <select name="difficulty"><option value="">All levels</option>{diff_options}</select>
    <button class="btn small" type="submit">Filter</button>
    <a class="btn small ghost" href="/">Reset</a>
  </form>
</div>
<div class="ticket-grid">{''.join(cards)}</div>"""
    return page("Queue", body, dict(ctx, nav="queue"))


# --------------------------------------------------------------------------- #
#  Workspace
# --------------------------------------------------------------------------- #
def view_html(view: dict) -> str:
    if not view:
        return ""
    parts = [f'<div class="result-head"><span class="src">{e(view.get("console", ""))}</span>'
             f'<h3>{e(view.get("title", "Result"))}</h3></div>']
    for block in view.get("blocks", []):
        kind = block.get("type")
        if kind == "kv":
            rows = "".join(
                f'<div class="kv-row"><dt>{e(k)}</dt><dd>{e(v)}</dd></div>'
                for k, v in block.get("rows", []))
            parts.append(f'<dl class="kv">{rows}</dl>')
        elif kind == "table":
            head = "".join(f"<th>{e(c)}</th>" for c in block.get("columns", []))
            body = "".join(
                "<tr>" + "".join(f"<td>{e(c)}</td>" for c in row) + "</tr>"
                for row in block.get("rows", []))
            parts.append(f'<div class="table-wrap"><table><thead><tr>{head}</tr>'
                         f"</thead><tbody>{body}</tbody></table></div>")
        elif kind == "log":
            lines = "\n".join(e(line) for line in block.get("lines", []))
            parts.append(f'<pre class="log">{lines}</pre>')
        elif kind == "code":
            parts.append(f'<pre class="code">{e(block.get("text", ""))}</pre>')
        else:
            parts.append(f'<p class="note-block">{e(block.get("text", ""))}</p>')
    return f'<div class="result">{"".join(parts)}</div>'


def _tab_ticket(scenario: dict, attempt, minutes: float) -> str:
    req = scenario["requester"]
    return f"""
<div class="panel">
  <div class="panel-head"><h2>{e(scenario['title'])}</h2>
    <span class="pill {PRIORITY_TONE.get(scenario['priority'], 'med')}">{e(scenario['priority'])}</span>
  </div>
  <dl class="kv">
    <div class="kv-row"><dt>Ticket</dt><dd>{e(attempt['ticket_no'])}</dd></div>
    <div class="kv-row"><dt>Category</dt><dd>{e(scenario['category'])}</dd></div>
    <div class="kv-row"><dt>Requester</dt><dd>{e(req['name'])} &lt;{e(req['upn'])}&gt;</dd></div>
    <div class="kv-row"><dt>Role</dt><dd>{e(req['title'])}, {e(req['department'])}</dd></div>
    <div class="kv-row"><dt>Device</dt><dd>{e(req['device'])}</dd></div>
    <div class="kv-row"><dt>Licences</dt><dd>{e(', '.join(req['licenses']))}</dd></div>
    <div class="kv-row"><dt>Target</dt><dd>{scenario['sla_minutes']} minutes
      ({minutes:.0f} elapsed)</dd></div>
  </dl>
  <h3 class="sub">Description</h3>
  <p class="ticket-body">{e(scenario['description'])}</p>
  <div class="hintbar">
    <form method="post" action="/hint" class="inline">
      <input type="hidden" name="attempt_id" value="{attempt['id']}">
      <button class="btn ghost small" type="submit">Ask for a hint
        (−3 points)</button>
    </form>
    <span class="muted">Hints used: {attempt['hints_used']}</span>
  </div>
</div>"""


def _tab_chat(scenario: dict, attempt, messages, ai: dict) -> str:
    req = scenario["requester"]
    bubbles = [f'<div class="bubble them"><span class="from">{e(req["name"])}</span>'
               f'<p>{e(scenario["opening_message"])}</p></div>']
    for m in messages:
        side = "me" if m["role"] == "learner" else "them"
        who = "You" if m["role"] == "learner" else req["name"]
        bubbles.append(f'<div class="bubble {side}"><span class="from">{e(who)}</span>'
                       f'<p>{e(m["body"])}</p></div>')

    if ai.get("ok"):
        composer = f"""
      <form class="composer" method="post" action="/chat" id="chat-form">
        <input type="hidden" name="attempt_id" value="{attempt['id']}">
        <input name="message" placeholder="Ask {e(req['name'].split()[0])} something specific…"
               autocomplete="off" required maxlength="600">
        <button class="btn primary small" type="submit">Send</button>
      </form>"""
    else:
        # The provider layer already words this for whichever backend is
        # configured — naming a key here would go stale the moment the
        # provider changes, which is exactly what happened once.
        composer = alert("warn", e(ai.get("detail", "Requester chat is unavailable."))
                         + " Everything else works without it.")

    return f"""
<div class="panel chat-panel">
  <div class="panel-head"><h2>{e(req['name'])}</h2>
    <span class="muted">{e(req['title'])} · {e(req['department'])}</span></div>
  <div class="thread" id="thread">{''.join(bubbles)}</div>
  {composer}
  <p class="muted small">They will only tell you what you actually ask about.</p>
</div>"""


def _tab_console(attempt, state: dict, performed: set) -> str:
    groups = []
    for console in tenant.CONSOLES:
        buttons = []
        for act in console["actions"]:
            fields = "".join(_field_html(f) for f in act.get("fields", []))
            done_mark = ' <span class="tick" title="already run">✓</span>' \
                if act["id"] in performed else ""
            danger = " danger" if act.get("mutating") else ""
            buttons.append(f"""
            <form class="action{danger}" method="post" action="/action">
              <input type="hidden" name="attempt_id" value="{attempt['id']}">
              <input type="hidden" name="action" value="{e(act['id'])}">
              <div class="action-head">
                <strong>{e(act['label'])}{done_mark}</strong>
                {'<span class="pill warn tiny">changes tenant</span>'
                 if act.get('mutating') else ''}
              </div>
              <p class="muted small">{e(act['blurb'])}</p>
              {f'<div class="fields">{fields}</div>' if fields else ''}
              <button class="btn small{' warn' if act.get('mutating') else ''}"
                      type="submit">Run</button>
            </form>""")
        groups.append(f"""
        <details class="console" {"open" if console["id"] == "entra" else ""}>
          <summary><span class="cname">{e(console['name'])}</span>
            <span class="muted small">{e(console['blurb'])}</span></summary>
          <div class="action-grid">{''.join(buttons)}</div>
        </details>""")

    last = state.get("last") or {}
    result = view_html(last.get("view"))
    message = last.get("message")
    banner = alert("info", e(message)) if message else ""

    return f"""
<div class="panel">
  <div class="panel-head"><h2>Admin center</h2>
    <span class="muted">Read before you write. Every action is logged.</span></div>
  <div id="action-result">{banner}{result}</div>
  {''.join(groups)}
</div>"""


def _field_html(field: dict) -> str:
    name = e(field["name"])
    label = e(field.get("label", field["name"]))
    if field.get("options"):
        options = "".join(f"<option>{e(o)}</option>" for o in field["options"])
        control = f'<select name="p_{name}">{options}</select>'
    else:
        control = (f'<input name="p_{name}" '
                   f'placeholder="{e(field.get("placeholder", ""))}" maxlength="120">')
    return f'<label class="field"><span>{label}</span>{control}</label>'


def _tab_directory(scenario: dict) -> str:
    req = scenario["requester"]
    people = scenario["tenant"].get("directory", [])
    rows = "".join(
        f"<tr><td>{e(p.get('name', ''))}</td><td>{e(p.get('upn', ''))}</td>"
        f"<td>{e(p.get('title', ''))}</td><td>{e(p.get('department', ''))}</td>"
        f"<td>{e(p.get('status', 'Enabled'))}</td></tr>"
        for p in people)
    directory = (f'<div class="table-wrap"><table><thead><tr><th>Name</th><th>UPN</th>'
                 f"<th>Title</th><th>Department</th><th>Account</th></tr></thead>"
                 f"<tbody>{rows}</tbody></table></div>") if people else \
        '<p class="muted">No other directory entries are relevant to this ticket.</p>'

    return f"""
<div class="panel">
  <div class="panel-head"><h2>Directory</h2>
    <span class="muted">Contoso Ltd · contoso.onmicrosoft.com</span></div>
  <h3 class="sub">Requester</h3>
  <dl class="kv">
    <div class="kv-row"><dt>Display name</dt><dd>{e(req['name'])}</dd></div>
    <div class="kv-row"><dt>User principal name</dt><dd>{e(req['upn'])}</dd></div>
    <div class="kv-row"><dt>Job title</dt><dd>{e(req['title'])}</dd></div>
    <div class="kv-row"><dt>Department</dt><dd>{e(req['department'])}</dd></div>
    <div class="kv-row"><dt>Primary device</dt><dd>{e(req['device'])}</dd></div>
    <div class="kv-row"><dt>Licences</dt><dd>{e(', '.join(req['licenses']))}</dd></div>
  </dl>
  <h3 class="sub">Related accounts</h3>
  {directory}
</div>"""


def _tab_kb(scenario: dict, query: str, article_id: str) -> str:
    article = kb.get(article_id) if article_id else None
    if article:
        tags = "".join(f'<span class="pill ghost tiny">{e(t)}</span>'
                       for t in article["tags"])
        source = (f'<p class="muted small">Reference: {e(article["source"])}</p>'
                  if article["source"] else "")
        return f"""
<div class="panel">
  <div class="panel-head"><h2>{e(article['title'])}</h2>
    <a class="btn ghost small" href="?tab=kb">← All articles</a></div>
  <div class="tags">{tags}</div>
  {source}
  <article class="article">{kb.render(article['body'])}</article>
</div>"""

    results = kb.search(query) if query else kb.all_articles()
    suggested = set(scenario.get("kb_articles", []))
    cards = "".join(f"""
      <a class="kb-card" href="?tab=kb&amp;article={e(a['id'])}">
        <h3>{e(a['title'])}{' <span class="pill tiny">suggested</span>'
                            if a['id'] in suggested else ''}</h3>
        <p>{e(a['summary'])}</p>
      </a>""" for a in results) or '<p class="empty">Nothing matched.</p>'

    return f"""
<div class="panel">
  <div class="panel-head"><h2>Knowledge base</h2>
    <span class="muted">{len(kb.all_articles())} articles</span></div>
  <form class="kbsearch" method="get">
    <input type="hidden" name="tab" value="kb">
    <input name="q" value="{e(query)}" placeholder="Search SOPs and troubleshooting guides…">
    <button class="btn small" type="submit">Search</button>
  </form>
  <div class="kb-grid">{cards}</div>
</div>"""


def _tab_resolve(scenario: dict, attempt, draft: dict) -> str:
    return f"""
<div class="panel">
  <div class="panel-head"><h2>Resolve the ticket</h2>
    <span class="muted">Submitting closes the attempt and runs the assessment.</span></div>
  <form class="resolve-form" method="post" action="/submit">
    <input type="hidden" name="attempt_id" value="{attempt['id']}">
    <label>What did you find?
      <span class="hint">The evidence you gathered and what it told you.</span>
      <textarea name="diagnosis" rows="5" required>{e(draft.get('diagnosis', ''))}</textarea>
    </label>
    <label>Root cause
      <span class="hint">One or two sentences. The cause, not the symptom.</span>
      <textarea name="root_cause" rows="3" required>{e(draft.get('root_cause', ''))}</textarea>
    </label>
    <label>Resolution steps
      <span class="hint">What you changed, in order, and how you verified it.</span>
      <textarea name="resolution" rows="6" required>{e(draft.get('resolution', ''))}</textarea>
    </label>
    <label>Reply to {e(scenario['requester']['name'].split()[0])}
      <span class="hint">Plain language. What happened, what you did, what they
      need to do now.</span>
      <textarea name="customer_reply" rows="5" required>{e(draft.get('customer_reply', ''))}</textarea>
    </label>
    <div class="form-actions">
      <button class="btn primary" type="submit">Submit for assessment</button>
      <a class="btn ghost" href="?tab=ticket">Back to the ticket</a>
    </div>
  </form>
</div>"""


def render_workspace(ctx: dict, scenario: dict, attempt, state: dict,
                     tab: str, messages, actions, query: str = "",
                     article_id: str = "", notice: str = "") -> str:
    minutes = minutes_since(attempt["started_at"])
    performed = {row["action"] for row in actions}
    ai = ctx.get("ai", {})

    tabs = "".join(
        f'<a class="tab{" on" if key == tab else ""}" href="?id={attempt["id"]}'
        f'&amp;tab={key}" data-tab="{key}">{label}</a>'
        for key, label in TABS)

    panels = {
        "ticket": lambda: _tab_ticket(scenario, attempt, minutes),
        "chat": lambda: _tab_chat(scenario, attempt, messages, ai),
        "console": lambda: _tab_console(attempt, state, performed),
        "directory": lambda: _tab_directory(scenario),
        "kb": lambda: _tab_kb(scenario, query, article_id),
        "resolve": lambda: _tab_resolve(scenario, attempt, {}),
    }
    panel = panels.get(tab, panels["ticket"])()

    log_rows = "".join(
        f'<li><span class="t">{e(row["at"][11:16])}</span> '
        f'{e((tenant.action(row["action"]) or {}).get("label", row["action"]))}'
        f'{" <em>· changed tenant</em>" if tenant.is_mutating(row["action"]) else ""}</li>'
        for row in actions[-12:]) or '<li class="muted">No actions yet.</li>'

    over = minutes > scenario["sla_minutes"]
    body = f"""
{alert("info", e(notice)) if notice else ""}
<div class="workspace">
  <aside class="rail">
    <div class="rail-card">
      <p class="eyebrow">Working ticket</p>
      <h2>{e(attempt['ticket_no'])}</h2>
      <p class="rail-title">{e(scenario['title'])}</p>
      <div class="rail-meta">
        <span class="pill {PRIORITY_TONE.get(scenario['priority'], 'med')}">{e(scenario['priority'])}</span>
        <span class="pill ghost">{e(scenario['difficulty'])}</span>
      </div>
      <div class="timer {'over' if over else ''}" data-limit="{scenario['sla_minutes']}">
        <span class="num" id="elapsed" data-start="{e(attempt['started_at'])}">{minutes:.0f}m</span>
        <span class="muted small">of {scenario['sla_minutes']}m target</span>
      </div>
    </div>
    <div class="rail-card">
      <p class="eyebrow">Audit trail</p>
      <ul class="audit">{log_rows}</ul>
    </div>
    <div class="rail-card">
      <p class="eyebrow">Requester</p>
      <p class="rail-title">{e(scenario['requester']['name'])}</p>
      <p class="muted small">{e(scenario['requester']['title'])}<br>
        {e(scenario['requester']['department'])}</p>
    </div>
    <a class="btn ghost small block" href="/">Leave and pick another ticket</a>
  </aside>
  <section class="main">
    <nav class="tabs">{tabs}</nav>
    {panel}
  </section>
</div>"""
    return page(scenario["title"], body, dict(ctx, nav="queue"), wide=True)


# --------------------------------------------------------------------------- #
#  Assessment report
# --------------------------------------------------------------------------- #
def _bars(dimensions) -> str:
    out = []
    for d in dimensions:
        pct = d["score"] / 5 * 100
        tone = "ok" if d["score"] >= 4 else ("warn" if d["score"] >= 2.5 else "bad")
        detail = ""
        if d.get("rubric_score") is not None and d.get("ai_score") is not None:
            detail = (f'<span class="split">audit {d["rubric_score"]} · '
                      f'reviewer {d["ai_score"]}</span>')
        comment = f'<p class="dim-comment">{e(d["comment"])}</p>' if d.get("comment") else \
            f'<p class="dim-comment muted">{e(d.get("blurb", ""))}</p>'
        out.append(f"""
        <div class="dim">
          <div class="dim-head">
            <strong>{e(d['label'])}</strong>
            <span class="score {tone}">{d['score']}<span class="of">/5</span></span>
          </div>
          <div class="bar"><span class="fill {tone}" style="width:{pct:.0f}%"></span></div>
          <div class="dim-foot"><span class="muted small">weight {d['weight']}%</span>{detail}</div>
          {comment}
        </div>""")
    return "".join(out)


def _bullets(title: str, items, tone: str = "") -> str:
    if not items:
        return ""
    lis = "".join(f"<li>{e(i)}</li>" for i in items)
    return f'<div class="fb {tone}"><h3>{e(title)}</h3><ul>{lis}</ul></div>'


def render_report(ctx: dict, scenario: dict, attempt, evaluation,
                  submission) -> str:
    dimensions = json.loads(evaluation["dimensions"])
    feedback = json.loads(evaluation["feedback"])
    overall = evaluation["overall"]
    tone = "ok" if overall >= 70 else ("warn" if overall >= 50 else "bad")
    source_note = ("Assessed by " + e(evaluation["model"]) +
                   " against the built-in audit score.") if evaluation["source"] == "ai" \
        else "Scored by the built-in rubric (no API key configured)."

    senior = feedback.get("senior_approach")
    senior_html = (f'<div class="fb"><h3>How a senior would have worked it</h3>'
                   f"<p>{e(senior)}</p></div>") if senior else ""

    articles = "".join(
        f'<a class="kb-card" href="/kb?article={e(a)}"><h3>{e(kb.get(a)["title"])}</h3>'
        f'<p>{e(kb.get(a)["summary"])}</p></a>'
        for a in scenario.get("kb_articles", []) if kb.get(a))

    body = f"""
<div class="report-head {tone}">
  <div>
    <p class="eyebrow">{e(attempt['ticket_no'])} · {e(scenario['title'])}</p>
    <h1>{e(evaluation['verdict'])}</h1>
    <p class="muted">{source_note}</p>
  </div>
  <div class="bigscore {tone}"><span>{overall:.0f}</span><small>/100</small></div>
</div>

<div class="report-grid">
  <section class="panel">
    <div class="panel-head"><h2>Assessment</h2></div>
    <p class="lede">{e(feedback.get('summary', ''))}</p>
    {_bars(dimensions)}
  </section>

  <section class="panel">
    <div class="panel-head"><h2>Feedback</h2></div>
    {_bullets("What you did well", feedback.get("strengths"), "good")}
    {_bullets("What you missed", feedback.get("missed"), "bad")}
    {_bullets("Practice notes", feedback.get("notes"), "warn")}
    {senior_html}
    {_bullets("Work on next", feedback.get("next_steps"))}
  </section>
</div>

<section class="panel">
  <div class="panel-head"><h2>Ground truth</h2></div>
  <p><strong>Root cause:</strong> {e(scenario['root_cause'])}</p>
  <h3 class="sub">Your submission</h3>
  <dl class="kv">
    <div class="kv-row"><dt>Diagnosis</dt><dd>{e(submission['diagnosis'])}</dd></div>
    <div class="kv-row"><dt>Root cause</dt><dd>{e(submission['root_cause'])}</dd></div>
    <div class="kv-row"><dt>Resolution</dt><dd>{e(submission['resolution'])}</dd></div>
    <div class="kv-row"><dt>Reply sent</dt><dd>{e(submission['customer_reply'])}</dd></div>
  </dl>
</section>

{f'<section class="panel"><div class="panel-head"><h2>Read these next</h2></div>'
 f'<div class="kb-grid">{articles}</div></section>' if articles else ''}

<div class="form-actions">
  <form method="post" action="/attempt/new" class="inline">
    <input type="hidden" name="scenario_id" value="{e(scenario['id'])}">
    <input type="hidden" name="restart" value="1">
    <button class="btn primary" type="submit">Try this ticket again</button>
  </form>
  <a class="btn" href="/">Back to the queue</a>
</div>"""
    return page("Assessment", body, dict(ctx, nav="queue"))


# --------------------------------------------------------------------------- #
#  History, leaderboard, standalone KB
# --------------------------------------------------------------------------- #
def render_history(ctx: dict, rows) -> str:
    if not rows:
        items = '<p class="empty">No attempts yet. <a href="/">Pick a ticket →</a></p>'
    else:
        trs = []
        for row in rows:
            scenario = scenarios.get(row["scenario_id"])
            title = scenario["title"] if scenario else row["scenario_id"]
            score = f'{row["overall"]:.0f}' if row["overall"] is not None else "—"
            link = (f'<a class="btn small" href="/report?id={row["id"]}">Report</a>'
                    if row["overall"] is not None else
                    f'<a class="btn small" href="/workspace?id={row["id"]}">Resume</a>')
            trs.append(f"<tr><td><strong>{e(row['ticket_no'])}</strong></td>"
                       f"<td>{e(title)}</td><td>{e(row['status'])}</td>"
                       f"<td>{score}</td><td>{e(row['started_at'][:16])}</td>"
                       f"<td>{link}</td></tr>")
        items = (f'<div class="table-wrap"><table><thead><tr><th>Ticket</th>'
                 f"<th>Scenario</th><th>Status</th><th>Score</th><th>Started</th>"
                 f"<th></th></tr></thead><tbody>{''.join(trs)}</tbody></table></div>")

    body = f"""
<div class="page-head"><div><p class="eyebrow">Progress</p><h1>My attempts</h1></div></div>
{items}"""
    return page("My attempts", body, dict(ctx, nav="history"))


def render_leaderboard(ctx: dict, rows) -> str:
    trs = "".join(
        f'<tr><td>{i + 1}</td>'
        f'<td><a class="analyst-link" href="/analyst?name={urllib.parse.quote(r["learner"])}">'
        f'<strong>{e(r["learner"])}</strong></a></td>'
        f"<td>{r['solved']}</td><td>{r['avg_score']}</td><td>{r['best']:.0f}</td>"
        f"<td class='muted small'>{e((r['last_at'] or '')[:10])}</td>"
        f'<td><a class="btn small ghost" '
        f'href="/analyst?name={urllib.parse.quote(r["learner"])}">Feedback</a></td></tr>'
        for i, r in enumerate(rows))
    table = (f'<div class="table-wrap"><table><thead><tr><th>#</th><th>Analyst</th>'
             f"<th>Closed</th><th>Average</th><th>Best</th><th>Last</th><th></th>"
             f"</tr></thead><tbody>{trs}</tbody></table></div>") if rows else \
        '<p class="empty">Nobody has completed a ticket yet.</p>'
    body = f"""
<div class="page-head">
  <div><p class="eyebrow">Cohort</p><h1>Leaderboard</h1>
  <p class="muted">Select an analyst to see how each score was reached.</p></div>
</div>
{table}"""
    return page("Leaderboard", body, dict(ctx, nav="board"))


def _dimension_averages(dimensions) -> str:
    out = []
    for d in dimensions:
        pct = d["average"] / 5 * 100
        tone = "ok" if d["average"] >= 4 else ("warn" if d["average"] >= 2.5 else "bad")
        out.append(f"""
        <div class="dim">
          <div class="dim-head"><strong>{e(d['label'])}</strong>
            <span class="score {tone}">{d['average']}<span class="of">/5</span></span></div>
          <div class="bar"><span class="fill {tone}" style="width:{pct:.0f}%"></span></div>
          <p class="dim-comment muted">{e(d['blurb'])}</p>
        </div>""")
    return "".join(out)


def _attempt_feedback(row, scenario) -> str:
    """One assessed ticket, expanded: the score, why, and the coaching."""
    feedback = json.loads(row["feedback"] or "{}")
    dimensions = json.loads(row["dimensions"] or "[]")
    tone = "ok" if row["overall"] >= 70 else ("warn" if row["overall"] >= 50 else "bad")
    title = scenario["title"] if scenario else row["scenario_id"]

    chips = "".join(
        f'<span class="chip {"ok" if d["score"] >= 4 else ("warn" if d["score"] >= 2.5 else "off")}"'
        f' title="{e(d["blurb"])}">{e(d["label"])} {d["score"]}</span>'
        for d in dimensions)

    source = ("Reviewed by " + e(row["model"])) if row["source"] == "ai" \
        else "Scored by the built-in rubric"
    hints = (f" · {row['hints_used']} hint{'s' if row['hints_used'] != 1 else ''} used"
             if row["hints_used"] else "")

    senior = feedback.get("senior_approach")
    return f"""
    <details class="attempt">
      <summary>
        <span class="score {tone}">{row['overall']:.0f}</span>
        <span class="attempt-title">{e(title)}</span>
        <span class="pill ghost tiny">{e(row['verdict'])}</span>
        <span class="muted small">{e((row['submitted_at'] or '')[:10])}</span>
      </summary>
      <div class="attempt-body">
        <p class="muted small">{e(row['ticket_no'])} · {source}{hints}</p>
        <div class="chips">{chips}</div>
        <p class="lede">{e(feedback.get('summary', ''))}</p>
        {_bullets("What they did well", feedback.get("strengths"), "good")}
        {_bullets("What they missed", feedback.get("missed"), "bad")}
        {_bullets("Practice notes", feedback.get("notes"), "warn")}
        {f'<div class="fb"><h3>How a senior would have worked it</h3><p>{e(senior)}</p></div>'
         if senior else ''}
        {_bullets("Areas to improve", feedback.get("next_steps"))}
      </div>
    </details>"""


def render_analyst(ctx: dict, name: str, summary: dict, rows,
                   activity: dict, scenario_for, restricted: bool = False) -> str:
    if not summary.get("count"):
        body = f"""
<div class="page-head"><div><p class="eyebrow">Analyst</p><h1>{e(name)}</h1></div>
  <a class="btn small ghost" href="/leaderboard">← Leaderboard</a></div>
<p class="empty">No assessed attempts yet.</p>"""
        return page(name, body, dict(ctx, nav="board"))

    tone = "ok" if summary["average"] >= 70 else \
        ("warn" if summary["average"] >= 50 else "bad")

    if restricted:
        detail = alert("warn",
                       "Detailed feedback for this analyst is private. Scores and "
                       "rankings are shown; the written assessment is visible only "
                       "to them.")
    else:
        attempts = "".join(_attempt_feedback(r, scenario_for(r["scenario_id"]))
                           for r in rows)
        detail = f"""
<section class="panel">
  <div class="panel-head"><h2>Ticket by ticket</h2>
    <span class="muted small">Select a ticket to read the full assessment</span></div>
  {attempts}
</section>"""

    gaps = summary["recurring_gaps"]
    gap_html = ("".join(
        f'<li>{e(g["text"])} <span class="pill ghost tiny">{g["times"]}×</span></li>'
        for g in gaps)) if gaps else \
        '<li class="muted">No gap has recurred across attempts.</li>'

    body = f"""
<div class="page-head">
  <div><p class="eyebrow">Analyst</p><h1>{e(name)}</h1>
    <p class="muted">{e(summary['headline'])}</p></div>
  <a class="btn small ghost" href="/leaderboard">← Leaderboard</a>
</div>

<div class="report-head {tone}">
  <div class="stat-row">
    <div class="stat"><span class="num">{summary['average']:.0f}</span>
      <span class="label">Average</span></div>
    <div class="stat"><span class="num">{summary['count']}</span>
      <span class="label">Closed</span></div>
    <div class="stat"><span class="num">{summary['best']:.0f}</span>
      <span class="label">Best</span></div>
    <div class="stat"><span class="num">{summary['worst']:.0f}</span>
      <span class="label">Lowest</span></div>
    <div class="stat"><span class="num">{activity['actions']}</span>
      <span class="label">Actions run</span></div>
    <div class="stat"><span class="num">{activity['questions']}</span>
      <span class="label">Questions asked</span></div>
  </div>
</div>

<div class="report-grid">
  <section class="panel">
    <div class="panel-head"><h2>Where the score comes from</h2>
      <span class="muted small">Averaged across {summary['count']} ticket(s)</span></div>
    {_dimension_averages(summary['dimensions'])}
  </section>

  <section class="panel">
    <div class="panel-head"><h2>Coaching picture</h2></div>
    <div class="fb"><h3>Trend</h3><p>{e(summary['trend'])}</p></div>
    <div class="fb good"><h3>Strongest</h3>
      <p>{e(summary['strongest']['label'])} — {summary['strongest']['average']}/5.
      {e(summary['strongest']['blurb'])}</p></div>
    <div class="fb bad"><h3>Needs most work</h3>
      <p>{e(summary['weakest']['label'])} — {summary['weakest']['average']}/5.
      {e(summary['weakest']['blurb'])}</p></div>
    <div class="fb warn"><h3>Recurring gaps</h3><ul>{gap_html}</ul></div>
  </section>
</div>

{detail}"""
    return page(name, body, dict(ctx, nav="board"))


def render_kb_index(ctx: dict, query: str, results) -> str:
    cards = "".join(f"""
      <a class="kb-card" href="/kb?article={e(a['id'])}">
        <h3>{e(a['title'])}</h3><p>{e(a['summary'])}</p></a>""" for a in results) \
        or '<p class="empty">Nothing matched.</p>'
    body = f"""
<div class="page-head">
  <div><p class="eyebrow">Documentation station</p><h1>Knowledge base</h1></div>
  <form class="kbsearch" method="get" action="/kb">
    <input name="q" value="{e(query)}" placeholder="Search…">
    <button class="btn small" type="submit">Search</button>
  </form>
</div>
<div class="kb-grid">{cards}</div>"""
    return page("Knowledge base", body, dict(ctx, nav="kb"))


def render_article(ctx: dict, article: dict) -> str:
    tags = "".join(f'<span class="pill ghost tiny">{e(t)}</span>' for t in article["tags"])
    source = (f'<p class="muted small">Reference: {e(article["source"])}</p>'
              if article["source"] else "")
    body = f"""
<div class="page-head">
  <div><p class="eyebrow">Knowledge base</p><h1>{e(article['title'])}</h1>{source}</div>
  <a class="btn small ghost" href="/kb">← All articles</a>
</div>
<div class="tags">{tags}</div>
<article class="article panel">{kb.render(article['body'])}</article>"""
    return page(article["title"], body, dict(ctx, nav="kb"))


def render_message(ctx: dict, title: str, message: str, code: int = 404) -> str:
    body = f"""
<section class="panel narrow">
  <div class="panel-head"><h2>{e(title)}</h2></div>
  <p>{e(message)}</p>
  <div class="form-actions"><a class="btn" href="/">← Back to the queue</a></div>
</section>"""
    return page(title, body, ctx)


DIMENSION_LABELS = {d["id"]: d["label"] for d in grading.DIMENSIONS}
