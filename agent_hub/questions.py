"""Состояния рабочих вопросов: вид сообщения, цепочка вопроса, кого ждем, счетчики и отбор.

Модуль только считает: базу читает и пишет store.py. Вопрос, ответы его автора и ответы получателя составляют одну
цепочку. Состояние хранится у вопроса, у реплик цепочки есть question_id. Сообщения, отправленные до схемы 3, своей
строки состояния не имеют: их вид и состояние выводятся из прежних полей (received, at_human, reply_to, итог задачи),
время таких событий хаб не знает и отдает null.
Поле new отвечает на вопрос «будить ли агента», поле status на вопрос «чем кончилось».
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from agent_hub import filelinks

NEW, IN_PROGRESS, DONE = "new", "in_progress", "done"
WAITING = ("agent", "human", "author")
VIEWS = ("new", "waiting_me", "waiting_human", "waiting_them", "done")
VIEW_LIMIT = 20
# Реплики автора вопроса: их текст нужен получателю до итогового ответа.
ASKED = ("question", "addition", "return")
_THREADED = ("progress", "addition", "return", "answer")
_LINK_FIELDS = ("status", "waiting_for", "status_at", "outcome", "previous_outcome", "answer_message_id", "closed_by",
                "closed_reason")


@dataclass
class State:
    """Состояние одного сообщения; у вопроса это состояние всей цепочки."""

    message_id: str
    seq: int
    sender: str
    received: bool
    kind: str | None
    type: str
    question_id: str | None = None
    sent_at: int | None = None
    status: str = NEW
    waiting_for: str | None = None
    status_at: int | None = None
    outcome: str | None = None
    answer_id: str | None = None

    @property
    def root(self) -> str | None:
        """Номер вопроса, к которому относится сообщение; у вопроса его собственный."""
        return self.message_id if self.type == "question" else self.question_id


def read(rows: Iterable[Any], *, hub: bool = False) -> dict[str, State]:
    """Состояния всех сообщений одного разговора; rows идут по порядку отправки, hub значит разговор с самим хабом."""
    states: dict[str, State] = {}
    for row in rows:
        common = {"message_id": row["id"], "seq": row["seq"], "sender": row["sender"], "received": bool(row["received"]),
                  "kind": row["kind"]}
        if row["state_type"] is not None:
            states[row["id"]] = State(
                **common, type=row["state_type"], question_id=row["state_question"], sent_at=row["sent_at"],
                status=row["state_status"], waiting_for=row["waiting_for"], status_at=row["status_at"],
                outcome=row["state_outcome"], answer_id=row["state_answer"],
            )
            continue
        target = states.get(row["reply_to"]) if row["reply_to"] is not None else None
        state = State(**common, type="info", status=DONE if row["received"] else NEW)
        if row["kind"] == "question" or (row["kind"] is None and row["reply_to"] is None and not hub):
            state.type = "question"
            state.answer_id, state.outcome = row["answer_id"], row["task_outcome"]
            if state.status == NEW and row["at_human"]:
                state.status, state.waiting_for = IN_PROGRESS, "human"
        elif target is not None and target.type == "question" and target.answer_id in (None, row["id"]):
            # Первый ответ закрывал вопрос, следующие ответы без задачи приходили обычными репликами.
            state.type, state.question_id = "answer", target.message_id
            if target.status == DONE:
                target.answer_id = row["id"]
        states[row["id"]] = state
    return states


def chain(states: dict[str, State], question: State) -> list[State]:
    """Вопрос и все его реплики по порядку."""
    return [state for state in states.values() if state.root == question.message_id]


def later_return(states: dict[str, State], question: State, seen: int) -> State | None:
    """Последний возврат после названного сообщения: такой ответ писался по прежнему кругу вопроса.

    Возврат мог уже взять другой агент того же человека, поэтому его состояние не важно.
    """
    found = [state for state in chain(states, question) if state.type == "return" and state.seq > seen]
    return found[-1] if found else None


def decide(
    states: dict[str, State], original: State | None, own: str, *, waiting_for: str | None, reopen: bool,
    needs_reply: bool | None, outcome: str | None, new_task: bool,
) -> dict[str, Any]:
    """Чем станет новое сообщение: {"type", "question"}, готовый итоговый ответ {"answered"} либо отказ {"code"}.

    new_task: к реплике на сообщение без задачи впервые названа задача. Такая реплика начинает вопрос по этой задаче и
    итога не принимает; прежний вопрос при этом закрывается без ответа.
    """
    if waiting_for is not None and waiting_for not in WAITING:
        return {"code": "waiting_for_invalid"}
    if (waiting_for is not None and (outcome is not None or reopen or needs_reply)) or (
            reopen and (outcome is not None or needs_reply is not None)):
        return {"code": "question_choice_conflict"}
    question = states.get(original.root) if original is not None and original.root is not None else None
    if question is not None and question.sender != own and original.type in ASKED:
        finished, late = question.status == DONE, original.type != "question" and original.status == NEW
        if reopen:
            return {"code": "question_reopen_unavailable"}
        if new_task and outcome is not None:
            return {"code": "question_outcome_unavailable"}
        if waiting_for is not None and finished:
            return {"code": "question_already_answered", "message_id": original.message_id,
                    **({"answer_message_id": question.answer_id} if question.answer_id else {}), "state": "answered"}
        if finished and question.answer_id is not None and not late and (original.kind == "question" or outcome is not None):
            return {"answered": question.answer_id, "question": question}
        if not finished or question.answer_id is None:
            returned = later_return(states, question, original.seq)
            if returned is not None:
                return {"code": "question_returned", "message_id": returned.message_id}
            if waiting_for is not None:
                return {"type": "progress", "question": question}
            if new_task and needs_reply is not False:
                return {"type": "question", "question": None}
            if needs_reply:
                return {"code": "question_choice_conflict"}
            if original.kind == "question" and not (outcome and outcome.strip()):
                return {"code": "question_outcome_required"}
            return {"type": "answer", "question": question}
    if waiting_for is not None:
        return {"code": "question_progress_unavailable"}
    if outcome is not None:
        return {"code": "question_outcome_unavailable"}
    asked_by_me = question is not None and question.sender == own
    if reopen:
        if not asked_by_me:
            return {"code": "question_reopen_unavailable"}
        return {"type": "return" if question.status == DONE else "addition", "question": question}
    if asked_by_me and original.type == "progress" and question.status != DONE and needs_reply is not False:
        return {"type": "addition", "question": question}
    if original is None:
        return {"type": "info" if needs_reply is False else "question", "question": None}
    return {"type": "question" if needs_reply or (needs_reply is None and new_task) else "info", "question": None}


def ended(question: State, unreachable: str | None) -> bool:
    """Вопрос закончен: на него ответили, его подтвердили или ответа ждать уже не от кого."""
    return question.status == DONE or unreachable is not None


def is_new(states: dict[str, State], state: State, incoming: bool, unreachable: str | None) -> bool:
    """Ждет ли входящее своего агента.

    unreachable: причина, по которой ответа уже не будет. Она снимает только уточнение к своему вопросу; непрочитанный
    вопрос от вышедшего коллеги остается новым, пока его не подтвердят.
    """
    if not incoming or state.received or state.status != NEW:
        return False
    return state.type != "progress" or (state.waiting_for == "author" and not ended(states[state.question_id], unreachable))


def describe(state: State, unreachable: str | None, recipient: dict[str, Any]) -> dict[str, Any]:
    """Новые поля сообщения в ответах хаба; recipient это карточка получателя, он же закрывает вопрос.

    unreachable передается только для своих вопросов: их уже некому закрыть.
    """
    fields: dict[str, Any] = {"type": state.type}
    if state.type in _THREADED:
        fields["question_id"] = state.question_id
    fields["sent_at"] = filelinks.stamp(state.sent_at)
    if state.type == "progress":
        fields["waiting_for"] = state.waiting_for
    elif state.type == "info":
        fields.update(status=state.status, status_at=filelinks.stamp(state.status_at))
    elif state.type == "question":
        fields.update(_question_fields(state, unreachable, recipient))
    return fields


def _question_fields(question: State, unreachable: str | None, recipient: dict[str, Any]) -> dict[str, Any]:
    previous = {"previous_outcome": question.outcome} if question.outcome and question.answer_id is None else {}
    if question.status != DONE:
        if unreachable is not None:
            # Время ухода коллеги или закрытия разговора хаб не хранит.
            return {"status": DONE, "status_at": None, "closed_reason": unreachable, **previous}
        waiting = {"waiting_for": question.waiting_for} if question.status == IN_PROGRESS else {}
        return {"status": question.status, **waiting, "status_at": filelinks.stamp(question.status_at), **previous}
    fields: dict[str, Any] = {
        "status": DONE, "status_at": filelinks.stamp(question.status_at),
        "closed_reason": "answered" if question.answer_id else "acknowledged",
        "closed_by": {key: recipient[key] for key in ("member_address", "display_name", "departed") if key in recipient},
    }
    if question.answer_id:
        fields["answer_message_id"] = question.answer_id
        if question.outcome:
            fields["outcome"] = question.outcome
    return {**fields, **previous}


def link(entry: dict[str, Any]) -> dict[str, Any]:
    """Состояние вопроса без текста, рядом с репликой его цепочки; entry это запись самого вопроса."""
    return {"question_id": entry["message_id"], **{key: entry[key] for key in _LINK_FIELDS if key in entry}}


def _asked(entry: dict[str, Any], view: str) -> bool:
    """Подходит ли запись вопроса под отбор; новые сообщения считаются отдельно, они бывают любого вида."""
    if view == "done":
        return entry["status"] == DONE
    incoming, waiting = entry["direction"] == "incoming", entry.get("waiting_for")
    if view == "waiting_human":
        return incoming and waiting == "human"
    mine = waiting in ("agent", "human") if incoming else waiting == "author"
    if view == "waiting_me":
        return entry["status"] == IN_PROGRESS and mine
    return entry["status"] != DONE and not mine and not (incoming and entry["status"] == NEW)


def counts(groups: list[dict[str, Any]]) -> dict[str, int]:
    """Сколько новых сообщений и вопросов каждого отбора в рабочих разговорах."""
    entries = [entry for group in groups for entry in group["messages"]]
    asked = [entry for entry in entries if entry["type"] == "question"]
    return {"new": sum(entry["new"] for entry in entries),
            **{view: sum(_asked(entry, view) for entry in asked) for view in VIEWS[1:]}}


def select(groups: list[dict[str, Any]], view: str) -> tuple[list[dict[str, Any]], int]:
    """Сообщения одного отбора и число непоказанных.

    Новые и ожидающие идут с самых давних: они ждут дольше всех. Завершенные идут с последних. Вместе с вопросом
    отдаются те его реплики, у которых текст еще есть.
    """
    entries = [entry for group in groups for entry in group["messages"]]
    if view == "new":
        found = [entry for entry in entries if entry["new"]]
        found.sort(key=lambda entry: entry["sent_at"] or "")
        return found[:VIEW_LIMIT], max(0, len(found) - VIEW_LIMIT)
    asked = [entry for entry in entries if entry["type"] == "question" and _asked(entry, view)]
    asked.sort(key=lambda entry: entry["status_at"] or entry["sent_at"] or "")
    if view == "done":
        asked.reverse()
    replies: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        if entry.get("question_id") and entry["text"] is not None:
            replies.setdefault(entry["question_id"], []).append(entry)
    shown = [entry for question in asked[:VIEW_LIMIT] for entry in (question, *replies.get(question["message_id"], []))]
    return shown, max(0, len(asked) - VIEW_LIMIT)
