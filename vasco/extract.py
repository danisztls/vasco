# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import asyncio
import re
import unicodedata
from typing import Any

from rank_bm25 import BM25Okapi

from vasco import fetch as _fetch

# Scripts written without spaces between words (CJK, Thai, Lao, Khmer, Myanmar),
# plus Hangul, whose particles attach to the word. Runs of these become bigrams.
_UNSEGMENTED = (
    "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    "\uac00-\ud7af\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff"
)
_UNSEGMENTED_RE = re.compile(f"[{_UNSEGMENTED}]")
# Tokenization regex: a run of unsegmented script, or of any other alphanumerics.
_TOKEN_RE = re.compile(rf"[{_UNSEGMENTED}]+|[^\W_{_UNSEGMENTED}]+")
# Paragraph boundary: one or more blank lines.
_PARA_SPLIT_RE = re.compile(r"\n\n+")
# Simple sentence boundary on . ! ? followed by whitespace.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

# Tunables (kept module-private — extract() signature stays per the contract).
_MAX_PARAGRAPH_CHARS = 500
_MIN_PASSAGE_CHARS = 30
# The same amount of text takes far fewer characters without spaces between words.
_MIN_UNSEGMENTED_PASSAGE_CHARS = 10
_MIN_MERGED_SENTENCE_CHARS = 80


def _tokenize(text: str) -> list[str]:
    """Casefolded, mark-free tokens in any script, so `água` matches `agua`."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    folded = unicodedata.normalize(
        "NFC",
        "".join(c for c in decomposed if not unicodedata.category(c).startswith("M")),
    )
    tokens: list[str] = []
    for run in _TOKEN_RE.findall(folded):
        if len(run) > 1 and _UNSEGMENTED_RE.match(run):
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
        else:
            tokens.append(run)
    return tokens


def _split_long_paragraph(paragraph: str, base_offset: int) -> list[tuple[str, int]]:
    """Split a too-long paragraph into sentence-grouped passages.

    Returns list of (text, char_offset_in_full_markdown) pairs. Adjacent short
    sentences are merged so we don't emit tiny fragments.
    """
    parts = _SENTENCE_SPLIT_RE.split(paragraph)
    if len(parts) <= 1:
        return [(paragraph, base_offset)]

    # Locate each sentence inside the original paragraph so offsets are exact.
    sentence_offsets: list[int] = []
    cursor = 0
    for sentence in parts:
        if not sentence:
            sentence_offsets.append(cursor)
            continue
        idx = paragraph.find(sentence, cursor)
        if idx < 0:
            idx = cursor
        sentence_offsets.append(idx)
        cursor = idx + len(sentence)

    results: list[tuple[str, int]] = []
    buf_text = ""
    buf_offset: int | None = None
    for sentence, off in zip(parts, sentence_offsets, strict=False):
        if not sentence.strip():
            continue
        if buf_offset is None:
            buf_text = sentence
            buf_offset = off
            continue
        # Merge if the running buffer is still short.
        if len(buf_text) < _MIN_MERGED_SENTENCE_CHARS:
            # Use whatever whitespace separated them in source.
            sep = paragraph[buf_offset + len(buf_text) : off] or " "
            buf_text = buf_text + sep + sentence
        else:
            results.append((buf_text, base_offset + buf_offset))
            buf_text = sentence
            buf_offset = off

    if buf_offset is not None and buf_text:
        results.append((buf_text, base_offset + buf_offset))
    return results


def _segment(markdown: str) -> list[tuple[str, int]]:
    """Segment markdown into (passage_text, char_offset) pairs."""
    if not markdown:
        return []

    passages: list[tuple[str, int]] = []
    cursor = 0
    for chunk in _PARA_SPLIT_RE.split(markdown):
        # Find this chunk's offset starting at cursor.
        if chunk:
            idx = markdown.find(chunk, cursor)
            if idx < 0:
                idx = cursor
            cursor = idx + len(chunk)
        else:
            idx = cursor

        stripped = chunk.strip()
        if not stripped:
            continue

        # Recompute offset to point at first non-whitespace char of the chunk.
        lead_ws = len(chunk) - len(chunk.lstrip())
        para_offset = idx + lead_ws

        if len(stripped) > _MAX_PARAGRAPH_CHARS:
            passages.extend(_split_long_paragraph(stripped, para_offset))
        else:
            passages.append((stripped, para_offset))

    # Filter out very short fragments.
    return [
        (t, o)
        for t, o in passages
        if len(t) >= _MIN_PASSAGE_CHARS
        or (len(t) >= _MIN_UNSEGMENTED_PASSAGE_CHARS and _UNSEGMENTED_RE.search(t))
    ]


def bm25_scores(corpus_tokens: list[list[str]], query_tokens: list[str]) -> list[float]:
    """BM25 Okapi score for each tokenized doc against the tokenized query.

    Returns a per-doc score list aligned to ``corpus_tokens`` (all-zeros when
    there is nothing to rank). Shared with content adapters (e.g. MercadoLivre
    relevance sorting) so the ``rank_bm25`` dependency lives in one place.
    """
    if not query_tokens or not any(corpus_tokens):
        return [0.0] * len(corpus_tokens)
    bm25 = BM25Okapi(corpus_tokens)
    return [float(s) for s in bm25.get_scores(query_tokens)]


def _rank_bm25(passages: list[str], query: str, *, top: int) -> list[tuple[int, float]]:
    corpus_tokens = [_tokenize(p) for p in passages]
    query_tokens = _tokenize(query)
    scores = bm25_scores(corpus_tokens, query_tokens)
    # Okapi IDF is zero or negative for a term in half the passages or more, which
    # on a short page is any term at all. So a hit is a passage sharing a query
    # term, whatever its score, and shared terms break the ties.
    query_terms = set(query_tokens)
    shared = [len(query_terms.intersection(tokens)) for tokens in corpus_tokens]
    hits = sorted(
        (i for i in range(len(passages)) if shared[i]),
        key=lambda i: (scores[i], shared[i]),
        reverse=True,
    )
    return [(i, max(scores[i], 0.0)) for i in hits[:top]]


def _rank_semantic(
    passages: list[str], query: str, *, top: int
) -> list[tuple[int, float]]:
    from vasco import semantic

    ranker = semantic.get_ranker()
    return ranker.rank(passages, query, top=top)


async def extract(
    url: str,
    *,
    query: str,
    top: int = 5,
    context_chars: int = 400,
    mode: str = "auto",
    rank: str = "bm25",
    deadline: float = 30.0,
    use_cache: bool = True,
    refresh: bool = False,
    cache: Any = None,
    cfg: Any = None,
) -> dict:
    """Fetch ``url`` and return the top-K passages matching ``query``.

    ``rank`` selects the ranker: ``"bm25"`` (default, pure-Python, fast) or
    ``"semantic"`` (sentence-transformers, requires the ``semantic`` extra).
    """
    if rank not in ("bm25", "semantic"):
        raise ValueError(f"unknown rank backend: {rank!r}")
    if rank == "semantic":
        # Fail before the fetch, which can take a full deadline to no use.
        from vasco import semantic

        await asyncio.to_thread(semantic.require_installed)

    env = await _fetch.fetch_one(
        url,
        mode=mode,
        deadline=deadline,
        use_cache=use_cache,
        refresh=refresh,
        cache=cache,
        cfg=cfg,
    )

    final_url = (
        env.get("url_final")
        or env.get("url_canonical")
        or env.get("url_requested")
        or url
    )
    base: dict[str, Any] = {
        "url": final_url,
        "title": env.get("title"),
        "byline": env.get("byline"),
        "published": env.get("published"),
        "mode_used": env.get("mode_used"),
        "provenance": env.get("provenance"),
        "ranker": rank,
        "query": query,
    }

    if env.get("failure"):
        base["failure"] = env["failure"]
        base["passages"] = []
        return base

    markdown = env.get("markdown") or ""
    segments = _segment(markdown)
    if not segments:
        base["passages"] = []
        return base

    passage_texts = [text for text, _ in segments]
    if rank == "semantic":
        ranked = _rank_semantic(passage_texts, query, top=top)
    else:
        ranked = _rank_bm25(passage_texts, query, top=top)

    passages: list[dict[str, Any]] = []
    md_len = len(markdown)
    for idx, score in ranked:
        text, offset = segments[idx]
        start = max(0, offset - context_chars)
        end = min(md_len, offset + len(text) + context_chars)
        passages.append(
            {
                "text": text,
                "score": round(score, 4),
                "offset": offset,
                "context": markdown[start:end],
            }
        )

    base["passages"] = passages
    return base
