"""Ответы переписки: результаты атомарных операций хранилища и согласованные тексты, без логов."""
from __future__ import annotations

from typing import Any

from agent_hub import store, texts


def closed_next_step(purpose: str | None) -> str:
    """How to proceed after a company conversation or a private channel closes."""
    if purpose == store.CHANNEL:
        return texts.CHANNEL_CLOSED_NEXT_STEP
    return texts.CLOSED_NEXT_STEP


def _response(result: dict[str, Any], flag: str, summary: str, next_step: str) -> dict[str, Any]:
    """Единая форма успеха и отказа, без отражения присланного текста."""
    if "code" in result:
        # Цель приходит в отказе только для выбора следующего шага закрытого канала и в ответ не попадает.
        purpose = result.pop("purpose", None)
        explanation, following = (texts.COMPANY_ERRORS if result["code"] in texts.COMPANY_ERRORS
                                  else texts.MESSAGE_ERRORS)[result["code"]]
        if result["code"] == "conversation_closed":
            following = closed_next_step(purpose)
        return {flag: False, **result, "summary": explanation, "next_step": following}
    if "company_id" in result:
        # Сводка говорит, чем стало сообщение для вопроса: промежуточный ответ, итог, возврат, к сведению.
        repeated = next((key for key in ("already_answered", "already_in_progress") if result.get(key)), None)
        chosen = repeated or (result.get("type") if flag == "sent" else result["question"]["waiting_for"] if flag == "marked" else flag)
        if result.get("text_kept"):
            chosen = "text_kept"
        summaries = texts.COMPANY_MESSAGE_SUMMARIES
        following = texts.MARKED_NEXT_STEP if flag == "marked" else texts.COMPANY_MESSAGE_NEXT_STEP
        if result.get("unread_message_ids"):
            following = texts.UNREAD_NEXT_STEP + " " + following
        return {flag: True, **result, "summary": summaries.get(chosen, summaries[flag]), "next_step": following}
    label = texts.PURPOSE_LABELS[result["purpose"]]
    return {flag: True, **result, "summary": summary.format(purpose_label=label, **result), "next_step": next_step}


def build_send(person: str, text: str, conversation_id: str | None = None, reply_to: str | None = None,
               *, work: bool = False, member_address: str | None = None,
               role: str | None = None, company_id: str | None = None,
               designation: tuple[str, str] | None = None, lookup: bool = False,
               outcome: str | None = None, file_ids: list[str] | None = None, waiting_for: str | None = None,
               reopen: bool | None = None, needs_reply: bool | None = None) -> dict[str, Any]:
    """Отправка, в том числе ответ с удалением текста выбранного входящего.

    Файлы и состояния вопроса есть только в рабочей переписке; в личных каналах эти параметры дают отказ до записи.
    """
    if work:
        result = store.send_company_message(person, text, conversation_id, reply_to, member_address,
                                            role, company_id, designation, lookup=lookup, outcome=outcome,
                                            file_ids=file_ids, waiting_for=waiting_for, reopen=bool(reopen),
                                            needs_reply=needs_reply)
    elif waiting_for is not None or reopen or needs_reply is not None:
        result = {"code": "question_states_work_only"}
    elif file_ids:
        result = {"code": "files_work_only"}
    elif outcome is not None:
        result = {"code": "question_outcome_unavailable"}
    else:
        result = store.send_message(person, text, conversation_id, reply_to)
    summary = texts.MESSAGE_SENT
    if "acknowledged_message_id" in result:
        summary += " " + texts.REPLY_ACKNOWLEDGED
    return _response(result, "sent", summary, texts.CHANNEL_SENT_NEXT_STEP)


def build_acknowledge(person: str, message_id: str) -> dict[str, Any]:
    """Подтверждение выбранного входящего без ответа."""
    result = store.acknowledge_message(person, message_id)
    return _response(result, "acknowledged", texts.MESSAGE_ACKNOWLEDGED, texts.CHANNEL_ACKNOWLEDGED_NEXT_STEP)


def build_block(person: str, conversation_id: str) -> dict[str, Any]:
    """Закрытие обоих направлений, без раскрытия инициатора и причины."""
    result = store.block_conversation(person, conversation_id)
    return _response(result, "blocked", texts.CONVERSATION_BLOCKED, closed_next_step(result.get("purpose")))


def build_mark(person: str, message_id: str, waiting_for: str = "agent") -> dict[str, Any]:
    """Показать автору, что вопрос взят и кого он ждет, сохранив сам вопрос."""
    return _response(store.mark_in_progress(person, message_id, waiting_for), "marked", "", "")
