# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The honest client User-Agent, shared by every request that says what it is.

NOT a spoofed browser. It goes out on the http tier's `honest` header profile
(a "Chrome" UA without the full browser header suite reads as a headless bot to
stricter WAFs, an honest client is waved through) and on every request for
content sites publish *for agents* — llms.txt, llms-full.txt and origin
Markdown — where pretending to be a browser gains nothing. Carries no identity.
"""

from __future__ import annotations

HONEST_USER_AGENT = "Mozilla/5.0 (compatible; Vasco/0.1)"
