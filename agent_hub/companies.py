"""Ответы MCP для компаний, проектов и легких задач."""

from __future__ import annotations

import hmac
import os
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Any

from agent_hub import channels, filelinks, person, store, texts
from agent_hub.settings import SUPPORT_ADDRESSES

INVITE_FRAGMENT = "company_invite"
_DESIGNATION = re.compile(r"([A-Z]+)-([1-9][0-9]*)")
clock = time.time


def _text(value: Any) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _result(result: dict[str, Any], flag: str) -> dict[str, Any]:
    if "code" not in result:
        return {flag: True, **result}
    summary, next_step = texts.COMPANY_ERRORS[result["code"]]
    return {flag: False, **result, "summary": summary, "next_step": next_step}


def support(owner: str, company_id: str | None = None) -> str:
    """Контакт поддержки из состава своих компаний с пояснением или пустая строка, если его нет."""
    contacts = store.support_contacts(owner, SUPPORT_ADDRESSES, company_id)
    return texts.support_note(contacts) if contacts else ""


def _inbox_first(owner: str, after: str, company_id: str | None = None) -> str:
    """Следующий шаг после подключения: сначала вопрос о входящих и рядом поддержка, затем остальное."""
    return " ".join(part for part in (texts.FIRST_STEP, support(owner, company_id), after) if part)


def create(owner: str, name: Any, display_name: Any) -> dict[str, Any]:
    """Создать компанию по названию и объяснить, что видно коллегам и как начать работу."""
    if store.hub_owner() != owner:
        return _result({"code": "company_owner_required"}, "created")   # компании создает владелец
    name = _text(name)
    if name is None:
        return _result({"code": "company_name_required"}, "created")
    created = store.create_company(owner, name, _text(display_name))
    return {
        "created": True, **created,
        "summary": texts.COMPANY_CREATED, "what_the_hub_stores": texts.COMPANY_STORES,
        "next_step": _inbox_first(owner, texts.COMPANY_FIRST_STEPS, created["company_id"]),
    }


def list_for(owner: str) -> dict[str, Any]:
    return {"companies": store.list_companies(owner)}


def get(owner: str, company_id: str) -> dict[str, Any]:
    return _result(store.get_company(owner, company_id), "found")


def invite_link(code: str) -> str:
    return f"{texts.SITE}/?{INVITE_FRAGMENT}={code}"


def create_invite(owner: str, company_id: str) -> dict[str, Any]:
    """Приглашение для пересылки коллегам с тем же сроком, что у приглашения пары."""
    code = secrets.token_urlsafe(16)
    expires_at = int(clock()) + channels.INVITE_SECONDS
    result = store.create_company_invite(owner, company_id, person.ref(code), expires_at)
    if "code" in result:
        return _result(result, "created")
    stamp = datetime.fromtimestamp(expires_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # в своей установке ссылка ведет на страницу с готовыми шагами для агента, код в адресе виден серверу.
    link = invite_link(code)
    return {
        "created": True, **result, "invite_code": code, "invite_link": link, "expires_at": stamp,
        "forward_text": {
            language: text.format(name=result["name"], link=link, code=code, expires_at=stamp)
            for language, text in texts.COMPANY_FORWARD_TEXT.items()
        },
        "summary": texts.COMPANY_INVITE_CREATED,
    }


def join(presented: str | None, invite: Any, display_name: Any, role: Any) -> dict[str, Any]:
    """Вступление по ссылке: без доступа хаб выдает новый вместе со вступлением, одним шагом.

    presented это отпечаток присланного доступа или None. Присланный, но не выданный хабом доступ получает отказ,
    чтобы агент со сломанным подключением не стал вторым человеком незаметно.
    """
    identifier = None
    if presented is None:
        identifier = secrets.token_urlsafe(32)
        owner = person.ref(identifier)
    else:
        owner = store.resolve_person(presented)
        if owner is None:
            return {"accepted": False, "code": "access_unknown",
                    "summary": texts.JOIN_ACCESS_UNKNOWN, "next_step": texts.JOIN_ACCESS_UNKNOWN_NEXT}
    code = channels.invite_code(invite, fragment=INVITE_FRAGMENT)
    if code is None:
        return _result({"code": "company_invite_unavailable"}, "accepted")
    answer = _result(store.accept_company_invite(
        owner, person.ref(code), int(clock()), _text(display_name), _text(role),
        invite_seconds=channels.INVITE_SECONDS, new_agent=identifier is not None,
    ), "accepted")
    if answer["accepted"]:
        after = texts.JOINED_NEXT_STEP
        if identifier is not None:
            answer.update(texts.join_saved_access(identifier))
            after = texts.JOIN_CHECK
        answer["next_step"] = _inbox_first(owner, after, answer["company_id"])
    return answer


def join_by_code(code: Any) -> dict[str, Any]:
    """Одноразовый код агента в обмен на новый доступ того же участника: так его получает слушатель входящих."""
    code = _text(code)
    identifier = secrets.token_urlsafe(32)
    answer = _result({"code": "link_code_unavailable"} if code is None else
                     store.link_agent(person.ref(identifier), person.ref(code), int(clock()), new_agent=True), "linked")
    if not answer["linked"]:
        return {**answer, "status": "refused", "next_step": texts.LISTENER_CODE_AGAIN}
    return {**answer, "status": "linked", "agent_id": identifier, "header_name": person.HEADER,
            "summary": texts.LISTENER_LINKED}


def update_profile(owner: str, company_id: str, fields: Any) -> dict[str, Any]:
    """Меняются только свое имя или роль. Пустая роль удаляет ее из списка."""
    request_error = None
    normalized = {}
    if not isinstance(fields, dict) or set(fields) - {"display_name", "role"}:
        request_error = "company_profile_fields"
    else:
        normalized = {key: _text(value) for key, value in fields.items()}
        if "display_name" in normalized and normalized["display_name"] is None:
            request_error = "company_display_name_required"
        elif "role" in fields and fields["role"] is not None and not isinstance(fields["role"], str):
            request_error = "company_profile_fields"
    return _result(store.update_company_profile(owner, company_id, normalized, request_error), "updated")


def _key(value: Any) -> str:
    key = _text(value) or ""
    # Верхний регистр не должен превращать нелатинские исходные символы в допустимый ключ.
    return key.upper() if key.isascii() else key


def _designation(value: Any) -> tuple[str, str] | None:
    matched = _DESIGNATION.fullmatch(_key(value))
    return (matched[1], matched[2]) if matched else None


def _addresses(value: Any) -> set[str] | None:
    if isinstance(value, list) and all(isinstance(item, str) and item for item in value):
        return set(value)
    return None


def create_project(owner: str, company_id: str, name: Any, key: Any) -> dict[str, Any]:
    return _result(store.create_company_project(owner, company_id, _text(name), _key(key)), "created")


def create_task(
    owner: str, company_id: str, project_key: Any, title: Any, description: Any,
    member_addresses: Any, tracker_url: Any,
) -> dict[str, Any]:
    addresses = set() if member_addresses is None else _addresses(member_addresses)
    result = store.create_company_task(
        owner, company_id, _key(project_key), _text(title), _text(description), addresses, _text(tracker_url),
    )
    if "code" in result:
        return _result(result, "created")
    return {"created": True, "task": result, "task_file_guidance": texts.TASK_FILE_GUIDANCE}


def read_tasks(owner: str, company_id: str | None, designation: Any) -> dict[str, Any]:
    result = store.read_company_tasks(owner, company_id, _designation(designation), lookup=designation is not None)
    answer = _result(result, "found")
    if answer["found"] and ("task" in answer or answer.get("projects")):
        answer["task_file_guidance"] = texts.TASK_FILE_GUIDANCE
    return answer


def _task_fields(fields: Any) -> tuple[dict[str, Any], str | None]:
    if not isinstance(fields, dict) or set(fields) - {"title", "description", "tracker_url", "state", "member_addresses",
                                                      "remove_files"}:
        return {}, "task_fields_invalid"
    result = {}
    for key in ("title", "description", "tracker_url"):
        if key in fields:
            value = fields[key]
            if value is not None and not isinstance(value, str):
                return {}, "task_fields_invalid"
            result[key] = _text(value)
    if "title" in result and result["title"] is None:
        return {}, "task_title_required"
    if "state" in fields:
        if fields["state"] not in ("open", "closed"):
            return {}, "task_state_invalid"
        result["state"] = fields["state"]
    if "member_addresses" in fields:
        addresses = _addresses(fields["member_addresses"])
        if addresses is None:
            return {}, "task_members_unavailable"
        result["member_addresses"] = addresses
    if "remove_files" in fields:
        removed = fields["remove_files"]
        if not isinstance(removed, list) or not all(isinstance(item, str) and item for item in removed):
            return {}, "task_fields_invalid"
        result["remove_files"] = set(removed)
    return result, None


def update_task(owner: str, company_id: str, designation: Any, fields: Any) -> dict[str, Any]:
    normalized, request_error = _task_fields(fields)
    result = store.update_company_task(owner, company_id, _designation(designation), normalized, request_error)
    if "code" in result:
        return _result(result, "updated")
    return {"updated": True, "task": result}


def set_participation(owner: str, company_id: str, designation: Any, text: Any) -> dict[str, Any]:
    result = store.set_task_participation(owner, company_id, _designation(designation), _text(text))
    if "code" in result:
        return _result(result, "updated")
    return {"updated": True, "task": result}


def leave(owner: str, company_id: str) -> dict[str, Any]:
    answer = _result(store.leave_company(owner, company_id), "left")
    if answer["left"]:
        answer["summary"] = texts.COMPANY_LEFT_LAST if answer["company_deleted"] else texts.COMPANY_LEFT
    return answer


def remove_member(owner: str, company_id: str, member_address: str) -> dict[str, Any]:
    return _result(store.remove_company_member(owner, company_id, member_address,
                                               now=int(clock())), "removed")


OWNER_CODE_ENV = "AGENT_HUB_OWNER_CODE"


def claim_owner(ref: str, code: Any) -> dict[str, Any]:
    """Код владельца из настроек установки; читается при каждом вызове, смена кода не меняет владельца."""
    expected = os.environ.get(OWNER_CODE_ENV, "").strip()
    given = _text(code) or ""
    if not expected or not hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8")):
        return _result({"code": "owner_code_invalid"}, "claimed")
    answer = _result(store.claim_owner(ref), "claimed")
    if answer["claimed"]:
        answer.update(summary=texts.OWNER_CLAIMED, next_step=_entry_next_step(ref, texts.COMPANY_OWNER_WORK))
    return answer


def _entry_next_step(ref: str, after: str) -> str:
    """Шаг после кода: у владельца без компании сначала ее создание, входящие предложит ответ create_company."""
    owner = store.resolve_person(ref)
    return _inbox_first(owner, after) if store.list_companies(owner) else texts.COMPANY_OWNER_NEXT_STEP


def create_link_code(owner: str) -> dict[str, Any]:
    """Одноразовый код для второго агента того же человека, с тем же сроком, что у приглашения."""
    code = secrets.token_urlsafe(16)
    expires_at = int(clock()) + channels.INVITE_SECONDS
    store.create_link_code(owner, person.ref(code), expires_at)
    stamp = datetime.fromtimestamp(expires_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"created": True, "link_code": code, "expires_at": stamp,
            "summary": texts.LINK_CODE_CREATED, "next_step": texts.LINK_CODE_NEXT_STEP.format(code=code)}


def link(ref: str, code: Any) -> dict[str, Any]:
    """Второй агент передает код и дальше работает как тот же человек."""
    code = _text(code)
    if code is None:
        return _result({"code": "link_code_unavailable"}, "linked")
    answer = _result(store.link_agent(ref, person.ref(code), int(clock())), "linked")
    if answer["linked"]:
        answer.update(summary=texts.AGENT_LINKED, next_step=_entry_next_step(ref, texts.AGENT_LINKED_NEXT_STEP))
    return answer


def send_test(owner: str, company_id: str, designation: Any) -> dict[str, Any]:
    """Пробное сообщение от хаба в свой ящик, чтобы проверить прием без участия коллеги."""
    result = _result(store.test_message(owner, company_id, _designation(designation), texts.TEST_MESSAGE,
                                        lookup=designation is not None), "sent")
    if result["sent"]:
        result.update(summary=texts.TEST_SENT, next_step=texts.TEST_SENT_NEXT_STEP)
    return result


def delete(owner: str, company_id: str) -> dict[str, Any]:
    answer = _result(store.delete_company(owner, company_id), "deleted")
    if answer["deleted"]:
        answer["summary"] = texts.COMPANY_ERRORS["company_deleted"][0]
    return answer


# Место под файл: размер и место компании проверяются до загрузки, байты идут по ссылке мимо MCP.
_BAD_NAME = re.compile(r"[/\\\x00-\x1f\x7f]")


def request_upload(owner: str, company_id: str, file_name: Any, size_bytes: Any, designation: Any) -> dict[str, Any]:
    name = file_name.strip() if isinstance(file_name, str) else ""
    if not name or len(name) > 255 or _BAD_NAME.search(name) or name in (".", ".."):
        return _result({"code": "file_name_invalid"}, "reserved")
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes <= 0:
        return _result({"code": "file_size_invalid"}, "reserved")
    now = int(filelinks.clock())
    lookup = designation is not None
    result = store.reserve_file(owner, company_id, _designation(designation) if lookup else None, name, size_bytes, now,
                                lookup=lookup)
    if "code" in result:
        return _result(result, "reserved")
    until = now + filelinks.UPLOAD_SECONDS
    token = filelinks.sign(result.pop("key"), filelinks.UPLOAD, result["file_id"], result.pop("member_address"), until)
    link = filelinks.url(filelinks.UPLOAD, token)
    return {
        "reserved": True, **result, "upload_url": link, "upload_expires_at": filelinks.stamp(until), "method": "PUT",
        "commands": filelinks.upload_commands(link, name), "script_urls": filelinks.script_urls(),
        "summary": texts.FILE_RESERVED,
        "next_step": texts.FILE_RESERVED_TASK if result["attached_to"]["kind"] == "task" else texts.FILE_RESERVED_MESSAGE,
    }
