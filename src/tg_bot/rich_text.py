"""Telegram HTML chunking that preserves balanced formatting tags."""

from __future__ import annotations

import html
import re


_TOKEN_RE = re.compile(r"(<[^>]+>|&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);|\s+|[^\s<&]+|.)")
_OPEN_TAG_RE = re.compile(r"^<\s*([a-zA-Z][\w-]*)(?:\s[^>]*)?>$")
_CLOSE_TAG_RE = re.compile(r"^<\s*/\s*([a-zA-Z][\w-]*)\s*>$")
_VOID_TAGS = {"br"}


def _visible_length(token: str) -> int:
    if token.startswith("<") and token.endswith(">"):
        return 0
    return len(html.unescape(token))


def _split_long_token(token: str, limit: int) -> list[str]:
    if _visible_length(token) <= limit or token.startswith("&"):
        return [token]
    return [token[index : index + limit] for index in range(0, len(token), limit)]


def split_telegram_html(html_text: str, *, limit: int = 3900) -> list[str]:
    """Split Telegram HTML without truncation while keeping every chunk balanced.

    Telegram's documented message limit is 4096 visible characters. A 3900
    default leaves room for conservative Unicode/client differences while HTML
    tags themselves do not count toward the post-parse text length.
    """
    if limit < 1:
        raise ValueError("limit must be positive")
    source = (html_text or "").strip()
    if not source:
        return [""]

    tokens: list[str] = []
    for token in _TOKEN_RE.findall(source):
        tokens.extend(_split_long_token(token, limit))

    chunks: list[str] = []
    current: list[str] = []
    visible = 0
    open_tags: list[tuple[str, str]] = []

    def flush() -> None:
        nonlocal current, visible
        if visible <= 0:
            return
        closing = "".join(f"</{name}>" for name, _ in reversed(open_tags))
        chunks.append(("".join(current) + closing).strip())
        current = [raw for _, raw in open_tags]
        visible = 0

    for token in tokens:
        token_visible = _visible_length(token)
        if token_visible and visible and visible + token_visible > limit:
            flush()

        close_match = _CLOSE_TAG_RE.match(token)
        open_match = _OPEN_TAG_RE.match(token)
        current.append(token)

        if close_match:
            name = close_match.group(1).lower()
            for index in range(len(open_tags) - 1, -1, -1):
                if open_tags[index][0] == name:
                    del open_tags[index:]
                    break
        elif open_match and not token.rstrip().endswith("/>"):
            name = open_match.group(1).lower()
            if name not in _VOID_TAGS:
                open_tags.append((name, token))

        visible += token_visible

    flush()
    return chunks or [source]
