from __future__ import annotations

from pathlib import Path

from tg_bot.trigger import (
    TriggerDecision,
    build_reply_prompt,
    is_explicit_call,
    parse_trigger_json,
)


def test_explicit_call_word_boundaries_prevent_false_positives() -> None:
    # Previously "ии", "бот", "сделай" triggered false positives inside Russian words!
    assert is_explicit_call({"chat_id": -100, "text": "В такой ситуации работа не идет"}) is False
    assert is_explicit_call({"chat_id": -100, "text": "Сделай музыку потише в наушниках"}) is False
    assert is_explicit_call({"chat_id": -100, "text": "Обычный чат про бота в доте"}) is False

    assert is_explicit_call({"chat_id": -100, "text": "@w_tau_swag_bot помоги"}, "w_tau_swag_bot") is True
    assert is_explicit_call({"chat_id": -100, "text": "Тау бао, подскажи по сабсёрфу"}) is True
    assert is_explicit_call({"chat_id": -100, "text": "Да", "reply_to_is_bot": True}) is True
    assert is_explicit_call({"chat_id": 12345, "text": "привет"}) is True


def test_parse_trigger_json_handles_fences_and_invalid_output() -> None:
    raw = """```json
    {"should_reply": true, "reason": "3 сообщения про рендер", "target_message_ids": [10, 11, 12, 999]}
    ```"""
    decision = parse_trigger_json(raw, [10, 11, 12])
    assert decision.should_reply is True
    assert decision.flag == "reply"
    assert decision.target_message_ids == (10, 11, 12)

    bad = parse_trigger_json("какой-то мусор без json", [10, 11])
    assert bad.should_reply is False
    assert bad.flag == "skip"


def test_build_reply_prompt_focuses_batch_and_enforces_voice_format(tmp_path: Path) -> None:
    unanswered = [
        {"message_id": 1, "sender_name": "Никита", "text": "Привет"},
        {"message_id": 2, "sender_name": "Серёжа", "text": "Блендер лагает"},
        {"message_id": 3, "sender_name": "Влад", "text": "Сколько сэмплов ставил?"},
    ]
    decision = TriggerDecision(
        should_reply=True,
        flag="reply",
        reason="накопились 3 реплики",
        target_message_ids=(1, 2, 3),
    )
    prompt_text = build_reply_prompt(
        {"chat_id": -100, "message_id": 3, "context": [{"message_id": 0, "author": "A", "text": "old"}]},
        decision=decision,
        unanswered=unanswered,
        attachment=None,
        context_attachments=(),
        work_dir=tmp_path,
    )
    assert "ИСКЛЮЧИТЕЛЬНО ГОЛОСОВЫМИ СООБЩЕНИЯМИ" in prompt_text
    assert "full-context.jsonl" in prompt_text
    assert "Блендер лагает" in prompt_text
    assert "Сколько сэмплов ставил?" in prompt_text


def test_persona_and_grok_response_extraction(tmp_path: Path) -> None:
    from tg_bot.llm_client import _extract_grok_response
    from tg_bot.personas import get_persona_prompt

    assert "Дед Геннадий" in get_persona_prompt("ded")
    assert "Демон" in get_persona_prompt("demon") or "демон" in get_persona_prompt("demon")
    assert _extract_grok_response('{"response": "ОК"}') == "ОК"

    p = build_reply_prompt(
        {
            "chat_id": -100,
            "message_id": 1,
            "context": [],
            "bot_settings": {"persona": "ded"},
        },
        decision=TriggerDecision(True, "reply", "тест", (1,)),
        unanswered=[{"message_id": 1, "sender_name": "А", "text": "Привет"}],
        attachment=None,
        context_attachments=(),
        work_dir=tmp_path,
    )
    assert "Дед Геннадий" in p


def test_strip_meta_thoughts() -> None:
    from tg_bot.llm_client import strip_meta_thoughts

    raw = (
        "Сначала гляну историю чата, чтобы ответить в том же тоне.\n"
        "Ну наконец-то без лишней болтовни."
    )
    assert strip_meta_thoughts(raw) == "Ну наконец-то без лишней болтовни."

    raw2 = (
        "Сначала тихо сверюсь с историей, кто такая Катя и как у них с голосами, "
        "потом сразу одна живая реплика. Ну вот, Катя на линии."
    )
    assert strip_meta_thoughts(raw2) == "Ну вот, Катя на линии."

    raw3 = "Сначала молча гляну, кто я в этом чате и про какой трек Рус орёт. Рус, трек огонь!"
    assert strip_meta_thoughts(raw3) == "Рус, трек огонь!"

    raw4 = (
        "Ищу трек в истории чата, чтобы зачитать его целиком. "
        "Ищу текст трека и связанные файлы, чтобы зачитать его целиком. "
        "Воспитала улица его."
    )
    assert strip_meta_thoughts(raw4) == "Воспитала улица его."


def test_explicit_call_does_not_merge_unrelated_prior_request(tmp_path: Path) -> None:
    from tg_bot.trigger import evaluate_trigger

    unanswered = [
        {"message_id": 8749, "sender_name": "Рус", "text": "Секси ксюшу сгенерируй, фото + видео"},
        {"message_id": 8753, "sender_name": "Рус", "text": "[К сообщению прикреплено: фотография]"},
        {"message_id": 8754, "sender_name": "Рус", "text": "Создай эмоджи пак из этих изображений"},
    ]
    decision = evaluate_trigger(
        {"chat_id": 12345, "message_id": 8754, "text": "Создай эмоджи пак из этих изображений"},
        tmp_path,
        unanswered=unanswered,
    )
    assert decision.should_reply is True
    assert decision.target_message_ids == (8753, 8754)


def test_spontaneous_trigger_failure_is_safe_skip(tmp_path: Path, monkeypatch) -> None:
    import tg_bot.trigger as trigger

    def fail(*args, **kwargs):
        raise TimeoutError("provider stalled")

    monkeypatch.setattr(trigger, "run_llm_prompt", fail)
    decision = trigger.evaluate_trigger(
        {"chat_id": -100, "message_id": 9, "text": "обычный разговор"},
        tmp_path,
        unanswered=[
            {"message_id": 7, "sender_name": "А", "text": "первая реплика"},
            {"message_id": 8, "sender_name": "Б", "text": "вторая реплика"},
            {"message_id": 9, "sender_name": "А", "text": "обычный разговор"},
        ],
        cooldown_seconds=0,
    )
    assert decision.should_reply is False
    assert decision.flag == "skip"
    assert "недоступен" in decision.reason


def test_download_request_replies_without_classifier(tmp_path: Path, monkeypatch) -> None:
    import tg_bot.trigger as trigger

    def unexpected(*args, **kwargs):
        raise AssertionError("classifier must not run for a direct download request")

    monkeypatch.setattr(trigger, "run_llm_prompt", unexpected)
    text = "скачай https://youtu.be/abcdefghijk и отправь от моего имени в группу"
    decision = trigger.evaluate_trigger(
        {"chat_id": -100, "message_id": 4, "sender_id": 7, "text": text},
        tmp_path,
        unanswered=[{"message_id": 4, "sender_id": 7, "text": text}],
        cooldown_seconds=45,
    )
    assert decision.should_reply is True
    assert decision.explicit is True
    assert "скачать" in decision.reason


def test_bare_video_link_stays_quiet(tmp_path: Path, monkeypatch) -> None:
    import tg_bot.trigger as trigger

    def unexpected(*args, **kwargs):
        raise AssertionError("classifier must not run for one ordinary link")

    monkeypatch.setattr(trigger, "run_llm_prompt", unexpected)
    text = "смотри https://youtu.be/abcdefghijk"
    decision = trigger.evaluate_trigger(
        {"chat_id": -100, "message_id": 4, "sender_id": 7, "text": text},
        tmp_path,
        unanswered=[{"message_id": 4, "sender_id": 7, "text": text}],
        cooldown_seconds=0,
    )
    assert decision.should_reply is False


def test_single_spontaneous_message_never_calls_classifier(tmp_path: Path, monkeypatch) -> None:
    import tg_bot.trigger as trigger

    def unexpected(*args, **kwargs):
        raise AssertionError("classifier must not run for a single ordinary message")

    monkeypatch.setattr(trigger, "run_llm_prompt", unexpected)
    decision = trigger.evaluate_trigger(
        {"chat_id": -100, "message_id": 9, "text": "обычный разговор"},
        tmp_path,
        unanswered=[{"message_id": 9, "sender_name": "А", "text": "обычный разговор"}],
        cooldown_seconds=0,
    )
    assert decision.should_reply is False
    assert "1 из 3" in decision.reason


def test_strip_meta_thoughts_removes_grok_progress_paragraphs() -> None:
    from tg_bot.llm_client import strip_meta_thoughts

    raw = (
        "Генерирую кадр Ксюши, потом сразу склею ролик.\n\n"
        "Кадр с кроватью не прошёл, беру вечерний гламур.\n\n"
        "Кадр готов — копирую в исходящие и собираю ролик.\n\n"
        "Ролик подозрительно лёгкий — проверю, что монтаж реально собрался.\n\n"
        "Монтаж схлопнулся в один кадр — сначала сделаю нормальный ролик из фото.\n\n"
        "Соберу из фото восьмисекундный ролик с наездом, потом прогоню через монтаж.\n\n"
        "Рус, лови меня в чёрном платье на крыше — фото и видео, как заказывал."
    )
    assert strip_meta_thoughts(raw) == "Рус, лови меня в чёрном платье на крыше — фото и видео, как заказывал."


def test_is_explicit_call_matches_active_persona_dynamically() -> None:
    assert is_explicit_call({"chat_id": -100, "persona": "karina", "text": "Карина, подскажи"})
    assert is_explicit_call({"chat_id": -100, "persona": "anya", "text": "Анечка, привет"})
    assert not is_explicit_call({"chat_id": -100, "persona": "anya", "text": "Карина, привет"})
    assert is_explicit_call({"chat_id": -100, "persona": "default", "text": "Ксюша, скачай 101 фото"})
    assert is_explicit_call({"chat_id": -100, "persona": "ksyusha_beach", "text": "Ксюша сделай стикер"})
    assert not is_explicit_call({"chat_id": -100, "persona": "default", "text": "Ксюша вчера приходила"})
