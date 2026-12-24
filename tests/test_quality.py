# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for vasco.quality — heuristics, blocklist, and integration."""

from __future__ import annotations

from pathlib import Path

from vasco.quality import blocklist, heuristics, score

# ── Heuristics ──────────────────────────────────────────────────────


HUMAN_TEXT = """\
The quick brown fox jumps over the lazy dog. She walked to the store
and bought some milk. Yesterday was quite cold, but today the sun is
shining through thin clouds.

I called my friend about the concert tickets. He said they were sold
out already, which was disappointing. We ended up watching a movie
at home instead — not a bad evening at all.

The old house on the corner has been vacant for three years now. Nobody
knows who owns it. Some kids say it's haunted, but I think the roof
just leaks too much for anyone to want to live there.

My garden needs weeding again. The tomatoes are coming in nicely though,
and the basil smells incredible when you brush against it. I should
make pesto this weekend.
"""

SLOP_TEXT = """\
In today's fast-paced world, it's important to note that the landscape
of digital transformation is multifaceted and ever-evolving. Let's delve
into the intricacies of this pivotal paradigm shift.

Furthermore, leveraging cutting-edge synergies can facilitate
groundbreaking outcomes. The tapestry of modern innovation encompasses
a myriad of holistic approaches that underscore the importance of
streamlining your endeavors.

Moreover, harnessing the interplay between these multifaceted elements
serves as a testament to the overarching vision. It is crucial to
navigate the complexities of this landscape with meticulous attention.

Additionally, the cornerstone of any comprehensive guide to this realm
is understanding how to utilize these tools effectively. This isn't just
about technology — it's about fostering a wholesome ecosystem that
resonates with stakeholders at every level.

Consequently, by embarking on this transformative journey, you can unlock
the potential of these revolutionary approaches and elevate your
organization to unprecedented heights.
"""


class TestHeuristics:
    def test_slop_text_higher_than_human(self):
        slop_signals = heuristics.compute(SLOP_TEXT)
        human_signals = heuristics.compute(HUMAN_TEXT)
        slop_score = heuristics.composite_score(slop_signals)
        human_score = heuristics.composite_score(human_signals)
        assert slop_score > human_score, (
            f"Slop ({slop_score}) should score higher than human ({human_score})"
        )

    def test_sentence_cv_uniform_text(self):
        # Sentences of nearly identical length → low CV
        uniform = ". ".join(["The cat sat on the mat"] * 20) + "."
        signals = heuristics.compute(uniform)
        assert signals.sentence_length_cv < 0.15

    def test_transition_starts(self):
        text = "\n\n".join(
            [
                "Furthermore, this is a point about something.",
                "Moreover, here is another paragraph with words in it.",
                "Additionally, we should consider the implications of this.",
                "Consequently, the outcome was not what we expected today.",
                "Normal paragraph with no transition word at the start.",
            ]
        )
        signals = heuristics.compute(text)
        assert signals.transition_start_ratio >= 0.6

    def test_em_dash_density(self):
        text = "This — is — a — text — with — many — em — dashes — everywhere. " * 10
        signals = heuristics.compute(text)
        assert signals.em_dash_density > 0.01


# ── Blocklist ───────────────────────────────────────────────────────


class TestBlocklist:
    def test_parse_plain_domain(self):
        assert blocklist._parse_line("example.com") == "example.com"
        assert blocklist._parse_line("  EXAMPLE.COM  ") == "example.com"

    def test_parse_ublacklist_pattern(self):
        assert blocklist._parse_line("*://*.example.com/*") == "example.com"
        assert blocklist._parse_line("*://example.com/*") == "example.com"

    def test_parse_comment(self):
        assert blocklist._parse_line("# comment") is None
        assert blocklist._parse_line("! ublock comment") is None
        assert blocklist._parse_line("") is None
        assert blocklist._parse_line("   ") is None

    def test_parse_inline_comment(self):
        assert blocklist._parse_line("example.com # known spam") == "example.com"

    def test_parse_hosts_format(self):
        assert blocklist._parse_line("0.0.0.0 ads.example.com") == "ads.example.com"
        assert (
            blocklist._parse_line("127.0.0.1 track.example.net") == "track.example.net"
        )
        assert blocklist._parse_line("::1 beacon.example.org") == "beacon.example.org"
        # trailing comment after the host entry is tolerated
        assert blocklist._parse_line("0.0.0.0 ad.x.com # ads") == "ad.x.com"

    def test_load_hosts_format_list(self, tmp_path: Path):
        f = tmp_path / "hosts.txt"
        f.write_text("# hosts\n0.0.0.0 ads.com\n127.0.0.1 track.io\nplain.net\n")
        bl = blocklist.load_blocklist([f])
        assert bl == frozenset({"ads.com", "track.io", "plain.net"})

    def test_parse_rejects_junk(self):
        assert blocklist._parse_line("not a domain") is None
        assert blocklist._parse_line("https://example.com") is None
        assert blocklist._parse_line("localhost") is None

    def test_load_missing_file(self, tmp_path: Path):
        bl = blocklist.load_blocklist([tmp_path / "nonexistent.txt"])
        assert bl == frozenset()

    def test_is_blocked_subdomain(self):
        bl = frozenset({"spam.com"})
        assert blocklist.is_blocked("https://www.spam.com/page", bl)
        assert blocklist.is_blocked("https://blog.spam.com/", bl)

    def test_not_blocked(self):
        bl = frozenset({"spam.com"})
        assert not blocklist.is_blocked("https://example.com/", bl)
        assert not blocklist.is_blocked("https://notspam.com/", bl)

    def test_consolidated_cache(self, tmp_path: Path, monkeypatch):
        """Remote sources produce a consolidated cache file."""
        monkeypatch.setattr(blocklist, "_cache_dir", lambda: tmp_path)
        monkeypatch.setattr(
            blocklist, "_fetch_remote", lambda url: "remote1.com\nremote2.com\n"
        )
        bl = blocklist.load_blocklist(["https://example.com/list.txt"])
        assert bl == frozenset({"remote1.com", "remote2.com"})
        # Consolidated file written.
        consolidated = tmp_path / "blocklist.txt"
        assert consolidated.is_file()
        content = consolidated.read_text()
        assert "remote1.com" in content
        assert "remote2.com" in content

    def test_consolidated_reused_when_fresh(self, tmp_path: Path, monkeypatch):
        """Fresh consolidated file is reused without re-fetching."""
        monkeypatch.setattr(blocklist, "_cache_dir", lambda: tmp_path)
        # Write a pre-existing consolidated file.
        consolidated = tmp_path / "blocklist.txt"
        consolidated.write_text("cached.com\n")

        fetch_called = []
        monkeypatch.setattr(
            blocklist,
            "_fetch_remote",
            lambda url: fetch_called.append(url) or "",
        )
        bl = blocklist.load_blocklist(["https://example.com/list.txt"])
        assert bl == frozenset({"cached.com"})
        assert fetch_called == []

    def test_consolidated_refreshed_when_stale(self, tmp_path: Path, monkeypatch):
        """Stale consolidated file triggers re-download."""
        monkeypatch.setattr(blocklist, "_cache_dir", lambda: tmp_path)
        consolidated = tmp_path / "blocklist.txt"
        consolidated.write_text("old.com\n")
        # Make it older than the 7-day refresh interval.
        import os

        old_time = consolidated.stat().st_mtime - 700000
        os.utime(consolidated, (old_time, old_time))

        monkeypatch.setattr(blocklist, "_fetch_remote", lambda url: "new.com\n")
        bl = blocklist.load_blocklist(["https://example.com/list.txt"])
        assert "new.com" in bl
        assert "old.com" not in bl

    def test_mixed_local_and_remote(self, tmp_path: Path, monkeypatch):
        """Local files and remote URLs are merged."""
        monkeypatch.setattr(blocklist, "_cache_dir", lambda: tmp_path)
        monkeypatch.setattr(blocklist, "_fetch_remote", lambda url: "remote.com\n")
        local = tmp_path / "local.txt"
        local.write_text("local.com\n")
        bl = blocklist.load_blocklist([str(local), "https://example.com/remote.txt"])
        assert bl == frozenset({"local.com", "remote.com"})


# ── Integration (score function) ────────────────────────────────────


class TestScore:
    def setup_method(self):
        blocklist.reset()

    def test_score_with_blocked_domain(self, tmp_path: Path):
        from vasco.config import QualityCfg

        f = tmp_path / "block.txt"
        f.write_text("slop.example.com\n")
        cfg = QualityCfg(blocklist_paths=(str(f),))
        result = score(
            "Normal content here.",
            url="https://slop.example.com/article",
            cfg=cfg,
        )
        assert result["domain_flagged"] is True

    def test_slop_detection_end_to_end(self):
        result = score(SLOP_TEXT, metadata={"word_count": 500})
        assert result["slop_score"] > 0.25

    def test_slop_with_bad_metadata(self):
        result = score(
            SLOP_TEXT,
            existing_quality={"boilerplate_ratio": 0.7},
            metadata={"word_count": 150},
        )
        assert result["slop_score"] > 0.6

    def test_skip_heuristics_for_wikimedia(self):
        result = score(
            SLOP_TEXT,
            url="https://en.wikipedia.org/wiki/Test",
            metadata={"word_count": 500},
        )
        assert "slop_score" not in result
        assert "domain_flagged" in result
