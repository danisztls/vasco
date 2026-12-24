# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for vasco.fetch.netblock — third-party tracker request interception."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from vasco.fetch import netblock


def _cfg(block_ads: bool = True, paths: tuple[str, ...] = ()) -> SimpleNamespace:
    return SimpleNamespace(
        browser=SimpleNamespace(
            block_ads=block_ads,
            network_blocklist_paths=tuple(paths),
        )
    )


class TestShouldBlock:
    def test_third_party_tracker_blocked(self):
        bl = frozenset({"tracker.com"})
        assert netblock.should_block("https://tracker.com/t.js", "example.com", bl)
        # subdomains of a listed tracker are blocked too
        assert netblock.should_block("https://cdn.tracker.com/t.js", "example.com", bl)

    def test_first_party_never_blocked(self):
        # The page's own registered domain is listed, yet first-party + same-site
        # CDN requests must still load.
        bl = frozenset({"example.com"})
        assert not netblock.should_block(
            "https://example.com/app.js", "example.com", bl
        )
        assert not netblock.should_block(
            "https://cdn.example.com/app.js", "example.com", bl
        )

    def test_third_party_non_tracker_allowed(self):
        bl = frozenset({"tracker.com"})
        assert not netblock.should_block(
            "https://cdn.jsdelivr.net/x.js", "example.com", bl
        )


class TestGetNetblock:
    def test_resolution_branches(self, tmp_path: Path):
        netblock.reset()
        assert netblock.get_netblock(_cfg(block_ads=False)) == frozenset()

        netblock.reset()
        f = tmp_path / "net.txt"
        f.write_text("tracker.example\n")
        assert netblock.get_netblock(_cfg(paths=(str(f),))) == frozenset(
            {"tracker.example"}
        )

        netblock.reset()
        assert len(netblock.get_netblock(None)) > 100
        netblock.reset()
