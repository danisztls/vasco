# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared pytest fixtures.

`_isolate_user_state` redirects XDG dirs to a per-test tmp_path so that tests
which exercise tools through the MCP server (e.g. the `extract` tool's
empty-passages branch) cannot bleed telemetry into the user's real
`~/.local/share/vasco/logs/` file. It also points the vascod socket at a
nonexistent path so MCP tools fall back to in-process and tests stay hermetic
regardless of whether a real `vascod` daemon happens to be running on the dev
machine (tests that want a live daemon override `VASCO_SERVICE_SOCKET` themselves).
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_user_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.delenv("VASCO_LOGGING_PATH", raising=False)
    monkeypatch.setenv("VASCO_SERVICE_SOCKET", str(tmp_path / "no-vascod.sock"))


@pytest.fixture(autouse=True)
def _no_origin_markdown(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Answer every origin-Markdown probe with a 404, so the rest of the suite
    sees the chain exactly as before (call counts on the http stubs, no network).
    Tests of `vasco.fetch.agentmd` opt out with ``@pytest.mark.origin_markdown``
    and stub `core._http_fetch` themselves."""
    if request.node.get_closest_marker("origin_markdown"):
        return
    from vasco.fetch import agentmd

    async def _absent(url: str, **_kw: object) -> tuple[str, int, dict[str, str]]:
        return "", 404, {"_url_final": url}

    monkeypatch.setattr(agentmd, "_get", _absent)
