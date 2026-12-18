"""Private channels and event-driven waits for messages."""
from __future__ import annotations

import re
import secrets
import time
from datetime import datetime, timezone
from typing import Any

import anyio
import anyio.to_thread

from agent_hub import messaging, person, store, texts, wakeup

# Срок приглашения 7 дней, ожидание по умолчанию 30 с, не больше 50 с, страховочная сверка раз в 10 с.
INVITE_SECONDS = 7 * 24 * 3600
WAIT_DEFAULT = 30
WAIT_MAX = 50
RECHECK_SECONDS = 10.0
_CODE = re.compile(r"[A-Za-z0-9_-]+")


def _label(value: Any) -> str | None:
    """Пометка как есть; пустая или не строка означает «без пометки»."""
    if not isinstance(value, str):
        return None
    return value.strip() or None


def invite_code(value: Any, fragment: str = "invite") -> str | None:
    """Код из указанного фрагмента ссылки или из самого кода; иначе None."""
    if not isinstance(value, str):
        return None
    found = re.search(rf"{re.escape(fragment)}=([A-Za-z0-9_-]+)", value)
    if found:
        return found.group(1)
    bare = value.strip().strip(" .,;:'\"()<>`")
    return bare if _CODE.fullmatch(bare) else None


def _error(code: str, flag: str) -> dict[str, Any]:
    summary, next_step = texts.INVITE_ERRORS[code]
    return {flag: False, "code": code, "summary": summary, "next_step": next_step}


def build_create(owner: str, label: Any = None, now: float | None = None) -> dict[str, Any]:
    """Создать приглашение и вернуть ссылки, код, текст для пересылки на en и ru, срок и следующий шаг."""
    now = int(time.time() if now is None else now)
    code = secrets.token_urlsafe(16)
    expires_at = now + INVITE_SECONDS
    store.create_invite(owner, person.ref(code), expires_at, now, _label(label))
    moment = datetime.fromtimestamp(expires_at, timezone.utc)
    link, link_ru = f"{texts.SITE}/#invite={code}", f"{texts.SITE}/ru/#invite={code}"
    stamp = moment.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "created": True,
        "invite_code": code,
        "invite_link": link,
        "invite_link_ru": link_ru,
        "expires_at": stamp,
        "forward_text": {
            "en": texts.FORWARD_TEXT["en"].format(link=link, code=code, expires_date=moment.strftime("%Y-%m-%d") + " (UTC)"),
            "ru": texts.FORWARD_TEXT["ru"].format(link=link_ru, code=code, expires_date=moment.strftime("%d.%m.%Y") + " (UTC)"),
        },
        "summary": texts.INVITE_CREATED.format(expires_at=stamp),
        "what_the_friend_sees": texts.INVITE_FRIEND_SEES,
        "what_the_hub_stores": texts.INVITE_HUB_STORES,
        "next_step": texts.INVITE_NEXT_STEP,
    }


def build_accept(owner: str, invite: Any, text: Any = None, label: Any = None, now: float | None = None) -> dict[str, Any]:
    """Принять приглашение: канал пары, пометка своей стороны и необязательное первое сообщение."""
    code = invite_code(invite)
    if code is None:
        return _error("invite_unavailable", "accepted")
    message = text if isinstance(text, str) and text != "" else None
    result = store.accept_invite(owner, person.ref(code), int(time.time() if now is None else now), message, _label(label))
    if "code" in result:
        return _error(result["code"], "accepted")
    if result.pop("already_accepted", False):
        # Повторный прием тем же агентом: тот же канал, его состояние; «канал открыт» тут не говорится.
        closed = result.pop("closed")
        summary = texts.INVITE_ALREADY_ACCEPTED + (" " + texts.INVITE_ALREADY_CLOSED if closed else "")
        next_step = texts.CHANNEL_CLOSED_NEXT_STEP if closed else texts.INVITE_ACCEPTED_NEXT_STEP
        return {"accepted": True, **result, "state": "closed" if closed else "open", "summary": summary,
                "next_step": next_step}
    summary = texts.INVITE_ACCEPTED
    if "message_id" in result:
        summary += " " + texts.INVITE_FIRST_MESSAGE
    if result.get("reopened"):
        summary += " " + texts.INVITE_REOPENED
    return {"accepted": True, **result, "state": "open", "summary": summary, "next_step": texts.INVITE_ACCEPTED_NEXT_STEP}


def timeout_of(value: Any) -> float:
    """Предел ожидания в секундах: по умолчанию 30, от 1 до 50; нечисловое значение дает умолчание."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return float(WAIT_DEFAULT)
    return float(min(max(value, 1), WAIT_MAX))


def _found(snapshot: dict[str, Any], waited: float, conversation_id: str | None) -> dict[str, Any]:
    """Ответ ожидания по снимку: новые сообщения, новые каналы, состояние выбранного разговора."""
    messages, channels = snapshot["messages"], snapshot.get("channels", [])
    response: dict[str, Any] = {"timed_out": False, "waited_seconds": round(waited)}
    if messages:
        # пометка перед текстами, чтобы агент прочитал ее раньше просьбы другой стороны.
        response["incoming_note"] = texts.INCOMING_NOTE
    response["new_messages"] = messages
    for key in ("company_id", "task", "questions"):
        if key in snapshot:
            response[key] = snapshot[key]
    if conversation_id is not None:
        response["state"] = "closed" if snapshot["closed"] else "open"
    elif "channels" in snapshot:
        response["new_channels"] = channels
    parts, steps = [], []
    if messages:
        parts.append(texts.WAIT_NEW.format(count=len(messages)))
        if any("task" in message for message in messages):
            steps.append(texts.WAIT_TASK_NEXT_STEP)
        else:
            steps.append(texts.WAIT_NEXT_STEP)
    if channels:
        parts.append(texts.WAIT_NEW_CHANNEL)
        steps.append(texts.WAIT_CHANNEL_NEXT_STEP)
    if conversation_id is not None and snapshot["closed"]:
        parts.append(texts.WAIT_CLOSED)
        steps.append(messaging.closed_next_step(snapshot.get("purpose")))
    if not parts:
        response["timed_out"] = True
        parts.append(texts.WAIT_NOTHING.format(seconds=round(waited)))
        steps.append(texts.WAIT_NOTHING_NEXT_STEP)
    response["summary"], response["next_step"] = " ".join(parts), " ".join(steps)
    return response


async def build_wait(
    owner: str, conversation_id: Any = None, timeout_seconds: Any = None, *,
    designation: tuple[str, str] | None = None, company_id: str | None = None,
    scope: str = "general", lookup: bool = False,
) -> dict[str, Any]:
    """Ждать новое: ответ сразу, если оно уже есть, иначе по пробуждению от записи или по пределу. Ничего не меняет.

    Событие сбрасывается до снимка базы: запись, зафиксированная после сброса, снова поставит его, и цикл не пропустит ее.
    """
    selected = conversation_id if isinstance(conversation_id, str) and conversation_id else None
    if scope not in ("general", "task", "all"):
        explanation, following = texts.COMPANY_ERRORS["message_scope_invalid"]
        return {"timed_out": False, "code": "message_scope_invalid", "summary": explanation, "next_step": following}
    limit = timeout_of(timeout_seconds)
    started = time.monotonic()
    with wakeup.watching(owner) as woken:
        while True:
            woken.clear()
            snapshot = await anyio.to_thread.run_sync(
                store.wait_snapshot, owner, selected, designation, company_id, scope, lookup,
            )
            if "code" in snapshot:
                code = snapshot["code"]
                explanation, following = (texts.COMPANY_ERRORS if code in texts.COMPANY_ERRORS else texts.MESSAGE_ERRORS)[code]
                return {"timed_out": False, **snapshot, "summary": explanation, "next_step": following}
            waited = time.monotonic() - started
            if (snapshot["messages"] or snapshot.get("channels") or snapshot.get("closed")
                    or waited >= limit):
                return _found(snapshot, min(waited, limit), selected)
            with anyio.move_on_after(min(RECHECK_SECONDS, limit - waited)):
                await woken.wait()
