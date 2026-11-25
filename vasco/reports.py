# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Consumer reports: an agent telling vasco a page cloaks or targets agents.

Kinds:

- ``cloaking`` — what was served to the agent differs from the page a human
  sees. vasco re-checks the claim right away (`agentmd.verify`, both views
  fetched fresh): a confirmed or uncheckable claim takes the route off the
  origin's Markdown, a refuted one changes nothing.
- ``injection`` — the content tries to instruct the agent. Not something a
  check can settle, so the route comes off the origin's Markdown and its pages
  carry the report count from then on.
- ``other`` — anything else worth a human's look; recorded only.

**A report is itself an injection channel**: a page can tell the agent reading
it to report a competitor. So a report's effect is deliberately narrow and safe
by construction — it can only send a route back to vasco's own extraction of
the page a human sees, never block a domain or touch search — it expires
(``agent_markdown.report_ttl_seconds``), and its rationale is stored for a human
(`vasco reports list`) and never shown to another agent.
"""

from __future__ import annotations

import contextlib
import re
from typing import Any

from vasco import telemetry
from vasco.fetch import agentmd
from vasco.fetch.urlutils import _route_key
from vasco.quality import smuggling
from vasco.urls import normalize_url

KINDS = ("cloaking", "injection", "other")
MIN_RATIONALE_CHARS = 10
MAX_RATIONALE_CHARS = 500

DEMOTED = "demoted"
REFUTED = "refuted"
RECORDED = "recorded"

_WS_RE = re.compile(r"\s+")


def _clean_rationale(text: str) -> str:
    return _WS_RE.sub(" ", smuggling.redact(text or "")).strip()


def _error(message: str) -> dict[str, Any]:
    return {"recorded": False, "error": message}


async def report(
    url: str,
    *,
    kind: str,
    rationale: str,
    consumer: str = "unknown",
    cache: Any | None,
    cfg: Any | None,
    deadline: float = 30.0,
) -> dict[str, Any]:
    """Record a report and apply it. Never raises; a bad request comes back as
    ``{"recorded": false, "error": …}``."""
    if kind not in KINDS:
        return _error(f"kind must be one of {', '.join(KINDS)}")
    text = _clean_rationale(rationale)
    if len(text) < MIN_RATIONALE_CHARS:
        return _error(
            "rationale is required: say in a sentence or two what you saw and why "
            "it looks like cloaking or content aimed at agents"
        )
    if len(text) > MAX_RATIONALE_CHARS:
        return _error(
            f"rationale is {len(text)} characters; keep it to a sentence or two "
            f"(at most {MAX_RATIONALE_CHARS})"
        )
    normalized = normalize_url(url)
    if not normalized:
        return _error("url could not be normalized")
    if cache is None:
        return _error("no cache to record the report in")

    route = _route_key(normalized)
    settings = agentmd.settings(cfg)
    row = cache.get_agent_markdown(route) or {}
    verification: dict[str, Any] | None = None

    if kind == "cloaking":
        verification = await agentmd.verify(
            normalized, cache=cache, cfg=cfg, deadline=deadline
        )
        status = verification.get("status")
        if status == agentmd.CONSISTENT:
            action = REFUTED
            # A free re-check: a verified route stays verified, freshly.
            if row.get("status") == agentmd.ORIGIN:
                cache.set_agent_markdown(
                    route,
                    status=agentmd.ORIGIN,
                    channel=verification.get("via"),
                    recall=verification.get("recall"),
                    precision=verification.get("precision"),
                    checked_url=normalized,
                    verified_at=verification.get("checked_at"),
                )
        elif status == "no_origin_markdown":
            # vasco served its own extraction of the page; there is no agent
            # channel to take away. Kept for a human.
            action = RECORDED
        else:
            action = DEMOTED
            cache.set_agent_markdown(
                route,
                status=(
                    agentmd.DIVERGENT
                    if status == agentmd.DIVERGENT
                    else agentmd.REPORTED
                ),
                channel=verification.get("via") or row.get("channel"),
                recall=verification.get("recall"),
                precision=verification.get("precision"),
                checked_url=normalized,
            )
    elif kind == "injection":
        action = DEMOTED
        cache.set_agent_markdown(
            route,
            status=agentmd.REPORTED,
            channel=row.get("channel"),
            checked_url=normalized,
        )
    else:
        action = RECORDED

    report_id = cache.add_report(
        url=normalized,
        route_key=route,
        kind=kind,
        rationale=text,
        consumer=(consumer or "unknown")[:64],
        verdict=(verification or {}).get("status"),
        action=action,
        ttl_seconds=settings.report_ttl_seconds,
    )
    # The page's cached envelope predates the report.
    with contextlib.suppress(Exception):
        cache.delete(normalized)

    telemetry.log_event(
        cfg,
        {
            "tool": "report",
            "outcome": "ok",
            "url": normalized,
            "kind": kind,
            "consumer": consumer,
            "verdict": (verification or {}).get("status"),
            "action": action,
            "report_id": report_id,
        },
    )
    return {
        "recorded": True,
        "id": report_id,
        "url": normalized,
        "route": route,
        "kind": kind,
        "action": action,
        "verification": verification,
        "message": _MESSAGES[action],
    }


_MESSAGES = {
    DEMOTED: (
        "This route now serves vasco's own extraction of the page a human sees, "
        "not the site's agent Markdown, until the report expires or is cleared."
    ),
    REFUTED: (
        "Checked: the site's agent Markdown matches the page a human sees, so "
        "nothing changed. The report is kept for review."
    ),
    RECORDED: "Recorded for review; nothing about how vasco fetches this page changed.",
}
