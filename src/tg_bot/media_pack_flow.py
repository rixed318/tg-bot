"""Deterministic collection and time-range parsing for multi-media packs."""

from __future__ import annotations

import re
from typing import Any

try:
    from tg_bot.sticker_flow import format_time_range, parse_time_range, validate_time_range
except ImportError:  # standalone VPS deployment
    from joke_bot_sticker_flow import format_time_range, parse_time_range, validate_time_range


PACK_REQUEST_RE = re.compile(
    r"\b(?:стикер\s*пак|стикерпак|эмод[зж]и\s*пак|эмод[зж]ипак|emoji\s*pack)\b",
    re.IGNORECASE,
)
AUTO_RANGE_RE = re.compile(
    r"\b(?:люб(?:ой|ые)|на тво[её] усмотрени[ея]|сам[а]? выбер|автоматически)\b",
    re.IGNORECASE,
)


def is_pack_request(text: str) -> bool:
    return bool(PACK_REQUEST_RE.search(text or ""))


def pack_kind_from_text(text: str) -> str:
    lowered = (text or "").lower()
    wants_sticker = "стикер" in lowered
    wants_emoji = "эмодзи" in lowered or "эмоджи" in lowered or "emoji" in lowered
    if wants_sticker and wants_emoji:
        return "both"
    return "emoji" if wants_emoji else "sticker"


def pack_title_from_text(text: str, kind: str) -> str:
    cleaned = PACK_REQUEST_RE.sub("", text or "").strip(" :—-\n")
    cleaned = re.sub(
        r"\b(?:создай|сделай|собери|пожалуйста|из|этих|файлов|и)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" :—-")
    default = "Мои стикеры и эмодзи" if kind == "both" else "Мои видеоэмодзи" if kind == "emoji" else "Мой стикерпак"
    return cleaned[:64] or default


def long_video_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        item
        for item in items
        if item.get("media_kind") == "video"
        and float(item.get("duration") or 0) > 3.0
        and not item.get("selected_range")
    ]


def format_range_request(items: list[dict[str, Any]]) -> str:
    long_items = long_video_items(items)
    lines = [
        f"🎬 <b>Собрала {len(items)} файлов для пака.</b>",
        "",
        "Для длинных видео выбери фрагменты до 3 секунд:",
        "",
    ]
    for item in long_items:
        duration = float(item.get("duration") or 0)
        shown = f"{duration:.1f}".rstrip("0").rstrip(".").replace(".", ",")
        lines.append(f"• Видео №{item['ordinal']} — <b>{shown} сек.</b>")
    lines.extend(
        [
            "",
            "Пришли таймкоды <b>в этом же порядке</b>, каждый с новой строки:",
            "<pre>0–3\n5–8</pre>",
            "Либо напиши: <i>любой диапазон на твоё усмотрение</i>.",
        ]
    )
    return "\n".join(lines)


def assign_ranges_from_reply(
    text: str, long_items: list[dict[str, Any]]
) -> tuple[dict[int, str] | None, str | None]:
    """Map one line per long video, or automatically select centered ranges."""
    if not long_items:
        return {}, None
    if AUTO_RANGE_RE.search(text or ""):
        result: dict[int, str] = {}
        for item in long_items:
            duration = float(item["duration"])
            start = max(0.0, min(duration - 3.0, (duration - 3.0) / 2.0))
            result[int(item["id"])] = format_time_range((start, min(duration, start + 3.0)))
        return result, None

    selected = []
    for raw_line in (text or "").splitlines():
        parsed = parse_time_range(raw_line.strip())
        if parsed is not None:
            selected.append(parsed)
    if len(selected) != len(long_items):
        return None, (
            f"Нужно {len(long_items)} диапазон(а) — по одному для каждого видео, "
            f"а я распознала {len(selected)}. Напиши каждый диапазон с новой строки."
        )
    result = {}
    for item, time_range in zip(long_items, selected, strict=True):
        error = validate_time_range(time_range, media_duration=float(item["duration"]))
        if error:
            return None, f"Видео №{item['ordinal']}: {error}"
        result[int(item["id"])] = format_time_range(time_range)
    return result, None
