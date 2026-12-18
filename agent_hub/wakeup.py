"""Пробуждение ожидающих wait_for_message сразу после записи.

Ожидающий регистрируется по своему человеку (person.ref) вместе с циклом событий и asyncio.Event. Хранилище после
успешной записи (сообщение, прием приглашения, закрытие) называет людей разговора, и notify будит их ожидания из
любого потока через call_soon_threadsafe: синхронные инструменты SDK пишут в потоках пула, ожидание живет в цикле
событий, в тестах у вызовов разные циклы. Реестр только в памяти процесса; хаб работает одним процессом uvicorn.
Модуль ничего не пишет в журнал и не знает о содержании сообщений.
"""
from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

_lock = threading.Lock()
_waiting: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}


@contextmanager
def watching(person: str, *additional: str) -> Iterator[asyncio.Event]:
    """Зарегистрировать ожидание человека на время блока; событие ставится при новой записи для него."""
    entry = (asyncio.get_running_loop(), asyncio.Event())
    owners = {person, *additional}
    with _lock:
        for owner in owners:
            _waiting.setdefault(owner, set()).add(entry)
    try:
        yield entry[1]
    finally:
        with _lock:
            for owner in owners:
                group = _waiting[owner]
                group.discard(entry)
                if not group:
                    del _waiting[owner]


def notify(persons: Iterable[str]) -> None:
    """Разбудить все ожидания названных людей; закрытый цикл событий пропускается."""
    with _lock:
        entries = [entry for person in set(persons) for entry in _waiting.get(person, ())]
    for loop, event in entries:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass
