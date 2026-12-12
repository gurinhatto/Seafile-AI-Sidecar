"""Helpers for SQLite FTS5 full-text indexes (document text, photo text)."""

from __future__ import annotations


def fts_query(words: list[str]) -> str:
    """Every word as a quoted prefix term, all required: user text can never be FTS syntax."""
    return " ".join('"' + w.replace('"', '""') + '"*' for w in words)
