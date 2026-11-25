# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path

from .urls import normalize_url, registered_domain

_SCHEMA = """
CREATE TABLE IF NOT EXISTS fetch_cache (
  url            TEXT PRIMARY KEY,
  final_url      TEXT,
  canonical_url  TEXT,
  title          TEXT,
  byline         TEXT,
  published      TEXT,
  modified       TEXT,
  language       TEXT,
  site_name      TEXT,
  image          TEXT,
  word_count     INTEGER,
  token_count    INTEGER,
  quality_json   TEXT,
  markdown       TEXT,
  warnings_json  TEXT,
  status         INTEGER,
  failure_reason TEXT,
  failure_json   TEXT,
  mode_used      TEXT,
  fetched_at     INTEGER,
  ttl_expires    INTEGER,
  content_type   TEXT,
  html_gz        BLOB,
  provenance_json TEXT
);

DROP TABLE IF EXISTS domain_strategy;
CREATE TABLE IF NOT EXISTS fetch_strategy (
  route_key       TEXT PRIMARY KEY,
  preferred_mode  TEXT,
  success_count   INTEGER DEFAULT 0,
  failure_count   INTEGER DEFAULT 0,
  last_updated    INTEGER
);

-- Per-domain adapter-applicability memo (e.g. "is this domain a Shopify store").
-- Keyed by (provider, registered_domain); `is_match` 1/0. Lets the auto-probe
-- adapters skip re-probing a domain across processes (CLI and vascod share this
-- file). `updated_at` drives a staleness TTL so a re-platformed site self-heals.
CREATE TABLE IF NOT EXISTS adapter_probe (
  provider    TEXT,
  domain      TEXT,
  is_match    INTEGER,
  updated_at  INTEGER,
  PRIMARY KEY (provider, domain)
);

-- Learned per-route HTTP header profile ("browser" default / "honest" minimal).
-- A second strategy dimension alongside fetch_strategy's starting tier, kept in
-- its own table so it never tangles with bump()'s preferred_mode logic. Written
-- only when the adaptive honest-header retry clears a WAF block on the http tier.
CREATE TABLE IF NOT EXISTS route_header_profile (
  route_key    TEXT PRIMARY KEY,
  profile      TEXT,
  updated_at   INTEGER
);

-- What a route learned about origin Markdown (Markdown the site publishes for
-- agents). `status`: origin (offered and it matched the human page) | none
-- (nothing offered) | divergent (offered, didn't match) | unverified (offered,
-- the human page was too thin to check) | reported (a consumer reported it).
-- `channel` is how it was obtained; `recall`/`precision` the last check's scores.
CREATE TABLE IF NOT EXISTS route_agent_markdown (
  route_key    TEXT PRIMARY KEY,
  status       TEXT,
  channel      TEXT,
  recall       REAL,
  precision    REAL,
  checked_url  TEXT,
  verified_at  INTEGER,
  updated_at   INTEGER
);

-- Consumers' reports of content that cloaks or targets agents. Kept for a human
-- to review; `action` is what the report did (demoted | refuted | recorded).
-- Not cache state: purge_domain leaves it alone.
CREATE TABLE IF NOT EXISTS content_report (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  url         TEXT,
  route_key   TEXT,
  domain      TEXT,
  kind        TEXT,
  rationale   TEXT,
  consumer    TEXT,
  verdict     TEXT,
  action      TEXT,
  created_at  INTEGER,
  expires_at  INTEGER
);
CREATE INDEX IF NOT EXISTS content_report_route ON content_report (route_key);
"""

# A probe verdict older than this is treated as unknown (re-probed), so a domain
# that migrates onto or off of a platform heals within the window without a
# manual cache purge.
_PROBE_TTL_SECONDS = 30 * 86400

# Columns added to fetch_cache after the initial release. `CREATE TABLE IF NOT
# EXISTS` never alters an existing table, so these are ALTERed onto older
# on-disk DBs at open time. Only ever add new, nullable columns here (with the
# matching column in _SCHEMA above) — the round-trip guard test in
# tests/test_cache_roundtrip.py fails CI if an envelope field has no column.
_FETCH_CACHE_ADDED_COLUMNS: dict[str, str] = {
    "modified": "TEXT",
    "image": "TEXT",
    "provenance_json": "TEXT",
}


def _default_cache_path() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(xdg) / "vasco" / "cache.db"


class Cache:
    def __init__(self, path: str | None = None) -> None:
        db_path = _default_cache_path() if path is None else Path(path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._path = db_path
        self._conn = sqlite3.connect(str(db_path), timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        with contextlib.suppress(sqlite3.DatabaseError):
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._ensure_columns()
        self._conn.commit()

    def _ensure_columns(self) -> None:
        """Back-fill columns added after a DB was first created."""
        existing = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(fetch_cache)")
        }
        for name, decl in _FETCH_CACHE_ADDED_COLUMNS.items():
            if name not in existing:
                self._conn.execute(f"ALTER TABLE fetch_cache ADD COLUMN {name} {decl}")

    def get(self, url: str) -> dict | None:
        normalized = normalize_url(url)
        cur = self._conn.execute(
            "SELECT * FROM fetch_cache WHERE url = ?", (normalized,)
        )
        row = cur.fetchone()
        if row is None:
            return None
        now = int(time.time())
        if row["ttl_expires"] is not None and row["ttl_expires"] < now:
            return None

        envelope: dict = {
            "url_requested": row["url"],
            "url_final": row["final_url"],
            "url_canonical": row["canonical_url"],
            "http_status": row["status"],
            "mode_used": row["mode_used"],
            "fetched_at": row["fetched_at"],
            "from_cache": True,
            "cache_age_seconds": max(0, now - (row["fetched_at"] or now)),
            "content_type": row["content_type"],
            "title": row["title"],
            "byline": row["byline"],
            "published": row["published"],
            "modified": row["modified"],
            "language": row["language"],
            "site_name": row["site_name"],
            "image": row["image"],
            "word_count": row["word_count"],
            "token_count_estimate": row["token_count"],
            "quality": json.loads(row["quality_json"]) if row["quality_json"] else {},
            "markdown": row["markdown"] or "",
            "warnings": json.loads(row["warnings_json"])
            if row["warnings_json"]
            else [],
        }
        if row["provenance_json"]:
            envelope["provenance"] = json.loads(row["provenance_json"])
        if row["failure_json"]:
            envelope["failure"] = json.loads(row["failure_json"])
        elif row["failure_reason"] and row["failure_reason"] != "ok":
            envelope["failure"] = {
                "reason": row["failure_reason"],
                "retry_after_seconds": None,
                "message": "",
            }
        return envelope

    def put(self, envelope: dict, *, ttl_seconds: int) -> None:
        url_requested = envelope.get("url_requested") or envelope.get("url_final") or ""
        normalized = normalize_url(url_requested)
        now = int(time.time())
        fetched_at = int(envelope.get("fetched_at") or now)
        ttl_expires = fetched_at + int(ttl_seconds)

        failure = envelope.get("failure")
        failure_reason = None
        failure_json = None
        if failure:
            failure_reason = failure.get("reason")
            failure_json = json.dumps(failure)

        self._conn.execute(
            """
            INSERT OR REPLACE INTO fetch_cache (
                url, final_url, canonical_url, title, byline, published, modified,
                language, site_name, image, word_count, token_count, quality_json,
                markdown, warnings_json, status, failure_reason,
                failure_json, mode_used, fetched_at, ttl_expires, content_type, html_gz,
                provenance_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                normalized,
                envelope.get("url_final"),
                envelope.get("url_canonical"),
                envelope.get("title"),
                envelope.get("byline"),
                envelope.get("published"),
                envelope.get("modified"),
                envelope.get("language"),
                envelope.get("site_name"),
                envelope.get("image"),
                envelope.get("word_count"),
                envelope.get("token_count_estimate"),
                json.dumps(envelope.get("quality", {}))
                if envelope.get("quality") is not None
                else None,
                envelope.get("markdown"),
                json.dumps(envelope.get("warnings", []))
                if envelope.get("warnings") is not None
                else None,
                envelope.get("http_status"),
                failure_reason,
                failure_json,
                envelope.get("mode_used"),
                fetched_at,
                ttl_expires,
                envelope.get("content_type"),
                envelope.get("html_gz"),
                json.dumps(envelope["provenance"])
                if envelope.get("provenance") is not None
                else None,
            ),
        )
        self._conn.commit()

    def get_strategy(self, route_key: str) -> str | None:
        cur = self._conn.execute(
            "SELECT preferred_mode FROM fetch_strategy WHERE route_key = ?",
            (route_key,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return row["preferred_mode"]

    def bump(self, route_key: str, *, mode: str, success: bool) -> None:
        """Update the per-route fetch strategy.

        `failure_count` tracks **consecutive failures of the preferred mode**.
        Any success resets it to 0. A failure on a non-preferred mode is
        recorded only via `success_count`/`last_updated` — it does not break
        a preferred-mode streak. Three consecutive preferred-mode failures
        flip preferred_mode (http<->browser) and reset failure_count.
        """
        now = int(time.time())
        cur = self._conn.execute(
            "SELECT preferred_mode, success_count, failure_count FROM fetch_strategy WHERE route_key = ?",
            (route_key,),
        )
        row = cur.fetchone()
        if row is None:
            self._conn.execute(
                """
                INSERT INTO fetch_strategy (route_key, preferred_mode, success_count, failure_count, last_updated)
                VALUES (?, ?, ?, ?, ?)
                """,
                (route_key, mode, 1 if success else 0, 0 if success else 1, now),
            )
            self._conn.commit()
            return

        preferred = row["preferred_mode"]
        success_count = row["success_count"] or 0
        failure_count = row["failure_count"] or 0

        if success:
            success_count += 1
            failure_count = 0
        elif mode == preferred:
            failure_count += 1
            if failure_count >= 3:
                preferred = "browser" if preferred == "http" else "http"
                failure_count = 0

        self._conn.execute(
            """
            UPDATE fetch_strategy
            SET preferred_mode = ?, success_count = ?, failure_count = ?, last_updated = ?
            WHERE route_key = ?
            """,
            (preferred, success_count, failure_count, now, route_key),
        )
        self._conn.commit()

    def get_header_profile(self, route_key: str) -> str | None:
        """Learned HTTP header profile for a route, or ``None`` if unlearned."""
        cur = self._conn.execute(
            "SELECT profile FROM route_header_profile WHERE route_key = ?",
            (route_key,),
        )
        row = cur.fetchone()
        return row["profile"] if row is not None else None

    def set_header_profile(self, route_key: str, profile: str) -> None:
        """Persist the learned header profile for a route (upsert)."""
        self._conn.execute(
            """
            INSERT OR REPLACE INTO route_header_profile (route_key, profile, updated_at)
            VALUES (?, ?, ?)
            """,
            (route_key, profile, int(time.time())),
        )
        self._conn.commit()

    def get_agent_markdown(self, route_key: str) -> dict | None:
        """The route's learned origin-Markdown row, or ``None`` if unlearned."""
        cur = self._conn.execute(
            "SELECT * FROM route_agent_markdown WHERE route_key = ?", (route_key,)
        )
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def set_agent_markdown(
        self,
        route_key: str,
        *,
        status: str,
        channel: str | None = None,
        recall: float | None = None,
        precision: float | None = None,
        checked_url: str | None = None,
        verified_at: int | None = None,
    ) -> None:
        """Persist what a route learned about origin Markdown (upsert)."""
        self._conn.execute(
            """
            INSERT OR REPLACE INTO route_agent_markdown (
                route_key, status, channel, recall, precision, checked_url,
                verified_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                route_key,
                status,
                channel,
                recall,
                precision,
                checked_url,
                verified_at,
                int(time.time()),
            ),
        )
        self._conn.commit()

    def add_report(
        self,
        *,
        url: str,
        route_key: str,
        kind: str,
        rationale: str,
        consumer: str,
        verdict: str | None,
        action: str,
        ttl_seconds: int,
    ) -> int:
        """Record a consumer's content report; returns its id."""
        now = int(time.time())
        cur = self._conn.execute(
            """
            INSERT INTO content_report (
                url, route_key, domain, kind, rationale, consumer, verdict,
                action, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                url,
                route_key,
                registered_domain(url),
                kind,
                rationale,
                consumer,
                verdict,
                action,
                now,
                now + int(ttl_seconds),
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid or 0)

    def report_counts(self, route_key: str) -> dict[str, int]:
        """Live (unexpired, not refuted) reports on a route, counted per kind."""
        cur = self._conn.execute(
            """
            SELECT kind, COUNT(*) AS n FROM content_report
            WHERE route_key = ? AND expires_at > ? AND action != 'refuted'
            GROUP BY kind
            """,
            (route_key, int(time.time())),
        )
        return {row["kind"]: row["n"] for row in cur}

    def list_reports(
        self, *, domain: str | None = None, include_expired: bool = False
    ) -> list[dict]:
        """Reports, newest first, optionally for one registered domain."""
        sql = "SELECT * FROM content_report WHERE 1=1"
        args: list = []
        if domain:
            sql += " AND domain = ?"
            args.append(registered_domain(domain) or domain)
        if not include_expired:
            sql += " AND expires_at > ?"
            args.append(int(time.time()))
        sql += " ORDER BY created_at DESC, id DESC"
        return [dict(row) for row in self._conn.execute(sql, args)]

    def clear_reports(
        self, *, domain: str | None = None, report_id: int | None = None
    ) -> int:
        """Delete reports (all, one domain's, or one by id) and let the routes
        they demoted be probed again. Returns how many reports went."""
        where, args = "1=1", []
        if report_id is not None:
            where, args = "id = ?", [report_id]
        elif domain:
            where, args = "domain = ?", [registered_domain(domain) or domain]
        routes = [
            row["route_key"]
            for row in self._conn.execute(
                f"SELECT DISTINCT route_key FROM content_report WHERE {where}", args
            )
        ]
        cur = self._conn.execute(f"DELETE FROM content_report WHERE {where}", args)
        for route in routes:
            self._conn.execute(
                "DELETE FROM route_agent_markdown WHERE route_key = ? AND status = 'reported'",
                (route,),
            )
        self._conn.commit()
        return cur.rowcount or 0

    def delete(self, url: str) -> int:
        """Drop one URL's cached envelope."""
        cur = self._conn.execute(
            "DELETE FROM fetch_cache WHERE url = ?", (normalize_url(url),)
        )
        self._conn.commit()
        return cur.rowcount or 0

    def get_probe(
        self, provider: str, domain: str, *, max_age_seconds: int | None = None
    ) -> bool | None:
        """Persisted adapter-applicability verdict for a domain, or ``None`` if
        unknown or stale (older than ``max_age_seconds``, default
        ``_PROBE_TTL_SECONDS``)."""
        cur = self._conn.execute(
            "SELECT is_match, updated_at FROM adapter_probe WHERE provider = ? AND domain = ?",
            (provider, domain),
        )
        row = cur.fetchone()
        if row is None:
            return None
        updated = row["updated_at"]
        max_age = _PROBE_TTL_SECONDS if max_age_seconds is None else max_age_seconds
        if updated is not None and updated < int(time.time()) - max_age:
            return None
        return bool(row["is_match"])

    def set_probe(self, provider: str, domain: str, is_match: bool) -> None:
        """Persist (and refresh the timestamp of) an adapter-applicability verdict."""
        self._conn.execute(
            """
            INSERT OR REPLACE INTO adapter_probe (provider, domain, is_match, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (provider, domain, 1 if is_match else 0, int(time.time())),
        )
        self._conn.commit()

    def purge(self, older_than_seconds: int | None = None) -> int:
        if older_than_seconds is None:
            cur = self._conn.execute(
                "DELETE FROM fetch_cache WHERE ttl_expires IS NOT NULL AND ttl_expires < ?",
                (int(time.time()),),
            )
        else:
            cutoff = int(time.time()) - int(older_than_seconds)
            cur = self._conn.execute(
                "DELETE FROM fetch_cache WHERE fetched_at IS NOT NULL AND fetched_at < ?",
                (cutoff,),
            )
        deleted = cur.rowcount or 0
        self._conn.commit()
        return deleted

    def purge_domain(self, domain: str) -> int:
        """Delete every cache entry whose registered domain matches `domain`.

        `domain` is itself reduced via `registered_domain`, so "www.x.com.br",
        "x.com.br", and a full URL on that host all match the same entries
        (including subdomains).
        """
        target = registered_domain(domain)
        if not target:
            return 0
        # registered_domain() as a SQL function lets a single DELETE do the
        # matching (including subdomains) instead of pulling every URL into
        # Python and filtering there.
        self._conn.create_function(
            "_registered_domain", 1, registered_domain, deterministic=True
        )
        cur = self._conn.execute(
            "DELETE FROM fetch_cache WHERE _registered_domain(url) = ?", (target,)
        )
        # Forget any adapter-probe verdict for the domain too, so a re-fetch
        # re-discovers it fresh rather than trusting a stale memo. Match both the
        # registered-domain key (shopify) and any host-scoped key under it
        # (gitlab keys by full host, e.g. gitlab.wikimedia.org), so a purge of the
        # eTLD+1 clears subdomain verdicts as well.
        self._conn.execute(
            "DELETE FROM adapter_probe WHERE domain = ? OR domain LIKE ?",
            (target, f"%.{target}"),
        )
        # And what its routes learned about origin Markdown (route keys are the
        # registered domain, optionally followed by "/<first path segment>").
        self._conn.execute(
            "DELETE FROM route_agent_markdown WHERE route_key = ? OR route_key LIKE ?",
            (target, f"{target}/%"),
        )
        self._conn.commit()
        return cur.rowcount

    def stats(self) -> dict:
        entries = self._conn.execute(
            "SELECT COUNT(*) AS n FROM fetch_cache"
        ).fetchone()["n"]
        size_bytes = 0
        try:
            size_bytes = self._path.stat().st_size
        except OSError:
            size_bytes = 0
        return {"entries": entries, "size_bytes": size_bytes}

    def list_entries(self) -> Iterator[dict]:
        cur = self._conn.execute(
            "SELECT url, fetched_at, ttl_expires, status FROM fetch_cache ORDER BY fetched_at DESC"
        )
        for row in cur:
            yield {
                "url": row["url"],
                "fetched_at": row["fetched_at"],
                "ttl_expires": row["ttl_expires"],
                "status": row["status"],
            }

    def close(self) -> None:
        with contextlib.suppress(sqlite3.Error):
            self._conn.close()
