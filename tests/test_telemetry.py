# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for `vasco.telemetry.log_event`.

Verifies: appends JSONL to today's file, honors config disable, honors path
override, never raises on bad input.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from vasco import telemetry
from vasco.config import Config, LoggingCfg


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def test_log_event_writes_jsonl_to_default_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    cfg = Config()  # logging.path = "" → default path under XDG_DATA_HOME

    telemetry.log_event(cfg, {"tool": "fetch", "url": "https://x.test"})

    log_file = tmp_path / "vasco" / "logs" / f"{_today()}.jsonl"
    assert log_file.is_file()
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert len(records) == 1
    assert records[0]["tool"] == "fetch"
    assert records[0]["url"] == "https://x.test"
    assert "ts" in records[0]


def test_log_event_honors_path_override(tmp_path: Path) -> None:
    target = tmp_path / "custom" / "place"
    cfg = Config(logging=LoggingCfg(enabled=True, path=str(target)))

    telemetry.log_event(cfg, {"tool": "search"})

    log_file = target / f"{_today()}.jsonl"
    assert log_file.is_file()


def test_log_event_disabled_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    cfg = Config(logging=LoggingCfg(enabled=False))

    telemetry.log_event(cfg, {"tool": "fetch"})

    log_dir = tmp_path / "vasco" / "logs"
    assert not log_dir.exists() or not any(log_dir.iterdir())


def test_log_event_swallows_write_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read-only path should be silently ignored, not raise."""
    target = tmp_path / "ro"
    target.mkdir()
    target.chmod(0o500)  # read+execute only
    cfg = Config(logging=LoggingCfg(enabled=True, path=str(target)))

    try:
        telemetry.log_event(cfg, {"tool": "fetch"})
    except Exception as exc:  # pragma: no cover
        pytest.fail(f"telemetry must never raise: {exc!r}")
    finally:
        target.chmod(0o700)


def test_fetch_success_fields_surfaces_adapter_quality() -> None:
    """Content-adapter envelopes carry provider/page_type/result_count so a
    zero-result success (the rot fingerprint) is visible in the log."""
    env = {
        "url_requested": "https://www.olx.com.br/imoveis/estado-sp",
        "mode_used": "olx",
        "quality": {"provider": "olx", "page_type": "list", "result_count": 0},
    }
    fields = telemetry.fetch_success_fields(env)
    assert fields["provider"] == "olx"
    assert fields["page_type"] == "list"
    assert fields["result_count"] == 0
