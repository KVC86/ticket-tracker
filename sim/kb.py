"""Knowledge base: the documentation station.

Articles live in `kb/*.md` with a small frontmatter block. They are the SOPs a
learner is expected to consult before touching the tenant — opening the right
one is itself part of the assessment, so which articles were read is recorded.

The Markdown renderer here covers only what the articles use (headings, lists,
fenced code, tables, bold, inline code, links). Everything is escaped before any
markup is applied, so article text can never inject HTML.
"""

import html
import re
from functools import lru_cache

from . import config

_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)


def _parse_frontmatter(text: str):
    match = _FRONTMATTER.match(text)
    if not match:
        return {}, text
    meta = {}
    for line in match.group(1).splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            value = [v.strip() for v in value[1:-1].split(",") if v.strip()]
        meta[key.strip()] = value
    return meta, text[match.end():]


@lru_cache(maxsize=1)
def _load_all() -> dict:
    out = {}
    if not config.KB_DIR.is_dir():
        return out
    for path in sorted(config.KB_DIR.glob("*.md")):
        meta, body = _parse_frontmatter(path.read_text(encoding="utf-8"))
        article_id = meta.get("id") or path.stem
        out[article_id] = {
            "id": article_id,
            "title": meta.get("title", article_id),
            "summary": meta.get("summary", ""),
            "tags": meta.get("tags", []) if isinstance(meta.get("tags"), list) else [],
            "source": meta.get("source", ""),
            "body": body,
        }
    return out


def reload() -> None:
    _load_all.cache_clear()


def all_articles() -> list:
    return sorted(_load_all().values(), key=lambda a: a["title"])


def get(article_id: str):
    return _load_all().get(article_id)


def search(query: str) -> list:
    """Rank by where the term hits: title beats tags beats body.

    Deliberately simple. A learner who searches "quarantine" should find the
    quarantine article; nobody is served by pretending this is a search engine.
    """
    q = query.strip().lower()
    if not q:
        return all_articles()
    terms = [t for t in re.split(r"\s+", q) if t]
    scored = []
    for article in _load_all().values():
        title = article["title"].lower()
        tags = " ".join(article["tags"]).lower()
        body = article["body"].lower()
        score = 0
        for term in terms:
            if term in title:
                score += 10
            if term in tags:
                score += 5
            if term in article["summary"].lower():
                score += 3
            score += min(body.count(term), 5)
        if score:
            scored.append((score, article))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["title"]))
    return [article for _, article in scored]


# --------------------------------------------------------------------------- #
#  Markdown → HTML (escape first, then add the markup we support)
# --------------------------------------------------------------------------- #
def _inline(text: str) -> str:
    out = html.escape(text, quote=False)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", out)
    # Links are rendered as text plus a visible URL: articles cite Microsoft
    # Learn, and a learner should be able to read the destination.
    out = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
                 r'<a href="\2" rel="noopener noreferrer" target="_blank">\1</a>', out)
    return out


def render(markdown: str) -> str:
    lines = markdown.splitlines()
    html_out, i = [], 0
    list_open = None

    def close_list():
        nonlocal list_open
        if list_open:
            html_out.append(f"</{list_open}>")
            list_open = None

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if stripped.startswith("```"):
            close_list()
            i += 1
            buf = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1
            html_out.append("<pre><code>" + html.escape("\n".join(buf)) + "</code></pre>")
            continue

        if not stripped:
            close_list()
            i += 1
            continue

        heading = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if heading:
            close_list()
            level = len(heading.group(1)) + 1  # article body starts at <h2>
            html_out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
            i += 1
            continue

        if stripped.startswith("> "):
            close_list()
            html_out.append(f"<blockquote>{_inline(stripped[2:])}</blockquote>")
            i += 1
            continue

        if stripped.startswith("|") and i + 1 < len(lines) and set(lines[i + 1].strip()) <= set("|-: "):
            close_list()
            header = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            head = "".join(f"<th>{_inline(c)}</th>" for c in header)
            body = "".join(
                "<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in row) + "</tr>"
                for row in rows
            )
            html_out.append(f'<div class="table-wrap"><table><thead><tr>{head}</tr>'
                            f"</thead><tbody>{body}</tbody></table></div>")
            continue

        bullet = re.match(r"^[-*]\s+(.*)$", stripped)
        numbered = re.match(r"^\d+[.)]\s+(.*)$", stripped)
        if bullet or numbered:
            want = "ul" if bullet else "ol"
            if list_open != want:
                close_list()
                html_out.append(f"<{want}>")
                list_open = want
            html_out.append(f"<li>{_inline((bullet or numbered).group(1))}</li>")
            i += 1
            continue

        close_list()
        html_out.append(f"<p>{_inline(stripped)}</p>")
        i += 1

    close_list()
    return "\n".join(html_out)
