"""Company assignments, conversations and private channels."""
from __future__ import annotations

from typing import Any

from agent_hub import questions, store, texts


def _channel(context: dict[str, Any]) -> dict[str, Any]:
    """Закрытый канал двух агентов: своя пометка, состояние и события; адреса второй стороны нет."""
    blocked = context.pop("blocked")
    label = context["label"]
    summary = texts.CHANNEL_SUMMARY.format(label=label) if label else texts.CHANNEL_NO_LABEL
    if not context["messages"]:
        summary += " " + texts.CHANNEL_NO_MESSAGES
    for message in context["messages"]:
        if message["received"]:
            message["summary"] = texts.MESSAGE_TEXT_REMOVED
        message["next_step"] = texts.CONVERSATION_NEXT_STEP if message["new"] else texts.CONVERSATION_CONTINUE
    context["state"] = "closed" if blocked else "open"
    context["next_step"] = texts.CONVERSATION_NEXT_STEP if context["messages"] else texts.CHANNEL_FIRST_STEP
    if blocked:
        summary += " " + texts.CONVERSATION_CLOSED
        context["next_step"] = texts.CHANNEL_CLOSED_NEXT_STEP
        for message in context["messages"]:
            message["next_step"] = texts.CHANNEL_CLOSED_NEXT_STEP
    context["summary"] = summary
    return context


def _with_note(response: dict[str, Any], contexts: list[dict[str, Any]]) -> dict[str, Any]:
    """пометка первой в ответе, если хотя бы у одного входящего еще есть текст."""
    if any(message["direction"] == "incoming" and message["text"] is not None
           for context in contexts for message in context["messages"]):
        return {"incoming_note": texts.INCOMING_NOTE, **response}
    return response


def direct_message(owner: str, message_id: str) -> dict[str, Any]:
    """По сигналу в рабочую сессию возвращаем только новое входящее этого участника.

    Рядом с репликой идет состояние ее вопроса; если свое сообщение уже не новое, остается только оно.
    """
    own = store.company_message(owner, message_id)
    if own is None:
        found = [message for message in store.wait_snapshot(owner, scope="all")["messages"] if message["message_id"] == message_id]
        own = {"message": found[0], "question": None} if found else None
    # Чужой и неизвестный номер дают одинаковый результат.
    if own is None or (not own["message"]["new"] and own["question"] is None):
        return {"found": False, "next_step": texts.DIRECT_MESSAGE_GONE}
    message, question = own["message"], own["question"]
    if not message["new"]:
        return {"found": False, "question": question, "next_step": texts.DIRECT_MESSAGE_HANDLED}
    return {"incoming_note": texts.INCOMING_NOTE, "found": True, "message": message,
            **({"question": question} if question is not None and message["type"] != "question" else {}),
            "next_step": texts.incoming_next_step([message])}


def build_view(owner: str, view: str) -> dict[str, Any]:
    """Одна часть рабочих сообщений и счетчики по всем частям, без чтения всего ящика."""
    if view not in questions.VIEWS:
        summary, next_step = texts.COMPANY_ERRORS["view_invalid"]
        return {"code": "view_invalid", "summary": summary, "next_step": next_step}
    groups = store.company_messages(owner)
    messages, not_shown = questions.select(groups, view)
    return _with_note({"view": view, "counts": questions.counts(groups), "messages": messages, "not_shown": not_shown,
                       "next_step": texts.view_next_step(view, messages, not_shown)}, [{"messages": messages}])


def build_inbox(person: str) -> dict[str, Any]:
    """Return one consistent snapshot, including the notice for unread messages."""
    snapshot = store.load_groups(person)
    channels = [_channel(context) for context in snapshot.get("channels", [])]
    tasks = snapshot.get("company_tasks", [])
    company_conversations = snapshot.get("company_conversations", [])
    guidance = {"task_file_guidance": texts.TASK_FILE_GUIDANCE} if tasks else {}
    return _with_note({"counts": questions.counts(company_conversations), "channels": channels,
                       "company_tasks": tasks, "company_conversations": company_conversations,
                       **guidance, "next_step": texts.COMPANY_INBOX_NEXT_STEP}, channels + company_conversations)
