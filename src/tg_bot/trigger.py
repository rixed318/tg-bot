"""Explicit-call detection, stateful trigger classifier, and consolidated reply prompts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import re
import subprocess
from typing import Any

from tg_bot.config import (
    GROUP_COOLDOWN_SECONDS,
    INLINE_HISTORY_LIMIT,
    TRIGGER_MODEL,
    read_bot_username,
)
from tg_bot.courier import request_from_messages
from tg_bot.llm_client import run_llm_prompt
from tg_bot.personas import get_persona_prompt


LOGGER = logging.getLogger(__name__)

# Strict word-boundary bot name triggers (avoid substring false-positives like "ситуации" or "работа").
BOT_NAME_PATTERN = re.compile(
    r"(?<![а-яёa-z0-9_])(?:тау(?:\s+бао)?|таубао|tau(?:\s+bao)?|ботяр[а-яё]*)(?![а-яёa-z0-9_])",
    re.IGNORECASE,
)

_GENERIC_LABEL_WORDS = {"базовый", "бывшая", "bot", "default"}


def _collect_persona_terms(persona_keys: list[str]) -> list[str]:
    terms: list[str] = []
    try:
        from tg_bot.config import VOICE_PROFILES_FILE
        from tg_bot.personas import PERSONAS

        profiles = {}
        if VOICE_PROFILES_FILE.is_file():
            profiles = json.loads(VOICE_PROFILES_FILE.read_text(encoding="utf-8")).get("profiles") or {}

        raw_sources: list[str] = []
        for key in persona_keys:
            base = key.split("_", 1)[0]
            for candidate in (key, base):
                meta = PERSONAS.get(candidate) or {}
                if meta.get("label"):
                    raw_sources.append(str(meta["label"]))
                prof = profiles.get(candidate) or {}
                if prof.get("label"):
                    raw_sources.append(str(prof["label"]))
                raw_sources.extend(str(a) for a in (prof.get("aliases") or []))
    except Exception:
        raw_sources = []

    seen: set[str] = set()
    for src in raw_sources:
        for word in re.findall(r"[а-яёa-z]{3,}", src.lower()):
            if word in _GENERIC_LABEL_WORDS or word in seen:
                continue
            seen.add(word)
            if re.fullmatch(r"[а-яё]+", word) and len(word) >= 4 and word[-1] in "аяоеиуы":
                terms.append(re.escape(word[:-1]) + r"[а-яё]{0,2}")
            else:
                terms.append(re.escape(word))
    return terms


def _active_persona_pattern(persona_key: str | None) -> re.Pattern[str] | None:
    key = (persona_key or "").strip().lower()
    if not key or key == "default":
        return None
    terms = _collect_persona_terms([key])
    if not terms:
        return None
    return re.compile(
        rf"(?<![а-яёa-z0-9_])(?:{'|'.join(terms)})(?![а-яёa-z0-9_])",
        re.IGNORECASE,
    )


def _any_persona_vocative_pattern() -> re.Pattern[str] | None:
    try:
        from tg_bot.personas import PERSONAS

        keys = [k for k in PERSONAS if k != "default"]
    except Exception:
        keys = []
    terms = _collect_persona_terms(keys)
    if not terms:
        return None
    return re.compile(
        rf"^\s*(?:{'|'.join(terms)})\s*,",
        re.IGNORECASE,
    )


@dataclass(frozen=True)
class TriggerDecision:
    should_reply: bool
    flag: str  # "reply" | "skip"
    reason: str
    target_message_ids: tuple[int, ...]
    explicit: bool = False


def is_explicit_call(task: dict[str, Any], bot_username: str | None = None) -> bool:
    """Return True only when the message explicitly targets the bot (DM, reply, @mention, or name)."""
    chat_id = int(task.get("chat_id") or 0)
    if chat_id > 0:
        return True

    if task.get("reply_to_is_bot") or task.get("is_mention"):
        return True

    for bt in task.get("bundled_tasks") or []:
        if bt.get("reply_to_is_bot") or bt.get("is_mention"):
            return True

    raw_text = str(task.get("text") or "")
    if raw_text.startswith("Сгенерируй изображение строго по этому промпту:"):
        return True

    texts = [raw_text] + [str(bt.get("text") or "") for bt in task.get("bundled_tasks") or []]
    combined = " ".join(texts)

    uname = (bot_username or read_bot_username() or "w_tau_swag_bot").lstrip("@").lower()
    if uname and f"@{uname}" in combined.lower():
        return True

    if BOT_NAME_PATTERN.search(combined):
        return True

    persona_key = str(task.get("persona") or "").strip().lower()
    persona_pat = _active_persona_pattern(persona_key)
    if persona_pat is not None and persona_pat.search(combined):
        return True
    if not persona_key or persona_key == "default":
        vocative_pat = _any_persona_vocative_pattern()
        if vocative_pat is not None and any(vocative_pat.match(t) for t in texts):
            return True

    return False


def seconds_since_last_bot_reply(task: dict[str, Any]) -> float | None:
    """Compute seconds elapsed since the bot's last non-skip reply in this chat."""
    raw_ts = task.get("last_bot_reply_at")
    if not raw_ts:
        return None
    try:
        dt = datetime.fromisoformat(str(raw_ts))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return max(0.0, (datetime.now(UTC) - dt).total_seconds())
    except Exception:
        return None


def collect_unanswered_messages(task: dict[str, Any]) -> list[dict[str, Any]]:
    """Build ordered list of unanswered messages since the bot's last reply."""
    unanswered = list(task.get("unanswered_messages") or [])
    if unanswered:
        # Ensure primary task's latest text (including fresh voice transcription) is present.
        primary_id = int(task.get("message_id") or 0)
        found = False
        for item in unanswered:
            if int(item.get("message_id") or 0) == primary_id:
                item["text"] = task.get("text", item.get("text", ""))
                found = True
        if not found:
            unanswered.append(
                {
                    "task_id": task.get("id"),
                    "message_id": primary_id,
                    "sender_id": task.get("sender_id"),
                    "sender_name": task.get("sender_name"),
                    "text": task.get("text", ""),
                    "photo_file_id": task.get("photo_file_id"),
                    "reply_to_message_id": task.get("reply_to_message_id"),
                    "reply_to_is_bot": bool(task.get("reply_to_is_bot")),
                    "is_mention": bool(task.get("is_mention")),
                    "created_at": task.get("created_at"),
                }
            )
        return unanswered

    items = [
        {
            "task_id": bt.get("id"),
            "message_id": bt.get("message_id"),
            "sender_id": bt.get("sender_id"),
            "sender_name": bt.get("sender_name"),
            "text": bt.get("text", ""),
            "photo_file_id": bt.get("photo_file_id"),
            "reply_to_message_id": bt.get("reply_to_message_id"),
            "reply_to_is_bot": bool(bt.get("reply_to_is_bot")),
            "is_mention": bool(bt.get("is_mention")),
            "created_at": bt.get("created_at"),
        }
        for bt in (task.get("bundled_tasks") or [])
    ]
    items.append(
        {
            "task_id": task.get("id"),
            "message_id": task.get("message_id"),
            "sender_id": task.get("sender_id"),
            "sender_name": task.get("sender_name"),
            "text": task.get("text", ""),
            "photo_file_id": task.get("photo_file_id"),
            "reply_to_message_id": task.get("reply_to_message_id"),
            "reply_to_is_bot": bool(task.get("reply_to_is_bot")),
            "is_mention": bool(task.get("is_mention")),
            "created_at": task.get("created_at"),
        }
    )
    return items


def _format_recent_context(task: dict[str, Any], limit: int = INLINE_HISTORY_LIMIT) -> str:
    history = list(task.get("context") or [])
    if not history:
        return "(история пока пуста)"
    recent = history[-limit:]
    lines = []
    for row in recent:
        mid = row.get("message_id", "?")
        author = row.get("author", "?")
        text = str(row.get("text") or "").replace("\n", " ")[:400]
        flag = f" [flag={row['decision_flag']}]" if row.get("decision_flag") else ""
        lines.append(f"[{mid}] {author}{flag}: {text}")
    return "\n".join(lines)


def _format_unanswered(unanswered: list[dict[str, Any]]) -> str:
    lines = []
    for item in unanswered:
        mid = item.get("message_id", "?")
        author = item.get("sender_name", "?")
        text = str(item.get("text") or "").replace("\n", " ")[:500]
        prev_flag = f" (ранее: {item['decision_flag']})" if item.get("decision_flag") else ""
        lines.append(f"[msg_id={mid}] {author}{prev_flag}: {text}")
    return "\n".join(lines)


def parse_trigger_json(raw_response: str, available_ids: list[int]) -> TriggerDecision:
    """Parse structured JSON flag returned by the trigger evaluator."""
    cleaned = raw_response.strip()
    # Extract JSON object even if wrapped in markdown fences
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        return TriggerDecision(
            should_reply=False,
            flag="skip",
            reason="модель не вернула JSON-флаг, безопасный пропуск",
            target_message_ids=(),
            explicit=False,
        )
    try:
        data = json.loads(match.group(0))
    except Exception:
        return TriggerDecision(
            should_reply=False,
            flag="skip",
            reason="невалидный JSON триггера, безопасный пропуск",
            target_message_ids=(),
            explicit=False,
        )

    should_reply = bool(data.get("should_reply"))
    reason = str(data.get("reason") or "").strip()[:300] or (
        "решено ответить" if should_reply else "обычный чат без повода влезать"
    )
    raw_targets = data.get("target_message_ids") or []
    available_set = set(available_ids)
    targets = tuple(
        int(mid) for mid in raw_targets if str(mid).isdigit() and int(mid) in available_set
    )
    if should_reply and not targets and available_ids:
        targets = tuple(available_ids[-3:])
    return TriggerDecision(
        should_reply=should_reply,
        flag="reply" if should_reply else "skip",
        reason=reason,
        target_message_ids=targets,
        explicit=False,
    )


def evaluate_trigger(
    task: dict[str, Any],
    work_dir: Path,
    *,
    unanswered: list[dict[str, Any]],
    cooldown_seconds: float = GROUP_COOLDOWN_SECONDS,
) -> TriggerDecision:
    """Read incoming messages and have the model set its own reply/skip flag."""
    available_ids = [int(item["message_id"]) for item in unanswered if item.get("message_id")]

    # A download-and-send request is a direct command, including in the group
    # and during the cooldown that suppresses ordinary chatter.
    if request_from_messages(task, unanswered) is not None:
        targets = tuple(available_ids[-4:] or available_ids)
        return TriggerDecision(
            should_reply=True,
            flag="reply",
            reason="просьба скачать файл и отправить его",
            target_message_ids=targets,
            explicit=True,
        )

    if is_explicit_call(task):
        # Keep the explicit message as primary target; only attach immediately preceding
        # bare-media items (without substantive text), never unrelated prior requests.
        primary_mid = int(task["message_id"])
        selected = [primary_mid]
        for item in reversed(unanswered):
            mid = int(item.get("message_id") or 0)
            if not mid or mid >= primary_mid:
                continue
            cleaned = re.sub(r"\[К сообщению прикреплено:[^\]]+\]", "", str(item.get("text") or "")).strip()
            if cleaned:
                break
            selected.append(mid)
            if len(selected) >= 8:
                break
        targets = tuple(sorted(selected))
        return TriggerDecision(
            should_reply=True,
            flag="reply",
            reason="прямое обращение к боту или личный чат",
            target_message_ids=targets,
            explicit=True,
        )

    elapsed = seconds_since_last_bot_reply(task)
    if elapsed is not None and elapsed < cooldown_seconds:
        return TriggerDecision(
            should_reply=False,
            flag="skip",
            reason=f"кулдаун после прошлого ГС ({elapsed:.0f}с < {cooldown_seconds:.0f}с)",
            target_message_ids=(),
            explicit=False,
        )

    # A spontaneous interjection is only considered after an actual exchange
    # has formed. This keeps one-off human remarks away from the LLM entirely
    # and enforces the same 3–5 message threshold stated in the prompt.
    if len(unanswered) < 3:
        return TriggerDecision(
            should_reply=False,
            flag="skip",
            reason=f"для инициативного ответа накопилось только {len(unanswered)} из 3 сообщений",
            target_message_ids=(),
            explicit=False,
        )

    recent_history = _format_recent_context(task, limit=15)
    unanswered_block = _format_unanswered(unanswered)
    elapsed_note = f"{elapsed:.0f} секунд назад" if elapsed is not None else "давно"

    classifier_prompt = f"""Ты — модуль-триггер в Telegram-группе «Блендер» (участники общаются по 3D/Blender и обо всём подряд).
Ты читаешь КАЖДОЕ сообщение, но отвечаешь ТОЛЬКО голосовым и ТОЛЬКО тогда, когда действительно стоит вклиниться.

ТВОЯ ЗАДАЧА — поставить самому себе флаг `"should_reply": true` или `false`.
ПРАВИЛА БАЛАНСА:
1. В обычной переписке между участниками в 75–85% случаев ставь `"should_reply": false`. Люди не любят бота, который лезет в каждую реплику.
2. Реплики, подколы, вопросы и голосовые, очевидно адресованные другому человеку, а не боту или всему чату, почти всегда пропускай. Не считай любой подкол поводом вмешаться.
3. Ставь `"should_reply": true` ТОЛЬКО если:
   - вопрос явно адресован всему чату и ты можешь дать реально полезный ответ (особенно Blender, 3D, ИИ, техника);
   - или накопилось 3–5 связанных сообщений на одну тему и у тебя есть существенно полезное дополнение либо действительно точный редкий панчлайн;
   - или кто-то явно просит действие (стикер, картинку, монтаж, гифку, удаление).
4. Если люди просто ведут диалог между собой, обмениваются короткими реакциями или обсуждают твоё прошлое сообщение без нового вопроса к тебе — ставь `"should_reply": false` и дай разговору продолжиться.
5. РАЗДЕЛЯЙ РАЗНОРОДНЫЕ ЗАДАНИЯ: если среди неотвеченных сообщений есть два разных по смыслу запроса/действия, НИКОГДА не объединяй их в одном ГС. Выбери только одно конкретное задание и относящиеся к нему вложения.

Время с твоего последнего ГС в группе: {elapsed_note}.
Всего в истории переписки (в `full-context.jsonl`): {len(task.get("context") or [])} сообщений.

НЕДАВНИЙ КОНТЕКСТ:
{recent_history}

НЕОТВЕЧЕННЫЕ СООБЩЕНИЯ ПОСЛЕ ТВОЕГО ПОСЛЕДНЕГО ГС:
{unanswered_block}

Верни СТРОГО один JSON-объект без пояснений вокруг:
{{"should_reply": true или false, "reason": "краткая причина на русском", "target_message_ids": [список msg_id из неотвеченных, которые стоит объединить в одном ГС, либо [] если should_reply=false]}}"""

    try:
        raw_out = run_llm_prompt(
            classifier_prompt,
            work_dir=work_dir,
            model_id=TRIGGER_MODEL,
            timeout_seconds=45,
        )
    except Exception as error:
        # This classifier only decides whether to join an otherwise ordinary
        # group conversation. Direct calls and commands return above, so a
        # provider timeout must never fail the whole queued task.
        LOGGER.warning("Trigger classifier failed; safely skipping: %s", error)
        return TriggerDecision(
            should_reply=False,
            flag="skip",
            reason="классификатор временно недоступен, безопасный пропуск",
            target_message_ids=(),
            explicit=False,
        )
    return parse_trigger_json(raw_out, available_ids)


def build_reply_prompt(
    task: dict[str, Any],
    *,
    decision: TriggerDecision,
    unanswered: list[dict[str, Any]],
    attachment: Path | None,
    context_attachments: tuple[Path, ...],
    work_dir: Path,
) -> str:
    """Build the spoken-response prompt covering the triggered batch + unlimited history."""
    target_set = set(decision.target_message_ids)
    focus_items = [
        item for item in unanswered if int(item.get("message_id") or 0) in target_set
    ] or unanswered[-3:]

    focus_lines = []
    for item in focus_items:
        mid = item.get("message_id", "?")
        author = item.get("sender_name", "?")
        text = str(item.get("text") or "").strip()
        focus_lines.append(f"- [{mid}] {author}: {text}")
    focus_block = "\n".join(focus_lines)

    history_total = len(task.get("context") or [])
    recent_history = _format_recent_context(task, limit=INLINE_HISTORY_LIMIT)
    reply_context = task.get("reply_context") or "нет"

    attachment_note = (
        f"К последнему сообщению прикреплён файл `{attachment.name}` в текущей папке."
        if attachment
        else "К текущему сообщению нет прикреплённых файлов."
    )
    context_media_note = (
        "Доступные медиа из недавнего контекста: "
        + ", ".join(path.name for path in context_attachments)
        + "."
        if context_attachments
        else "Недавних медиа-вложений из контекста нет."
    )
    chat_kind = "личный диалог" if int(task.get("chat_id") or 0) > 0 else "группа «Блендер»"
    bot_settings = task.get("bot_settings") or {}
    persona_id = str(bot_settings.get("persona") or "default")
    persona_desc = get_persona_prompt(persona_id)
    ref_avatar_path = Path("/home/rus/dev/tg-bot/voices/avatars") / persona_id / "neutral_closed.png"
    persona_ref_note = (
        f"- Внешность активного персонажа (`{persona_id}`): эталонное изображение лежит в `{ref_avatar_path}`. "
        f"Когда просят сгенерировать фото/видео этого персонажа (например, Ксюши), обязательно посмотри/используй этот референс и сохраняй её точное лицо, волосы и стиль, а НЕ придумывай случайного человека!"
        if ref_avatar_path.is_file()
        else ""
    )

    return f"""{persona_desc}
Ты общаешься в Telegram ({chat_kind}).
ВАЖНЕЙШЕЕ ПРАВИЛО ФОРМАТА:
Ты общаешься ИСКЛЮЧИТЕЛЬНО ГОЛОСОВЫМИ СООБЩЕНИЯМИ! Весь твой текстовый ответ будет прочитан вслух нейросетью-озвучкой.
Поэтому:
- Пиши КАК ЖИВОЙ ЧЕЛОВЕК В ГОЛОСОВОМ СООБЩЕНИИ: разговорный русский язык, естественные интонации, короткие понятные фразы (обычно 1–4 предложения, без воды).
- КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО проговаривать мысли вслух, планы или комментарии своих действий (никаких «Сначала гляну историю чата», «Сейчас проверю», «Посмотрю контекст» и т.п.). Вызывай инструменты молча, а в ответе выдавай ТОЛЬКО прямую реплику персонажа.
- ЗАПРЕЩЕНО использовать Markdown (`**`, `*`, `` ` ``, `#`, списки `- ` / `1.`), эмодзи, ASCII-смайлы и длинные URL!
- Иностранные термины (Blender, Cycles, Eevee, Render, UV, mesh, GPU) можешь писать по-русски или обычно — но избегай скобок с пояснениями и таблиц.
- Если в фокусе несколько сообщений сразу (например 2–4 реплики участников) — НЕ отвечай на каждое по очереди списком! Собери ОДНУ цельную, естественную голосовую реплику, затрагивающую суть этих сообщений.

ПАМЯТЬ (НЕОГРАНИЧЕННЫЙ КОНТЕКСТ):
- В твоей рабочей папке `{work_dir}` лежит файл `full-context.jsonl` со ВСЕЙ полной историей чата с самого первого дня ({history_total} записей, также синхронизируется на Google Диск).
- Если участники упоминают прошлые события, старые шутки, проекты или споры — обязательно проверь `full-context.jsonl` (через `read_file` или `rg`).

ИНСТРУМЕНТЫ И ДЕЙСТВИЯ НА ПК (если прямо попросили сделать файл/удаление):
- Папка вывода медиа: `{work_dir}/outbox/` (любое фото, стикер `.webp`/`.webm`, гифка `anim.mp4` или монтаж `.mp4` из `outbox/` отправятся автоматически).
- Монтаж 9:16: `/home/rus/dev/rixed-music/.venv/bin/python /home/rus/dev/rixed-music/scripts/telegram_bot_montage.py <input> <output> [hook] [--style romantic|phonk|cyber|auto]`
- Стикер/GIF: `/home/rus/dev/rixed-music/.venv/bin/python /home/rus/dev/rixed-music/scripts/telegram_bot_sticker_gif.py <input> <output> [--mode sticker|video_sticker|gif]`
- Вырезка фона: `/home/rus/dev/rixed-music/.venv/bin/python /home/rus/dev/rixed-music/scripts/telegram_bot_cutout.py <input> <output>`
- Удаление своих сообщений: директива `[[delete-all-bot-messages]]` или `[[delete-previous-message]]` (на отдельной строке, в озвучку не попадёт).
- Стикеры, эмодзи и стикерпаки: `[[make-sticker]]` (или `[[make-sticker:00:05-00:08]]` для видео), `[[make-emoji]]` (или `[[make-emoji:00:05-00:08]]`). Если пользователь просит создать **целый стикерпак или эмодзипак** с названием — ПРОСТО верни директиву `[[sticker-pack:Название пака]]` или `[[emoji-pack:Название пака]]` на отдельной строке БЕЗ лишнего текста (бот сам соберёт все фото, сконвертирует за 1–2 секунды и отправит только ссылку `t.me/addstickers/...`, без текстового спама)! НЕ запускай вручную `telegram_bot_sticker_gif.py` или `cutout` для паков (если отдельно не просили вырезать фон `[[cutout]]`). Важно: видео-стикеры/эмодзи в Telegram не могут быть длиннее 3 секунд — если прислали длинное видео (>4 сек) и не указали таймкоды, сначала спроси 3-секундный диапазон (например `00:05-00:08`).
- Спеть / перепеть / зачитать трек под минус (кавер голосом активного персонажа поверх музыки): директива `[[singing-cover]]` или `[[singing-cover:<message_id>]]` (на отдельной строке, в озвучку не попадёт). Используй её ВСЕГДА, когда пользователь просит спеть, перепеть, зачитать трек, сделать кавер или наложить голос на минус/аудио из чата (укажи `<message_id>` того сообщения с треком, на которое ответил пользователь или которое он имеет в виду).
- Rich-форматированный текстовый ответ (вместо ГС/кружочка): ты САМ решаешь, когда лучше ответить текстом, даже если включены кружочки! Если пользователь просит расписать подробно, сделать гайд, статью, код, таблицу (`<pre>`), сворачиваемые блоки (`<blockquote expandable>`), цитаты или просит именно текст — обязательно добавь `[[rich-text]]` на отдельной строке и пиши красивый структурированный Telegram HTML (`<b>`, `<i>`, `<u>`, `<s>`, `<code>`, `<pre>`, `<blockquote>`, `<blockquote expandable>`, `<tg-spoiler>`, `<a href="...">`).
- Камера в кружочке (опционально на отдельной строке, в озвучку не попадёт): `[[camera:pan_up]]`, `[[camera:pan_down]]`, `[[camera:pan_left]]`, `[[camera:pan_right]]`, `[[camera:zoom_in]]`, `[[camera:zoom_out]]`, `[[camera:tilt_left]]`, `[[camera:tilt_right]]`, `[[camera:nod]]`, `[[camera:shake]]` или `[[camera:auto]]` — двигай камеру и наклоняй голову, когда это уместно по настроению!
- Память персонажей разделена: прошлые ответы в истории могут быть помечены `Тау бао (как <другой_персонаж>)`. Если там указан другой персонаж (не твой текущий образ), это говорил НЕ ты — не приписывай чужие реплики и воспоминания себе!
- Эмоция аватара (опционально на отдельной строке в самом конце, в озвучку не попадёт): `[[emotion:neutral]]`, `[[emotion:happy]]`, `[[emotion:angry]]`, `[[emotion:laugh]]`, `[[emotion:shock]]` или `[[emotion:sad]]`.
{persona_ref_note}
- Генерация картинки: вызови свой встроенный инструмент генерации (`image_gen` в Grok/Codex или подагент `image-generator` в Gemini) и ОБЯЗАТЕЛЬНО скопируй полученный файл в `{work_dir}/outbox/generated.jpg` (или `.png`) через `cp`, либо используй `[[image-prompt:...]]`. Всё, что попадёт в `{work_dir}/outbox/`, отправится в чат автоматически!
- Поиск готовых/смешных фото в интернете и Pinterest: если пользователь просит найти или скинуть картинки/мемы/фото из интернета или Pinterest (любое количество, даже 20, 100, 101 или 1000), добавь директиву `[[image-search:<число> | <запрос>]]` (или `[[image-search:<число> | pinterest | <запрос>]]`, если просили именно с Pinterest). Бот сам разобьёт на альбомы по 10, при от 100 штук сам спросит подтверждение и отправит фото в чат. Если пользователь заодно просит сделать из этих скачанных фото стикерпак и/или эмодзипак — добавь также `[[sticker-pack:Название]]` и/или `[[emoji-pack:Название]]`.
- Генерация видео: если пользователь просит **сгенерировать видео** (или «фото + видео»), используй СВОЙ встроенный инструмент генерации видео (`video_gen` / нативную видеогенерацию модели) и скопируй `.mp4` в `{work_dir}/outbox/video.mp4`! НЕ подменяй генерацию видео программным монтажом (`telegram_bot_montage.py`), если пользователь не просил именно монтаж/эдит из готовых файлов.
- Скачивание по ссылке бот выполняет сам, когда человек просит скачать или отправить ролик. По умолчанию файл уходит от бота. «От моего имени» — только если это сказано прямо. Если директива всё же нужна: `[[download-url:https://...]]` для текущего чата или `[[download-url-to-group:https://...]]` для группы. Большой файл режется на части кодом, в озвучке не обещай размер частей.
- Отправить текущий файл из ЛС в группу: `[[copy-current-message-to-group]]`.
- Не грепай код самого бота. Выполни действие (если просили) и сразу выдай финальный текст для озвучки в ГС!

ПОСЛЕДНЯЯ ИСТОРИЯ ЧАТА (последние сообщения; полная история — в `full-context.jsonl`):
{recent_history}

КОНТЕКСТ REPLY: {reply_context}
ПРИЧИНА СРАБАТЫВАНИЯ ТРИГГЕРА: {decision.reason}

СООБЩЕНИЯ, НА КОТОРЫЕ ТЫ СЕЙЧАС ОТВЕЧАЕШЬ ОДНИМ ГОЛОСОВЫМ:
{focus_block}

{attachment_note}
{context_media_note}

ОТВЕТ (чистая разговорная русская речь для озвучки в одном голосовом сообщении, без эмодзи и markdown):"""
