"""Deterministic helpers for video sticker time-range conversations."""

from __future__ import annotations

import re


STICKER_REQUEST_RE = re.compile(
    r"\b(?:сдела(?:й|ть)|созда(?:й|ть)|преврати(?:ть)?|выреж(?:ь|и|ать)?)?\s*"
    r"(?:видео[- ]?)?(стикер(?:а|ом|ы|ов|пак\w*)?|эмодзи|emoji)\b",
    re.IGNORECASE,
)

_CLOCK_RANGE_RE = re.compile(
    r"(?<!\d)(?P<start>\d{1,2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?)\s*[-–—]\s*"
    r"(?P<end>\d{1,2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?)(?![\d.,])"
)
_NUMBER_RANGE_RE = re.compile(
    r"(?<![\d:])(?P<start>\d+(?:[.,]\d+)?)\s*"
    r"(?:[-–—]|по|до)\s*(?P<end>\d+(?:[.,]\d+)?)(?![\d:])",
    re.IGNORECASE,
)


def is_sticker_request(text: str) -> bool:
    """Return whether text asks to turn attached media into a sticker/emoji."""
    return bool(STICKER_REQUEST_RE.search(text or ""))


def requested_media_kind(text: str) -> str:
    """Return ``emoji`` only for an explicit emoji request, otherwise ``sticker``."""
    lowered = (text or "").lower()
    return "emoji" if "эмодзи" in lowered or "emoji" in lowered else "sticker"


def _time_to_seconds(value: str) -> float:
    parts = [float(part.replace(",", ".")) for part in value.split(":")]
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def parse_time_range(text: str) -> tuple[float, float] | None:
    """Parse ``00:05-00:08``, ``5-8`` or ``с 5 по 8`` from user text."""
    source = (text or "").strip()
    match = _CLOCK_RANGE_RE.search(source)
    if match is None:
        match = _NUMBER_RANGE_RE.search(source)
    if match is None:
        return None
    return _time_to_seconds(match.group("start")), _time_to_seconds(match.group("end"))


def validate_time_range(
    selected: tuple[float, float],
    *,
    media_duration: float,
    max_duration: float = 3.0,
) -> str | None:
    """Return a human-readable validation error, or ``None`` for a valid range."""
    start, end = selected
    if start < 0 or end <= start:
        return "Конец диапазона должен быть позже начала. Например: 5–8."
    if end - start > max_duration + 0.01:
        return f"Для стикера нужен фрагмент не длиннее {max_duration:g} секунд. Например: 5–8."
    if start >= media_duration or end > media_duration + 0.05:
        return f"Видео длится {media_duration:g} секунд — выбери диапазон внутри него."
    return None


def format_time_range(selected: tuple[float, float]) -> str:
    """Format seconds for the internal media directive/ffmpeg."""
    def clean(value: float) -> str:
        return str(int(value)) if value.is_integer() else f"{value:.3f}".rstrip("0").rstrip(".")

    return f"{clean(selected[0])}-{clean(selected[1])}"
