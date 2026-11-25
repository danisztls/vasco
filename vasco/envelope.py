# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The fetch envelope: the single contract every fetch path returns.

`fetch_one`, `extract`, `cache.get`, and every source adapter
(youtube / wikimedia / realestate / google_shopping) build their result through
the helpers here, so the envelope's shape lives in exactly one place. Adding a
field means editing this module only — plus the cache column mapping in
`vasco/cache.py`, which `tests/test_cache_roundtrip.py` enforces stays in sync.

`FetchEnvelope` documents the contract for type checkers and readers; it is
typing-only (no runtime cost). The builders below are the runtime source of
truth.
"""

from __future__ import annotations

import time
from typing import Any, TypedDict

from vasco.errors import FailureReason


def now_epoch() -> int:
    return int(time.time())


# A later fetch gets the cached block, even once someone has solved the captcha.
_CACHED_BLOCKS = frozenset(
    {FailureReason.BLOCKED_CAPTCHA, FailureReason.BLOCKED_CLOUDFLARE}
)
_REFRESH_HINT = (
    "This block stays cached for about an hour. To try again sooner, such as after "
    "someone solves the captcha, fetch with refresh=true."
)


class FetchEnvelope(TypedDict, total=False):
    # Identity / provenance — always present (set by ``base_envelope``).
    url_requested: str
    url_final: str
    url_canonical: str
    http_status: int
    mode_used: str
    fetched_at: int
    from_cache: bool
    cache_age_seconds: int
    content_type: str
    # Success content (set by ``success_envelope``).
    title: str | None
    byline: str | None
    published: str | None
    modified: str | None
    language: str | None
    site_name: str | None
    image: str | None
    word_count: int
    token_count_estimate: int
    quality: dict[str, Any]
    markdown: str
    warnings: list[str]
    # Where the content came from (see ``provenance``) — success only.
    provenance: dict[str, Any]
    # Failure (set by ``failure_envelope``, mutually exclusive with success).
    failure: dict[str, Any]


def base_envelope(
    *,
    url_requested: str,
    url_normalized: str | None,
    url_final: str | None,
    http_status: int,
    mode_used: str,
    content_type: str,
    fetched_at: int | None = None,
) -> dict[str, Any]:
    """The provenance fields shared by every envelope, success or failure."""
    return {
        "url_requested": url_requested,
        "url_final": url_final or url_requested,
        "url_canonical": url_normalized or url_requested,
        "http_status": http_status,
        "mode_used": mode_used,
        "fetched_at": fetched_at if fetched_at is not None else now_epoch(),
        "from_cache": False,
        "cache_age_seconds": 0,
        "content_type": content_type,
    }


# `provenance.source`: whether the text is what the origin served, verbatim
# (`origin`), what vasco extracted from what it served (`extracted`), or what a
# source adapter structured out of the origin's data (`adapter`). `via` names the
# channel or the converter; `url` is where the content actually came from.
SOURCE_ORIGIN = "origin"
SOURCE_EXTRACTED = "extracted"
SOURCE_ADAPTER = "adapter"


def provenance(source: str, via: str, url: str | None = None) -> dict[str, Any]:
    """The envelope's ``provenance`` block.

    Tells the consumer who wrote the text it is reading. Content the origin
    served verbatim (a raw ``.md``, Markdown a site publishes for agents) is the
    site's own words and may differ from what a human sees on the page; content
    vasco extracted is derived from the page itself.
    """
    return {"source": source, "via": via, "url": url}


def success_envelope(
    *,
    base: dict[str, Any],
    markdown: str,
    metadata: dict[str, Any],
    token_count_estimate: int,
) -> dict[str, Any]:
    """A success envelope. Every content key is always present (defaulting to
    ``None``/empty), so callers cannot silently omit one.

    ``metadata["provenance"]`` defaults to an adapter-built block; the core fetch
    path's converters set their own. A provenance without a ``url`` gets the
    envelope's ``url_final``.
    """
    env = dict(base)
    prov = dict(
        metadata.get("provenance")
        or provenance(SOURCE_ADAPTER, base.get("mode_used") or "adapter")
    )
    if not prov.get("url"):
        prov["url"] = base.get("url_final")
    env.update(
        {
            "title": metadata.get("title"),
            "byline": metadata.get("byline"),
            "published": metadata.get("published"),
            "modified": metadata.get("modified"),
            "language": metadata.get("language"),
            "site_name": metadata.get("site_name"),
            "image": metadata.get("image"),
            "word_count": metadata.get("word_count", 0),
            "token_count_estimate": token_count_estimate,
            "quality": metadata.get("quality", {}),
            "markdown": markdown,
            "warnings": list(metadata.get("warnings", [])),
            "provenance": prov,
        }
    )
    return env


def metadata_view(env: dict[str, Any]) -> dict[str, Any]:
    """An envelope without its content, for ``metadata_only`` triage.

    Adapters carry content in ``quality`` too (infoboxes, products, price history),
    so only its scalars and the slop ``signals`` stay.
    """
    view = {k: v for k, v in env.items() if k != "markdown"}
    quality = view.get("quality")
    if isinstance(quality, dict):
        view["quality"] = {
            k: v
            for k, v in quality.items()
            if k == "signals" or not isinstance(v, dict | list)
        }
    return view


def failure_envelope(
    *,
    base: dict[str, Any],
    reason: FailureReason,
    message: str,
    retry_after: int | None = None,
    partial_html: str | None = None,
    partial_markdown: str | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """A failure envelope. ``reason`` is a `FailureReason`; partial content (if
    any was recovered) is surfaced as ``markdown``."""
    env = dict(base)
    env["failure"] = {
        "reason": str(reason),
        "retry_after_seconds": retry_after,
        "message": message,
    }
    if reason in _CACHED_BLOCKS:
        env["failure"]["hint"] = _REFRESH_HINT
    env["markdown"] = partial_markdown or partial_html or ""
    env["warnings"] = list(warnings or [])
    return env
