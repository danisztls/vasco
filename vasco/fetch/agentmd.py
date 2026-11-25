# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Origin Markdown: the Markdown a site publishes for agents.

Sites offer it four ways, all tried here over plain HTTP with the honest UA
(the `agent` header profile — a channel built for agents gains nothing from a
browser disguise):

- ``accept``: the page URL answered with ``Content-Type: text/markdown`` when
  asked for it in ``Accept`` (Cloudflare's Markdown for Agents, docs platforms).
- ``link_alternate``: the page's ``<link rel="alternate" type="text/markdown">``.
- ``llmstxt_index``: the page's ``.md`` link in the site's /llms.txt.
- ``md_suffix``: the llms.txt proposal's ``page.md`` twin.

**Cloaking is the risk.** Content served only to agents is a channel the site
controls and a human never sees, so it can differ from the page — and it is a
natural place for instructions aimed at the agent. So origin Markdown is served
in place of vasco's own extraction only after it has been *checked against the
human view*: the page's HTML (as the normal chain fetched it) and vasco's
extraction of it. Two scores, over sets of word tokens:

- ``recall`` — the share of the extraction's words found in the Markdown (did
  it keep the page's content?);
- ``precision`` — the share of the Markdown's words found anywhere in the
  page's visible text and metadata (did it add content the page doesn't have?);

plus ``novel_lines``, lines of the Markdown with almost none of their words on
the page — a short injected instruction hides inside a long document's set
precision, but not line by line. The thresholds are initial guesses, not
calibrated against a corpus yet.

What a route learned lives in the cache's ``route_agent_markdown`` table (see
`Cache.set_agent_markdown`), so a route is probed once and a verified channel is
then fetched directly, without the HTML, until its check expires
(``agent_markdown.reverify_seconds``).

The probes call the network seam module-qualified (``core._http_fetch``), so a
test's monkeypatch of ``vasco.fetch.core._http_fetch`` covers them.
"""

from __future__ import annotations

import asyncio
import contextlib
import html as html_mod
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from vasco import io as io_mod
from vasco import map as map_mod
from vasco import quality as quality_mod
from vasco.config import AgentMarkdownCfg, QualityCfg
from vasco.converters import convert
from vasco.envelope import (
    SOURCE_ORIGIN,
    provenance,
    success_envelope,
)
from vasco.urls import normalize_url, registered_domain

from . import core
from .phases import _ms_since, _Phases
from .urlutils import _content_type, _is_plaintext_response, _route_key

# Channels, in the order a discovery prefers them: the page URL's own Markdown
# representation first, then what the page or the site's index points at, then
# the guessed twin.
ACCEPT = "accept"
LINK_ALTERNATE = "link_alternate"
LLMSTXT_INDEX = "llmstxt_index"
MD_SUFFIX = "md_suffix"

# Route states (`route_agent_markdown.status`).
ORIGIN = "origin"
NONE = "none"
DIVERGENT = "divergent"
UNVERIFIED = "unverified"
REPORTED = "reported"

# Verification verdicts.
CONSISTENT = "consistent"

_MARKDOWN_TYPES = frozenset({"text/markdown", "text/x-markdown"})
_MIN_WORDS = 10
_MAX_BODY_CHARS = 2_000_000
_HEAD_SCAN_CHARS = 200_000
_MIN_PROBE_SECONDS = 1.0

# The check (see module docstring). Below these the human view is too thin to
# say anything; above them a mismatch is called.
_MIN_HUMAN_TOKENS = 30
_MIN_ORIGIN_TOKENS = 10
_MIN_RECALL = 0.5
_MIN_PRECISION = 0.7
_NOVEL_LINE_TOKENS = 6  # a line needs this many words to be judged
_NOVEL_LINE_MAX_SEEN = 0.3  # at most this share of its words on the page
_NOVEL_LINES_ALLOWED = 2  # absolute floor before the share below applies
_NOVEL_LINES_SHARE = 0.05

# Domain-level memos in the cache's adapter_probe table.
_PROBE_ACCEPT = "md_accept"
_PROBE_LLMSTXT = "llmstxt"
_PROBE_MAX_AGE = 7 * 86400


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(
    r"""([a-zA-Z_:][-\w:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))"""
)


def _attrs(tag: str) -> dict[str, str]:
    return {
        m.group(1).lower(): html_mod.unescape(
            m.group(2) or m.group(3) or m.group(4) or ""
        )
        for m in _ATTR_RE.finditer(tag)
    }


def _same_site(a: str, b: str) -> bool:
    ra, rb = registered_domain(a), registered_domain(b)
    return bool(ra) and ra == rb


def find_alternate(html: str, page_url: str) -> str | None:
    """The page's declared Markdown alternate, resolved and same-site, or None.

    A cross-site alternate is ignored: a page pointing agents at another site's
    text is exactly the substitution this module exists to keep honest.
    """
    for tag in _LINK_TAG_RE.findall((html or "")[:_HEAD_SCAN_CHARS]):
        attrs = _attrs(tag)
        rels = attrs.get("rel", "").lower().split()
        mime = attrs.get("type", "").split(";")[0].strip().lower()
        href = attrs.get("href", "").strip()
        if "alternate" not in rels or mime not in _MARKDOWN_TYPES or not href:
            continue
        try:
            target = urljoin(page_url, href)
        except ValueError:
            continue
        if urlsplit(target).scheme in ("http", "https") and _same_site(
            target, page_url
        ):
            return target
    return None


def md_suffix_url(url: str) -> str | None:
    """The page's ``.md`` twin per the llms.txt proposal, or None.

    ``/a/b`` → ``/a/b.md``, ``/a/b.html`` → ``/a/b.html.md``, ``/a/`` →
    ``/a/index.md``. A URL with a query string is a dynamic page with no twin.
    """
    parts = urlsplit(url)
    if parts.query or parts.scheme not in ("http", "https"):
        return None
    path = parts.path or "/"
    if path.lower().endswith((".md", ".txt")):
        return None
    path = f"{path}index.md" if path.endswith("/") else f"{path}.md"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


_MD_LINK_RE = re.compile(r"\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")


def _page_forms(md_url: str) -> list[str]:
    """The page URLs a ``.md`` link in llms.txt can stand for."""
    parts = urlsplit(md_url)
    path = parts.path
    if not path.lower().endswith(".md"):
        return []
    stem = path[:-3]
    forms = [stem]
    if stem.endswith("/index"):
        forms.append(stem[: -len("index")])
    if stem.endswith("index") and stem.count("/") == 1:  # /index.md → /
        forms.append("/")
    return [urlunsplit((parts.scheme, parts.netloc, f, "", "")) for f in forms]


def llmstxt_lookup(body: str, page_url: str) -> str | None:
    """The ``.md`` link llms.txt gives for ``page_url``, or None."""
    want = normalize_url(page_url)
    if not want:
        return None
    for href in _MD_LINK_RE.findall(body or ""):
        try:
            target = urljoin(page_url, href)
        except ValueError:
            continue
        if not _same_site(target, page_url):
            continue
        for form in _page_forms(target):
            if normalize_url(form) == want:
                return target
    return None


_URL_RE = re.compile(r"https?://\S+")
_MD_LINK_TARGET_RE = re.compile(r"\]\([^)]*\)")
_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript|template)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
_TAG_RE = re.compile(r"<[^>]+>")
_META_CONTENT_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_WORD_RE = re.compile(r"[^\W\d_]{3,}")


def _tokens(text: str) -> set[str]:
    return set(_WORD_RE.findall((text or "").lower()))


def _markdown_text(md: str) -> str:
    """Markdown with link targets and bare URLs dropped: they're addresses, not
    text a human reads on the page, and would read as novel words."""
    return _URL_RE.sub(" ", _MD_LINK_TARGET_RE.sub("]", md or ""))


def _visible_text(html: str) -> str:
    """The page's text a human (or a search engine) can see: body text, the
    title and meta descriptions — a Markdown version's frontmatter usually
    carries those."""
    raw = html or ""
    extras = list(_TITLE_RE.findall(raw))
    for tag in _META_CONTENT_RE.findall(raw[:_HEAD_SCAN_CHARS]):
        content = _attrs(tag).get("content")
        if content:
            extras.append(content)
    body = _TAG_RE.sub(" ", _SCRIPT_STYLE_RE.sub(" ", raw))
    return html_mod.unescape(" ".join([body, *extras]))


@dataclass(frozen=True)
class Check:
    """The result of comparing origin Markdown against the human view."""

    verdict: str  # consistent | divergent | unverified
    recall: float | None = None
    precision: float | None = None
    novel_lines: int | None = None

    def report(self) -> dict[str, Any]:
        out: dict[str, Any] = {"status": self.verdict}
        if self.recall is not None:
            out["recall"] = round(self.recall, 3)
            out["precision"] = round(self.precision or 0.0, 3)
            out["novel_lines"] = self.novel_lines
        return out


def compare(origin_md: str, *, extracted_md: str, html: str) -> Check:
    """Check origin Markdown against what a human sees (see module docstring)."""
    human = _tokens(_markdown_text(extracted_md))
    origin = _tokens(_markdown_text(origin_md))
    if len(human) < _MIN_HUMAN_TOKENS or len(origin) < _MIN_ORIGIN_TOKENS:
        return Check(UNVERIFIED)
    visible = _tokens(_visible_text(html)) | human
    recall = len(human & origin) / len(human)
    precision = len(origin & visible) / len(origin)

    judged = novel = 0
    for line in _markdown_text(origin_md).splitlines():
        words = _WORD_RE.findall(line.lower())
        if len(words) < _NOVEL_LINE_TOKENS:
            continue
        judged += 1
        seen = sum(1 for w in words if w in visible) / len(words)
        if seen <= _NOVEL_LINE_MAX_SEEN:
            novel += 1
    novel_limit = max(_NOVEL_LINES_ALLOWED, int(judged * _NOVEL_LINES_SHARE))

    ok = recall >= _MIN_RECALL and precision >= _MIN_PRECISION and novel <= novel_limit
    return Check(CONSISTENT if ok else DIVERGENT, recall, precision, novel)


_FRONTMATTER_TITLE_RE = re.compile(
    r"\A---\s*\n(?:.*\n)*?title:\s*[\"']?(.+?)[\"']?\s*\n(?:.*\n)*?---", re.MULTILINE
)
_H1_RE = re.compile(r"^#\s+(.+?)\s*#*\s*$", re.MULTILINE)


def markdown_title(md: str) -> str | None:
    """The document's title: its frontmatter ``title:``, else its first H1."""
    m = _FRONTMATTER_TITLE_RE.search(md or "")
    if m:
        return m.group(1).strip() or None
    m = _H1_RE.search(md or "")
    return m.group(1).strip() if m else None


def valid_markdown(
    body: str, status: int, headers: dict[str, str], *, page_url: str, strict: bool
) -> bool:
    """Whether a probe's answer is a Markdown document for this page.

    ``strict`` (the ``accept`` channel) requires a Markdown content type: the
    common answer to that request is the same HTML page, which says nothing.
    The other channels also take ``text/plain``, but never a body that sniffs as
    HTML (a catch-all 200 page). The final URL must stay on the page's site.
    """
    if status != 200 or not body or len(body) > _MAX_BODY_CHARS:
        return False
    final = headers.get("_url_final") or page_url
    if not _same_site(final, page_url):
        return False
    ctype = _content_type(headers, "")
    if strict and ctype not in _MARKDOWN_TYPES:
        return False
    if not _is_plaintext_response(ctype, body):
        return False
    return len(body.split()) >= _MIN_WORDS


# ---------------------------------------------------------------------------
# Route state
# ---------------------------------------------------------------------------


def settings(cfg: Any | None) -> AgentMarkdownCfg:
    found = getattr(cfg, "agent_markdown", None) if cfg is not None else None
    return found if isinstance(found, AgentMarkdownCfg) else AgentMarkdownCfg()


def enabled_for(url: str, cfg: Any | None) -> bool:
    """The global switch, then a ``domains:`` rule (exact host beats domain)."""
    if not settings(cfg).enabled:
        return False
    host = (urlsplit(url).hostname or "").lower()
    rd = registered_domain(url)
    rules = getattr(cfg, "domains", ()) or ()
    for want in (host, rd):
        for rule in rules:
            if want and rule.host == want:
                return bool(getattr(rule, "agent_markdown", True))
    return True


@dataclass(frozen=True)
class Plan:
    """What this fetch does about origin Markdown, from the route's row."""

    action: str  # fast | follow | discover | skip
    row: dict[str, Any] | None = None


def plan(route: str, cache: Any | None, cfg: Any | None) -> Plan:
    row = None
    if cache is not None and hasattr(cache, "get_agent_markdown"):
        try:
            row = cache.get_agent_markdown(route)
        except Exception:
            row = None
    if row is None:
        return Plan("discover")
    s = settings(cfg)
    now = int(time.time())
    status = row.get("status")
    updated = int(row.get("updated_at") or 0)
    if status == ORIGIN:
        if row.get("channel") == LINK_ALTERNATE:
            # Only the page's HTML says where its alternate is, so it is fetched
            # every time anyway — and then checking again costs nothing.
            return Plan("follow", row)
        verified = int(row.get("verified_at") or 0)
        if verified + s.reverify_seconds > now:
            return Plan("fast", row)
        return Plan("discover", row)
    ttl = s.report_ttl_seconds if status == REPORTED else s.relearn_seconds
    if updated + ttl > now:
        return Plan("skip", row)
    return Plan("discover", row)


def _learn(cache: Any | None, route: str, **fields: Any) -> None:
    if cache is not None and hasattr(cache, "set_agent_markdown"):
        with contextlib.suppress(Exception):
            cache.set_agent_markdown(route, **fields)


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------


async def _get(
    url: str, *, deadline_monotonic: float, cfg: Any | None, phases: _Phases
) -> tuple[str, int, dict[str, str]]:
    t0 = time.monotonic()
    try:
        return await core._http_fetch(
            url, deadline_monotonic=deadline_monotonic, cfg=cfg, profile="agent"
        )
    finally:
        phases.network_ms += _ms_since(t0)


async def _fetch_md(
    md_url: str,
    page_url: str,
    *,
    strict: bool,
    deadline_monotonic: float,
    cfg: Any | None,
    phases: _Phases,
) -> str | None:
    body, status, headers = await _get(
        md_url, deadline_monotonic=deadline_monotonic, cfg=cfg, phases=phases
    )
    if valid_markdown(body, status, headers, page_url=page_url, strict=strict):
        return body
    return None


async def _llmstxt_body(
    url: str,
    *,
    deadline_monotonic: float,
    cache: Any | None,
    cfg: Any | None,
    phases: _Phases,
) -> str | None:
    """The site's llms.txt (shared on-disk copy with `map`), or None.

    A definitive miss (the site answered: 4xx, a challenge, an HTML catch-all,
    empty) is memoized per host for a week, so later routes don't ask again.
    """
    host = (urlsplit(url).hostname or "").lower()
    if cache is not None and hasattr(cache, "get_probe"):
        with contextlib.suppress(Exception):
            if (
                cache.get_probe(_PROBE_LLMSTXT, host, max_age_seconds=_PROBE_MAX_AGE)
                is False
            ):
                return None
    parts = urlsplit(url)
    disk = map_mod._llmstxt_dir() / f"{host}.txt"
    with contextlib.suppress(OSError):
        if time.time() - disk.stat().st_mtime < map_mod._DISK_TTL_SECONDS:
            cached = disk.read_text(encoding="utf-8")
            if not map_mod._looks_like_html(cached):
                return cached
    body, status, _headers = await _get(
        f"{parts.scheme}://{parts.netloc}/llms.txt",
        deadline_monotonic=deadline_monotonic,
        cfg=cfg,
        phases=phases,
    )
    ok = (
        status == 200
        and bool(body.strip())
        and len(body) <= map_mod._MAX_BODY_BYTES
        and not map_mod._looks_like_html(body)
    )
    # The site answered (a 200 that isn't an llms.txt, a 4xx, a challenge), as
    # opposed to a network error or a 5xx, which say nothing lasting.
    definitive = status == 200 or 400 <= status < 500
    if definitive and cache is not None and hasattr(cache, "set_probe"):
        with contextlib.suppress(Exception):
            cache.set_probe(_PROBE_LLMSTXT, host, ok)
    if not ok:
        return None
    with contextlib.suppress(OSError):
        disk.parent.mkdir(parents=True, exist_ok=True)
        disk.write_text(body, encoding="utf-8")
    return body


async def _probe(
    channel: str,
    url: str,
    *,
    deadline_monotonic: float,
    cache: Any | None,
    cfg: Any | None,
    phases: _Phases,
) -> tuple[str, str] | None:
    """Try one URL-derivable channel. Returns ``(markdown, markdown_url)``."""
    if channel == ACCEPT:
        rd = registered_domain(url)
        if cache is not None and hasattr(cache, "get_probe"):
            with contextlib.suppress(Exception):
                if (
                    cache.get_probe(_PROBE_ACCEPT, rd, max_age_seconds=_PROBE_MAX_AGE)
                    is False
                ):
                    return None
        md = await _fetch_md(
            url,
            url,
            strict=True,
            deadline_monotonic=deadline_monotonic,
            cfg=cfg,
            phases=phases,
        )
        if cache is not None and hasattr(cache, "set_probe") and rd:
            with contextlib.suppress(Exception):
                cache.set_probe(_PROBE_ACCEPT, rd, md is not None)
        return (md, url) if md is not None else None
    if channel == LLMSTXT_INDEX:
        body = await _llmstxt_body(
            url,
            deadline_monotonic=deadline_monotonic,
            cache=cache,
            cfg=cfg,
            phases=phases,
        )
        md_url = llmstxt_lookup(body, url) if body else None
    elif channel == MD_SUFFIX:
        md_url = md_suffix_url(url)
    else:
        return None
    if md_url is None:
        return None
    md = await _fetch_md(
        md_url,
        url,
        strict=False,
        deadline_monotonic=deadline_monotonic,
        cfg=cfg,
        phases=phases,
    )
    return (md, md_url) if md is not None else None


def _probe_deadline(deadline_monotonic: float, cfg: Any | None) -> float | None:
    remaining = deadline_monotonic - time.monotonic()
    if remaining < _MIN_PROBE_SECONDS:
        return None
    return time.monotonic() + min(remaining, settings(cfg).budget_seconds)


# ---------------------------------------------------------------------------
# Envelopes
# ---------------------------------------------------------------------------


def origin_envelope(
    md: str,
    *,
    base: dict[str, Any],
    md_url: str,
    via: str,
    verification: dict[str, Any],
    page: dict[str, Any] | None,
    cfg: Any | None,
) -> dict[str, Any]:
    """A success envelope carrying origin Markdown.

    ``page`` is the extracted envelope when the HTML was fetched too: its
    metadata (byline, dates, image) is the page's and is kept; only the text is
    swapped. On the fast path there is no page, so the title comes from the
    Markdown.
    """
    _text, meta = convert.text_to_markdown(md, content_type="text/markdown")
    meta["warnings"] = [w for w in meta["warnings"] if w != "plaintext_passthrough"]
    meta["warnings"].append("origin_markdown")
    if page is not None:
        for key in (
            "title",
            "byline",
            "published",
            "modified",
            "language",
            "site_name",
            "image",
        ):
            meta[key] = page.get(key)
    meta["title"] = meta.get("title") or markdown_title(md)
    prov = provenance(SOURCE_ORIGIN, via, md_url)
    prov["verification"] = verification
    meta["provenance"] = prov
    quality_cfg = cfg.quality if cfg is not None else QualityCfg()
    if quality_cfg is not None:
        with contextlib.suppress(Exception):
            meta["quality"].update(
                quality_mod.score(
                    md,
                    url=base.get("url_final"),
                    cfg=quality_cfg,
                    existing_quality=meta.get("quality", {}),
                    metadata=meta,
                )
            )
    env_base = dict(base)
    env_base["content_type"] = "text/markdown"
    env_base["http_status"] = 200
    return success_envelope(
        base=env_base,
        markdown=md,
        metadata=meta,
        token_count_estimate=io_mod.estimate_tokens(md),
    )


def _annotate(
    page: dict[str, Any], note: dict[str, Any], warning: str | None
) -> dict[str, Any]:
    """Tell the consumer of an extracted envelope what happened to the origin's
    Markdown, so a rejected or unchecked one is visible, not silently dropped."""
    prov = dict(page.get("provenance") or {})
    prov["origin_markdown"] = note
    page["provenance"] = prov
    if warning:
        page.setdefault("warnings", []).append(warning)
    return page


# ---------------------------------------------------------------------------
# Entry points (called from `vasco.fetch._fetch_html_envelope`)
# ---------------------------------------------------------------------------


async def fast(
    url: str,
    row: dict[str, Any],
    *,
    base: dict[str, Any],
    deadline_monotonic: float,
    cache: Any | None,
    cfg: Any | None,
    phases: _Phases,
) -> dict[str, Any] | None:
    """Fetch a verified route's origin Markdown directly, skipping the HTML.

    Returns None when it no longer comes back (the caller runs the normal chain,
    whose discovery then re-learns the route).
    """
    probe_deadline = _probe_deadline(deadline_monotonic, cfg)
    if probe_deadline is None:
        return None
    channel = row.get("channel") or ""
    got = await _probe(
        channel,
        url,
        deadline_monotonic=probe_deadline,
        cache=cache,
        cfg=cfg,
        phases=phases,
    )
    if got is None:
        return None
    md, md_url = got
    verification = {
        "status": CONSISTENT,
        "scope": "route",
        "checked_at": row.get("verified_at"),
        "checked_url": row.get("checked_url"),
    }
    return origin_envelope(
        md,
        base=base,
        md_url=md_url,
        via=channel,
        verification=verification,
        page=None,
        cfg=cfg,
    )


async def discover(
    page_url: str,
    html: str,
    *,
    deadline_monotonic: float,
    cache: Any | None,
    cfg: Any | None,
    phases: _Phases,
) -> tuple[str, str, str] | None:
    """Find a page's origin Markdown. Returns ``(markdown, markdown_url, via)``.

    A declared alternate ends the search: the page said where its Markdown is.
    Otherwise the URL-derivable channels are tried together and the first in
    preference order wins.
    """
    alternate = find_alternate(html, page_url)
    if alternate is not None:
        md = await _fetch_md(
            alternate,
            page_url,
            strict=False,
            deadline_monotonic=deadline_monotonic,
            cfg=cfg,
            phases=phases,
        )
        if md is None:
            return None
        # An alternate at the URL's own twin is the derivable channel: learn
        # that, so later pages on the route skip the HTML.
        via = MD_SUFFIX if alternate == md_suffix_url(page_url) else LINK_ALTERNATE
        return md, alternate, via
    channels = (ACCEPT, LLMSTXT_INDEX, MD_SUFFIX)
    results = await asyncio.gather(
        *(
            _probe(
                ch,
                page_url,
                deadline_monotonic=deadline_monotonic,
                cache=cache,
                cfg=cfg,
                phases=phases,
            )
            for ch in channels
        ),
        return_exceptions=True,
    )
    for ch, res in zip(channels, results, strict=True):
        if isinstance(res, tuple):
            return res[0], res[1], ch
    return None


_RESCUE_REASON = "the page rendered no text to check it against"


async def rescue_empty(
    url: str,
    html: str,
    current: Plan,
    *,
    base: dict[str, Any],
    deadline_monotonic: float,
    cache: Any | None,
    cfg: Any | None,
    phases: _Phases,
) -> dict[str, Any] | None:
    """Serve the site's own Markdown for a page that rendered no text at all.

    A JavaScript-only page whose render came back empty (`EMPTY_BODY`) has no
    human view to check origin Markdown against, so it is served *unchecked*:
    ``verification.status`` is ``unverified`` with the reason, and the envelope
    warns ``origin_markdown_unverified``. That is no weaker than fetching a raw
    ``.md`` URL, which passes through unchecked too, and it beats an empty
    failure. Routes the check or a report has turned against (divergent,
    reported) and routes known to offer nothing are left failing.

    Learns ``unverified`` for an unknown route, which keeps its pages that do
    render on vasco's extraction while still letting the next empty one be
    rescued. A learned ``origin`` row is left alone. Returns None when there is
    nothing to serve.
    """
    row = current.row or {}
    if current.action == "skip" and row.get("status") != UNVERIFIED:
        return None
    probe_deadline = _probe_deadline(deadline_monotonic, cfg)
    if probe_deadline is None:
        return None
    page_url = base.get("url_final") or url
    found = await discover(
        page_url,
        html,
        deadline_monotonic=probe_deadline,
        cache=cache,
        cfg=cfg,
        phases=phases,
    )
    route = _route_key(url)
    if found is None:
        if not row:
            _learn(cache, route, status=NONE)
        return None
    md, md_url, via = found
    if row.get("status") != ORIGIN:
        _learn(cache, route, status=UNVERIFIED, channel=via, checked_url=page_url)
    envelope = origin_envelope(
        md,
        base=base,
        md_url=md_url,
        via=via,
        verification={
            "status": UNVERIFIED,
            "scope": "page",
            "reason": _RESCUE_REASON,
            "checked_at": int(time.time()),
        },
        page=None,
        cfg=cfg,
    )
    envelope["warnings"].append("origin_markdown_unverified")
    return envelope


async def after_extraction(
    url: str,
    page: dict[str, Any],
    html: str,
    current: Plan,
    *,
    base: dict[str, Any],
    deadline_monotonic: float,
    cache: Any | None,
    cfg: Any | None,
    phases: _Phases,
) -> dict[str, Any]:
    """Given the extracted envelope of a page, find and check its origin Markdown.

    Returns the envelope to serve: the origin's Markdown when it passed the
    check, else ``page`` annotated with what was found. Learns the outcome for
    the route.
    """
    route = _route_key(url)
    if current.action == "skip":
        row = current.row or {}
        if row.get("status") == NONE:
            return page  # nothing on offer is most of the web: say nothing
        return _annotate(
            page,
            {"status": row.get("status"), "checked_at": row.get("updated_at")},
            None,
        )
    probe_deadline = _probe_deadline(deadline_monotonic, cfg)
    if probe_deadline is None:
        return page

    page_url = page.get("url_final") or url
    if current.action == "follow" and find_alternate(html, page_url) is None:
        # A route learned on alternates, and this page declares none: nothing
        # to learn from one page without it.
        return page
    found = await discover(
        page_url,
        html,
        deadline_monotonic=probe_deadline,
        cache=cache,
        cfg=cfg,
        phases=phases,
    )

    now = int(time.time())
    if found is None:
        prior = current.row or {}
        still_verified = (
            prior.get("status") == ORIGIN
            and int(prior.get("verified_at") or 0) + settings(cfg).reverify_seconds
            > now
        )
        # One page missing from a verified route (not in llms.txt, no twin) says
        # nothing about the route's other pages.
        if not still_verified:
            _learn(cache, route, status=NONE)
        return page

    md, md_url, via = found
    check = compare(md, extracted_md=page.get("markdown") or "", html=html)
    note = {"url": md_url, "via": via, **check.report(), "checked_at": now}
    if check.verdict == CONSISTENT:
        _learn(
            cache,
            route,
            status=ORIGIN,
            channel=via,
            recall=check.recall,
            precision=check.precision,
            checked_url=page_url,
            verified_at=now,
        )
        verification = {**check.report(), "scope": "page", "checked_at": now}
        return origin_envelope(
            md,
            base=base,
            md_url=md_url,
            via=via,
            verification=verification,
            page=page,
            cfg=cfg,
        )
    status = DIVERGENT if check.verdict == DIVERGENT else UNVERIFIED
    _learn(
        cache,
        route,
        status=status,
        channel=via,
        recall=check.recall,
        precision=check.precision,
        checked_url=page_url,
    )
    warning = (
        "origin_markdown_divergent"
        if status == DIVERGENT
        else "origin_markdown_unverified"
    )
    return _annotate(page, note, warning)


async def verify(
    url: str, *, cache: Any | None, cfg: Any | None, deadline: float = 30.0
) -> dict[str, Any]:
    """Fetch both views of a page fresh and check them. Learns nothing.

    For a consumer's cloaking report: the verdict decides what the report does.
    Returns ``{"status": consistent|divergent|unverified|no_origin_markdown, …}``;
    a page the chain couldn't fetch is ``unverified`` with a ``reason``.
    """
    from vasco.envelope import base_envelope
    from vasco.errors import FailureReason

    from . import browser
    from .phases import _convert_html

    deadline_monotonic = time.monotonic() + max(0.0, float(deadline))
    phases = _Phases()
    base = base_envelope(
        url_requested=url,
        url_normalized=normalize_url(url),
        url_final=None,
        http_status=0,
        mode_used="http",
        content_type="text/html",
    )
    outcome = await core._do_fetch_html(
        url,
        base=base,
        mode="auto",
        deadline_monotonic=deadline_monotonic,
        cache=cache,
        cfg=cfg,
        phases=phases,
    )
    try:
        if outcome.reason != FailureReason.OK:
            return {
                "status": UNVERIFIED,
                "reason": f"page fetch failed: {outcome.reason}",
            }
        headers = outcome.headers if isinstance(outcome.headers, dict) else {}
        page_url = headers.get("_url_final") or url
        if outcome.meta is not None:
            extracted = outcome.markdown or ""
        else:
            extracted = _convert_html(outcome.html, page_url, phases)[0]
        found = await discover(
            page_url,
            outcome.html,
            deadline_monotonic=deadline_monotonic,
            cache=cache,
            cfg=cfg,
            phases=phases,
        )
        if found is None:
            return {"status": "no_origin_markdown"}
        md, md_url, via = found
        check = compare(md, extracted_md=extracted, html=outcome.html)
        return {
            **check.report(),
            "url": md_url,
            "via": via,
            "checked_at": int(time.time()),
        }
    finally:
        if outcome.browser_started:
            with contextlib.suppress(Exception):
                await browser.get_browser(cfg).close()


def annotate_reports(envelope: dict[str, Any], cache: Any | None) -> dict[str, Any]:
    """Add the route's live consumer reports to a success envelope.

    Only the counts per kind: a report's rationale is prose an agent wrote after
    reading the page, so it may carry the page's own injection, and is kept for
    a human to review (`vasco reports list`), never echoed to another agent.
    """
    if "failure" in envelope or cache is None or not hasattr(cache, "report_counts"):
        return envelope
    url = envelope.get("url_canonical") or envelope.get("url_requested") or ""
    try:
        counts = cache.report_counts(_route_key(url))
    except Exception:
        return envelope
    if counts:
        prov = dict(envelope.get("provenance") or {})
        prov["reports"] = counts
        envelope["provenance"] = prov
        warnings = envelope.setdefault("warnings", [])
        if "reported_content" not in warnings:
            warnings.append("reported_content")
    return envelope
