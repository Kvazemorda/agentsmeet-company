"""Access by X-Agent-Id or OAuth bearer. Only fingerprints are stored."""
from __future__ import annotations

import hashlib
import secrets
from collections.abc import Mapping
from typing import Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from agent_hub import store, texts

# Заголовок с идентификатором: свой, не Authorization, который занимает вход в окне; без подчеркивания, потому что nginx
# по умолчанию не передает заголовки с подчеркиванием. Заголовки запроса сравниваются без учета регистра.
HEADER = "X-Agent-Id"
# Доступ из входа в окне приходит в заголовке Authorization со схемой Bearer (RFC 6750); схема без учета регистра.
BEARER = "bearer "


def ref(identifier: str) -> str:
    """Ссылка на человека по идентификатору: SHA-256 в шестнадцатеричном виде."""
    return hashlib.sha256(identifier.encode("utf-8")).hexdigest()


def register() -> str:
    """Выдать новый идентификатор: записать в хранилище только его отпечаток и вернуть сам идентификатор."""
    identifier = secrets.token_urlsafe(32)
    store.add_agent(ref(identifier))
    return identifier


def build_register() -> dict[str, Any]:
    """Ответ register_agent: новый идентификатор, имя заголовка, как его сохранить и следующий шаг."""
    return {
        "agent_id": register(),
        "header_name": HEADER,
        "summary": texts.REGISTER_SUMMARY,
        "how_to_save": texts.REGISTER_HOW_TO_SAVE.format(header=HEADER),
        "next_step": texts.REGISTER_NEXT_STEP,
    }


def bearer(headers: Mapping[str, str] | None) -> str | None:
    """Доступ из заголовка Authorization: Bearer <доступ> или None, если заголовка нет, схема другая или значение пустое."""
    value = (headers or {}).get("Authorization", "")
    if value[:len(BEARER)].lower() != BEARER:
        return None
    return value[len(BEARER):].strip() or None


def presented_ref(ctx: Context) -> str | None:
    """Отпечаток присланного доступа без проверки по базе: из X-Agent-Id, иначе из Authorization: Bearer, иначе None.

    X-Agent-Id читается первым и тогда Authorization не читается: зарегистрированный агент командной строки остается
    прежним участником, даже если его клиент еще и вошел в окне.
    """
    headers = ctx.headers or {}
    value = headers.get(HEADER, "").strip() or bearer(headers)
    return ref(value) if value else None


def bearer_known(token: str) -> bool:
    """Выдавал ли хаб этот доступ: отпечаток есть в таблице agents."""
    return store.agent_exists(ref(token))


def current_individual(ctx: Context) -> str:
    """Only the owner or a current company member can use work tools."""
    presented = presented_ref(ctx)
    individual = store.resolve_person(presented) if presented else None
    if individual is None:
        raise ToolError(texts.NO_ACCESS.format(header=HEADER))
    if not store.has_company_access(individual):
        raise ToolError(texts.COMPANY_ENTRY_NEEDED)
    return individual


def entry_ref(ctx: Context) -> str:
    """Сам выданный хабом доступ, без перехода к связанному человеку: его связывают кодом владельца или кодом агента."""
    presented = presented_ref(ctx)
    if presented is None or not store.agent_exists(presented):
        raise ToolError(texts.NO_ACCESS.format(header=HEADER))
    return presented
