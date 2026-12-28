"""SQLite storage for company access, work records, messages and work files.

Schema 2 adds work files: company_files (one row per task or message file) and hub_secrets (the key that signs file
links). The upgrade creates empty tables; the key appears with the first upload request. File bytes live in the files
directory next to the database (files_root) as <company>/<file id>; file names exist only in the database. Bytes are
erased only after the transaction that removes them commits (remove).
Schema 3 adds the states of work messages (company_message_states). The upgrade creates one empty table and changes no
existing rows: the kind and state of earlier messages are derived from the old fields (questions.py), and a row appears
with the first action on them. The old fields received, at_human and kind and the task outcomes are still filled in.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent_hub import filelinks, questions, wakeup
from agent_hub.settings import COMPANY_FILES_MAX_BYTES, FILE_MAX_BYTES

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "hub.db"
SCHEMA_VERSION = 3
CHANNEL = "direct"
COMPANY_PREFIX = "company:"
HUB_PERSON = "hub-team"   # служебный отправитель проб доставки, в составе компаний его нет

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS agents (ref TEXT PRIMARY KEY)",
    """CREATE TABLE participants (
        id TEXT PRIMARY KEY, person TEXT NOT NULL, purpose TEXT NOT NULL,
        UNIQUE (person, purpose), UNIQUE (id, purpose))""",
    """CREATE TABLE conversations (
        id TEXT PRIMARY KEY, purpose TEXT NOT NULL,
        participant_low TEXT NOT NULL, participant_high TEXT NOT NULL,
        blocked INTEGER NOT NULL DEFAULT 0 CHECK (blocked IN (0, 1)),
        CHECK (participant_low < participant_high),
        UNIQUE (purpose, participant_low, participant_high),
        FOREIGN KEY (participant_low, purpose) REFERENCES participants (id, purpose),
        FOREIGN KEY (participant_high, purpose) REFERENCES participants (id, purpose))""",
    """CREATE TABLE messages (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
        conversation_id TEXT NOT NULL REFERENCES conversations (id),
        sender TEXT NOT NULL REFERENCES participants (id),
        reply_to TEXT REFERENCES messages (id), body TEXT,
        received INTEGER NOT NULL DEFAULT 0 CHECK (received IN (0, 1)))""",
    "CREATE INDEX messages_conversation ON messages (conversation_id, seq)",
)
CHANNEL_SCHEMA = (
    """CREATE TABLE invites (
        code_ref TEXT PRIMARY KEY, creator TEXT NOT NULL REFERENCES participants (id),
        expires_at INTEGER NOT NULL, creator_label TEXT,
        conversation_id TEXT REFERENCES conversations (id))""",
    """CREATE TABLE channel_labels (
        conversation_id TEXT NOT NULL REFERENCES conversations (id),
        participant TEXT NOT NULL REFERENCES participants (id), label TEXT NOT NULL,
        PRIMARY KEY (conversation_id, participant))""",
)
COMPANY_SCHEMA = (
    """CREATE TABLE companies (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, creator_address TEXT NOT NULL,
        FOREIGN KEY (id, creator_address) REFERENCES company_members (company_id, member_address)
            DEFERRABLE INITIALLY DEFERRED)""",
    """CREATE TABLE company_members (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, company_id TEXT NOT NULL REFERENCES companies (id) ON DELETE CASCADE,
        person TEXT NOT NULL REFERENCES agents (ref), member_address TEXT NOT NULL, display_name TEXT, role TEXT,
        UNIQUE (company_id, person), UNIQUE (company_id, member_address))""",
    "CREATE INDEX company_members_person ON company_members (person, company_id)",
    """CREATE TABLE company_invites (
        code_ref TEXT PRIMARY KEY, company_id TEXT NOT NULL REFERENCES companies (id) ON DELETE CASCADE,
        expires_at INTEGER NOT NULL)""",
    """CREATE TABLE company_projects (
        company_id TEXT NOT NULL REFERENCES companies (id) ON DELETE CASCADE,
        project_key TEXT NOT NULL, name TEXT NOT NULL, last_number INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (company_id, project_key))""",
    """CREATE TABLE company_tasks (
        company_id TEXT NOT NULL, project_key TEXT NOT NULL, number INTEGER NOT NULL, title TEXT NOT NULL,
        description TEXT, tracker_url TEXT, state TEXT NOT NULL CHECK (state IN ('open', 'closed')),
        creator_address TEXT NOT NULL, PRIMARY KEY (company_id, project_key, number),
        FOREIGN KEY (company_id, project_key) REFERENCES company_projects (company_id, project_key) ON DELETE CASCADE)""",
    """CREATE TABLE company_task_members (
        company_id TEXT NOT NULL, project_key TEXT NOT NULL, number INTEGER NOT NULL,
        member_address TEXT NOT NULL, participation TEXT,
        PRIMARY KEY (company_id, project_key, number, member_address),
        FOREIGN KEY (company_id, project_key, number) REFERENCES company_tasks (company_id, project_key, number)
            ON DELETE CASCADE,
        FOREIGN KEY (company_id, member_address) REFERENCES company_members (company_id, member_address)
            ON DELETE CASCADE)""",
    "CREATE INDEX company_task_members_address ON company_task_members (company_id, member_address)",
    "CREATE TABLE company_deletion_marks (mark TEXT PRIMARY KEY)",
)


COMPANY_MESSAGE_SCHEMA = (
    """CREATE TABLE company_task_messages (
        message_id TEXT PRIMARY KEY REFERENCES messages (id) ON DELETE CASCADE,
        company_id TEXT NOT NULL, project_key TEXT NOT NULL, number INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('question', 'answer')),
        at_human INTEGER NOT NULL DEFAULT 0 CHECK (at_human IN (0, 1)),
        FOREIGN KEY (company_id, project_key, number) REFERENCES company_tasks (company_id, project_key, number)
            ON DELETE CASCADE)""",
    """CREATE TABLE company_task_outcomes (
        question_id TEXT PRIMARY KEY REFERENCES company_task_messages (message_id) ON DELETE CASCADE,
        answer_id TEXT NOT NULL REFERENCES company_task_messages (message_id) ON DELETE CASCADE,
        company_id TEXT NOT NULL, project_key TEXT NOT NULL, number INTEGER NOT NULL, outcome TEXT NOT NULL,
        FOREIGN KEY (company_id, project_key, number) REFERENCES company_tasks (company_id, project_key, number)
            ON DELETE CASCADE)""",
    "CREATE INDEX company_task_outcomes_task ON company_task_outcomes (company_id, project_key, number)",
)


ACCESS_SCHEMA = (
    "CREATE TABLE hub_owner (id INTEGER PRIMARY KEY CHECK (id = 1), person TEXT NOT NULL REFERENCES agents (ref))",
    """CREATE TABLE agent_links (
        ref TEXT PRIMARY KEY REFERENCES agents (ref), person TEXT NOT NULL REFERENCES agents (ref))""",
    """CREATE TABLE agent_link_codes (
        code_ref TEXT PRIMARY KEY, person TEXT NOT NULL REFERENCES agents (ref), expires_at INTEGER NOT NULL)""",
    # Исключенному коллеге подходит только приглашение, выданное после исключения.
    """CREATE TABLE company_removals (
        company_id TEXT NOT NULL REFERENCES companies (id) ON DELETE CASCADE, person TEXT NOT NULL,
        removed_at INTEGER NOT NULL, PRIMARY KEY (company_id, person))""",
)


# Schema 1 -> 2: work files and the link signing key. Empty tables; uploader_address has no foreign key so a task file
# outlives its author's membership.
FILE_SCHEMA = (
    """CREATE TABLE company_files (
        id TEXT PRIMARY KEY, company_id TEXT NOT NULL REFERENCES companies (id) ON DELETE CASCADE,
        project_key TEXT, number INTEGER, message_id TEXT REFERENCES messages (id) ON DELETE CASCADE,
        uploader_address TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT,
        state TEXT NOT NULL CHECK (state IN ('pending', 'stored', 'deleted')),
        created_at INTEGER NOT NULL, stored_at INTEGER, expires_at INTEGER, deleted_at INTEGER,
        deleted_reason TEXT CHECK (deleted_reason IN ('removed', 'answered', 'expired')), deleted_by TEXT,
        FOREIGN KEY (company_id, project_key, number) REFERENCES company_tasks (company_id, project_key, number)
            ON DELETE CASCADE)""",
    "CREATE INDEX company_files_task ON company_files (company_id, project_key, number)",
    "CREATE INDEX company_files_message ON company_files (message_id)",
    "CREATE TABLE hub_secrets (name TEXT PRIMARY KEY, value BLOB NOT NULL)",
)
FILE_KEY = "file_links"


# Миграция 2 -> 3: вид и состояние рабочих сообщений. У вопроса это состояние всей цепочки, у реплики
# только ее собственное: по нему считается new. Кто закрыл вопрос, не хранится, это всегда его получатель.
STATE_SCHEMA = (
    """CREATE TABLE company_message_states (
        message_id TEXT PRIMARY KEY REFERENCES messages (id) ON DELETE CASCADE,
        type TEXT NOT NULL CHECK (type IN ('question', 'progress', 'addition', 'return', 'answer', 'info')),
        question_id TEXT REFERENCES messages (id) ON DELETE CASCADE, sent_at INTEGER,
        status TEXT NOT NULL CHECK (status IN ('new', 'in_progress', 'done')),
        waiting_for TEXT CHECK (waiting_for IN ('agent', 'human', 'author')), status_at INTEGER, outcome TEXT,
        answer_id TEXT REFERENCES messages (id) ON DELETE SET NULL)""",
    "CREATE INDEX company_message_states_question ON company_message_states (question_id)",
    "CREATE INDEX company_message_states_answer ON company_message_states (answer_id)",
)
_STATE_COLUMNS = (
    "o.answer_id, o.outcome AS task_outcome, s.type AS state_type, s.question_id AS state_question, s.sent_at, "
    "s.status AS state_status, s.waiting_for, s.status_at, s.outcome AS state_outcome, s.answer_id AS state_answer"
)
_STATE_JOINS = (
    "LEFT JOIN company_task_messages a ON a.message_id = m.id "
    "LEFT JOIN company_task_outcomes o ON o.question_id = m.id "
    "LEFT JOIN company_message_states s ON s.message_id = m.id "
)


def db_path() -> Path:
    """Путь к файлу базы: AGENT_HUB_DB или data/hub.db."""
    value = os.environ.get("AGENT_HUB_DB")
    return Path(value) if value else DEFAULT_PATH


def _id() -> str:
    """Случайный публичный адрес, независимый от доступа и других целей."""
    return secrets.token_urlsafe(24)


def _initialize(connection: sqlite3.Connection) -> None:
    """Create the standalone company schema atomically on first use."""
    if connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
        return
    connection.execute("BEGIN IMMEDIATE")
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            connection.commit()
            return
        if version not in range(SCHEMA_VERSION):
            raise RuntimeError("Unsupported hub schema version")
        if version == 0:
            for statement in (*SCHEMA, *CHANNEL_SCHEMA, *COMPANY_SCHEMA, *COMPANY_MESSAGE_SCHEMA, *ACCESS_SCHEMA):
                connection.execute(statement)
        if version <= 1:
            for statement in FILE_SCHEMA:
                connection.execute(statement)
        for statement in STATE_SCHEMA:
            connection.execute(statement)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def _connect(path: Path | None = None) -> sqlite3.Connection:
    """Соединение с внешними ключами, secure_delete и готовой схемой; path по умолчанию db_path()."""
    path = path or db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA secure_delete = ON")
        _initialize(connection)
    except BaseException:
        connection.close()
        raise
    return connection


@contextmanager
def _transaction(
    *, write: bool = False, wake: set[str] | None = None, remove: list[Path] | None = None,
) -> Iterator[sqlite3.Connection]:
    """Один снимок чтения либо атомарная запись после завершенной инициализации.

    Люди, которых операция добавила в wake, будятся только после успешной фиксации; при ошибке никто не будится.
    Файлы и каталоги, которые операция добавила в remove, стираются тоже только после фиксации.
    """
    connection = _connect()
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
    finally:
        connection.close()
    if wake:
        wakeup.notify(wake)
    if remove:
        erase(remove)


def files_root() -> Path:
    """Каталог байтов файлов: AGENT_HUB_FILES или files рядом с базой."""
    value = os.environ.get("AGENT_HUB_FILES")
    return Path(value) if value else db_path().parent / "files"


def file_path(company_id: str, file_id: str) -> Path:
    return files_root() / company_id / file_id


def erase(paths: list[Path]) -> None:
    """Стереть байты после фиксации; ошибку стирания подберет уборка (files.sweep)."""
    for path in paths:
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        except OSError:
            pass


def _wake_conversation(connection: sqlite3.Connection, wake: set[str], conversation_id: str) -> None:
    """Добавить к пробуждению обоих людей разговора; лишнее пробуждение отправителя только повторяет снимок."""
    wake.update(row[0] for row in connection.execute(
        "SELECT p.person FROM conversations c JOIN participants p ON p.id IN (c.participant_low, c.participant_high) "
        "WHERE c.id = ?", (conversation_id,)))


def add_agent(ref: str) -> None:
    """Записать только отпечаток выданного хабом доступа."""
    with _transaction(write=True) as connection:
        connection.execute("INSERT INTO agents (ref) VALUES (?)", (ref,))


def agent_exists(ref: str) -> bool:
    """Выдавал ли хаб доступ с этим отпечатком."""
    with _transaction() as connection:
        return connection.execute("SELECT 1 FROM agents WHERE ref = ?", (ref,)).fetchone() is not None


# Вход в свою установку компании: владелец, второй доступ того же человека, доступ по членству.
def _resolve(connection: sqlite3.Connection, ref: str) -> str | None:
    linked = connection.execute("SELECT person FROM agent_links WHERE ref = ?", (ref,)).fetchone()
    if linked is not None:
        return linked[0]
    return ref if connection.execute("SELECT 1 FROM agents WHERE ref = ?", (ref,)).fetchone() else None


def resolve_person(ref: str) -> str | None:
    """Человек по выданному доступу: второй доступ ведет к своему человеку, невыданный дает None."""
    with _transaction() as connection:
        return _resolve(connection, ref)


def _owner(connection: sqlite3.Connection) -> str | None:
    row = connection.execute("SELECT person FROM hub_owner WHERE id = 1").fetchone()
    return row[0] if row else None


def hub_owner() -> str | None:
    """Владелец своей установки или None, пока код владельца никто не передал."""
    with _transaction() as connection:
        return _owner(connection)


def has_company_access(person: str) -> bool:
    """Доступ в установке компании есть у владельца и у участника хотя бы одной компании."""
    with _transaction() as connection:
        return _owner(connection) == person or connection.execute(
            "SELECT 1 FROM company_members WHERE person = ? LIMIT 1", (person,),
        ).fetchone() is not None


def _has_own_data(connection: sqlite3.Connection, person: str) -> bool:
    """Есть ли у человека то, что потерялось бы при связи его доступа с другим человеком."""
    return _owner(connection) == person or any(connection.execute(query, (person,)).fetchone() for query in (
        "SELECT 1 FROM company_members WHERE person = ? LIMIT 1",
        "SELECT 1 FROM participants WHERE person = ? LIMIT 1",
        "SELECT 1 FROM agent_links WHERE person = ? LIMIT 1",
    ))


def claim_owner(ref: str) -> dict[str, Any]:
    """Код владельца: первый передавший становится владельцем, повторный вход с кодом ведет к тому же владельцу."""
    with _transaction(write=True) as connection:
        caller = _resolve(connection, ref)
        owner = _owner(connection)
        if owner is None:
            connection.execute("INSERT INTO hub_owner (id, person) VALUES (1, ?)", (caller,))
            return {"became_owner": True}
        if owner == caller:
            return {"became_owner": False}
        if caller != ref or _has_own_data(connection, caller):
            return {"code": "owner_code_other_participant"}
        connection.execute("INSERT INTO agent_links (ref, person) VALUES (?, ?)", (ref, owner))
        return {"became_owner": False}


def create_link_code(person: str, code_ref: str, expires_at: int) -> None:
    """Одноразовый код для второго агента того же человека; хранится только отпечаток кода."""
    with _transaction(write=True) as connection:
        connection.execute(
            "INSERT INTO agent_link_codes (code_ref, person, expires_at) VALUES (?, ?, ?)", (code_ref, person, expires_at),
        )


def link_agent(ref: str, code_ref: str, now: int, *, new_agent: bool = False) -> dict[str, Any]:
    """Связать новый доступ с человеком, выдавшим код. Код срабатывает один раз.

    С new_agent отпечаток нового доступа записывается в той же транзакции и только при действующем коде.
    """
    with _transaction(write=True) as connection:
        code = connection.execute(
            "SELECT person, expires_at FROM agent_link_codes WHERE code_ref = ?", (code_ref,),
        ).fetchone()
        if code is None:
            return {"code": "link_code_unavailable"}
        if code["expires_at"] <= now:
            connection.execute("DELETE FROM agent_link_codes WHERE code_ref = ?", (code_ref,))
            return {"code": "link_code_expired"}
        if new_agent:
            connection.execute("INSERT INTO agents (ref) VALUES (?)", (ref,))
        else:
            caller = _resolve(connection, ref)
            if caller == code["person"]:
                return {"code": "link_code_same_participant"}
            if caller != ref or _has_own_data(connection, caller):
                return {"code": "link_agent_has_data"}
        connection.execute("INSERT INTO agent_links (ref, person) VALUES (?, ?)", (ref, code["person"]))
        connection.execute("DELETE FROM agent_link_codes WHERE code_ref = ?", (code_ref,))
        return {}


def _participant(connection: sqlite3.Connection, person: str, purpose: str) -> str:
    """Найти или создать адрес участника для сообщений."""
    row = connection.execute(
        "SELECT id FROM participants WHERE person = ? AND purpose = ?", (person, purpose)
    ).fetchone()
    if row:
        return row["id"]
    participant = _id()
    connection.execute("INSERT INTO participants (id, person, purpose) VALUES (?, ?, ?)", (participant, person, purpose))
    return participant


def _available_conversation(row: sqlite3.Row | None) -> sqlite3.Row | None:
    """По известному ID доступны те же виды разговоров, что и во входящих этой установки."""
    if row is not None and row["purpose"] != CHANNEL and not row["purpose"].startswith(COMPANY_PREFIX):
        return None
    return row


def _conversation(connection: sqlite3.Connection, person: str, conversation_id: str) -> sqlite3.Row | None:
    """Разговор только его участнику; неизвестный и чужой адрес не различаются."""
    row = connection.execute(
        "SELECT c.*, p.id AS own_id FROM conversations c JOIN participants p "
        "ON p.purpose = c.purpose AND p.id IN (c.participant_low, c.participant_high) "
        "WHERE c.id = ? AND p.person = ?", (conversation_id, person)
    ).fetchone()
    return _available_conversation(row)


def _insert_message(connection: sqlite3.Connection, conversation_id: str, sender: str,
                    reply_to: str | None, text: str) -> str:
    """Записать событие с точным текстом; общая вставка отправки и первого сообщения при приеме приглашения."""
    message_id = _id()
    connection.execute(
        "INSERT INTO messages (id, conversation_id, sender, reply_to, body) VALUES (?, ?, ?, ?, ?)",
        (message_id, conversation_id, sender, reply_to, text),
    )
    return message_id


def company_from_conversation(conversation_id: str | None) -> str | None:
    """Префикс рабочего разговора помогает объяснить недоступность, но не предоставляет доступ."""
    if conversation_id is not None and conversation_id.startswith(COMPANY_PREFIX):
        company_id, separator, suffix = conversation_id[len(COMPANY_PREFIX):].partition(":")
        if company_id and separator and suffix:
            return company_id
    return None


def _company_conversation(connection: sqlite3.Connection, person: str, conversation_id: str) -> dict[str, Any]:
    """Проверить рабочую область, членство автора запроса и его участие в разговоре."""
    company_id = company_from_conversation(conversation_id)
    if company_id is None:
        return {"code": "context_unavailable"}
    member = _company_member(connection, person, company_id)
    if member is None:
        return _company_unavailable(connection, person, company_id)
    row = _conversation(connection, person, conversation_id)
    if row is None or row["purpose"] != COMPANY_PREFIX + company_id:
        return {"code": "context_unavailable"}
    return {"conversation": row, "company_id": company_id}


def _company_peer(connection: sqlite3.Connection, company_id: str, conversation: sqlite3.Row) -> sqlite3.Row | None:
    """Найти собеседника по его текущему членству в компании разговора."""
    return connection.execute(
        "SELECT m.* FROM participants p JOIN company_members m ON m.person = p.person AND m.company_id = ? "
        "WHERE p.id IN (?, ?) AND p.id <> ?",
        (company_id, conversation["participant_low"], conversation["participant_high"], conversation["own_id"]),
    ).fetchone()


def _unreachable(peer: sqlite3.Row | None, conversation: sqlite3.Row, hub: bool) -> str | None:
    """Почему на открытый вопрос этого разговора ответа уже не будет; None, пока собеседник может ответить."""
    if peer is None and not hub:
        return "colleague_left"
    return "conversation_closed" if conversation["blocked"] else None


def _question_states(
    connection: sqlite3.Connection, company_id: str, conversation: sqlite3.Row,
) -> tuple[dict[str, questions.State], str | None]:
    """Состояния всех сообщений рабочего разговора и причина, по которой ответа ждать не от кого."""
    peer = _company_peer(connection, company_id, conversation)
    hub = peer is None and "hub" in _departed_or_hub(connection, conversation)
    rows = connection.execute(
        f"SELECT m.id, m.seq, m.sender, m.reply_to, m.received, a.kind, a.at_human, {_STATE_COLUMNS} "
        f"FROM messages m {_STATE_JOINS} WHERE m.conversation_id = ? ORDER BY m.seq", (conversation["id"],),
    )
    return questions.read(rows, hub=hub), _unreachable(peer, conversation, hub)


def _save_states(connection: sqlite3.Connection, states: list[questions.State]) -> None:
    connection.executemany(
        "INSERT INTO company_message_states "
        "(message_id, type, question_id, sent_at, status, waiting_for, status_at, outcome, answer_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (message_id) DO UPDATE SET type = excluded.type, "
        "question_id = excluded.question_id, sent_at = excluded.sent_at, status = excluded.status, "
        "waiting_for = excluded.waiting_for, status_at = excluded.status_at, outcome = excluded.outcome, "
        "answer_id = excluded.answer_id",
        ((state.message_id, state.type, state.question_id, state.sent_at, state.status, state.waiting_for,
          state.status_at, state.outcome, state.answer_id) for state in states),
    )


def _finish(connection: sqlite3.Connection, states: list[questions.State], now: int, remove: list[Path]) -> None:
    """Сообщения обработаны получателем: тексты и файлы стерты, события остаются."""
    for state in states:
        if not state.received:
            _drop_message_files(connection, state.message_id, now, remove)
            connection.execute("UPDATE messages SET body = NULL, received = 1 WHERE id = ?", (state.message_id,))
            state.received = True
        if state.status != questions.DONE:
            state.status, state.status_at = questions.DONE, now
            if state.type == "question":
                state.waiting_for = None


def _finish_reply(connection: sqlite3.Connection, states: dict[str, questions.State], original: questions.State,
                  now: int, remove: list[Path], unreachable: str | None = None) -> bool:
    """Обработано входящее original. Возвращает, стерт ли его текст.

    Вместе с итогом уходят пришедшие до него ответы этой цепочки. У промежуточного ответа на открытый вопрос снимается
    только new: текст и файлы нужны до итога, в том числе второму агенту того же человека.
    """
    question = states[original.question_id] if original.question_id is not None else None
    if original.type == "progress" and not questions.ended(question, unreachable):
        original.status, original.status_at = questions.DONE, now
        _save_states(connection, [original])
        return False
    handled = [original]
    if original.type == "answer":
        handled += [state for state in questions.chain(states, question)
                    if state.type in ("progress", "answer") and state.seq < original.seq]
    _finish(connection, handled, now, remove)
    # Вместе с итогом записывается и сам вопрос: у вопроса до схемы 10 связь с ответом выводилась при чтении, пока у
    # ответа нет своей строки.
    _save_states(connection, handled + ([question] if original.type == "answer" else []))
    return True


def _take(connection: sqlite3.Connection, states: dict[str, questions.State], question: questions.State, seen: int,
          waiting_for: str, now: int) -> None:
    """Вопрос в работе. Взятыми считаются названное сообщение и более ранние; пришедшие позже остаются новыми."""
    question.status, question.waiting_for, question.status_at = questions.IN_PROGRESS, waiting_for, now
    members = questions.chain(states, question)
    for state in members:
        if state.type in questions.ASKED:
            if state.status == questions.NEW and state.seq <= seen:
                state.status, state.status_at = questions.DONE, now
            if state.kind == "question" and state.status != questions.NEW:
                connection.execute("UPDATE company_task_messages SET at_human = ? WHERE message_id = ?",
                                   (int(waiting_for == "human"), state.message_id))
    _save_states(connection, members)


def _close_question(
    connection: sqlite3.Connection, states: dict[str, questions.State], question: questions.State, seen: int,
    answer_id: str | None, outcome: str | None, now: int, remove: list[Path], *, in_task: bool = False,
) -> None:
    """Завершить вопрос ответом или подтверждением.

    Реплика автора, пришедшая после сообщения, на которое отвечают, остается новой, а вид question меняется на answer,
    чтобы ее можно было подтвердить без итога.
    """
    members = questions.chain(states, question)
    asked = [state for state in members if state.type in questions.ASKED]
    unseen = [state for state in asked if state is not question and state.status == questions.NEW and state.seq > seen]
    question.status = questions.IN_PROGRESS   # время завершения ставит _finish, в том числе у возвращенного вопроса
    _finish(connection, [state for state in asked if state not in unseen], now, remove)
    question.outcome = outcome or (None if answer_id else question.outcome)
    question.answer_id = answer_id
    for state in members:
        if state.type == "progress":
            state.status = questions.DONE
    for state in unseen:
        if state.kind == "question":
            connection.execute("UPDATE company_task_messages SET kind = 'answer' WHERE message_id = ?", (state.message_id,))
            state.kind = "answer"
    _save_states(connection, members)
    if in_task and outcome:
        connection.executemany(
            "INSERT INTO company_task_outcomes (question_id, answer_id, company_id, project_key, number, outcome) "
            "SELECT message_id, ?, company_id, project_key, number, ? FROM company_task_messages WHERE message_id = ?",
            ((answer_id, outcome, state.message_id) for state in asked if state.kind == "question"),
        )


def _return_question(connection: sqlite3.Connection, states: dict[str, questions.State], question: questions.State,
                     now: int) -> None:
    """Автор вернул вопрос: прежний итог перестает быть решением задачи, но остается виден обеим сторонам."""
    question.status, question.waiting_for, question.status_at = questions.IN_PROGRESS, "agent", now
    if question.answer_id is not None:
        # Возврат по номеру вопроса: итог уже не новый, но текст остается до следующего. Автор мог его еще не видеть.
        states[question.answer_id].status = questions.DONE
    question.answer_id = None
    members = questions.chain(states, question)
    for state in members:
        connection.execute("DELETE FROM company_task_outcomes WHERE question_id = ?", (state.message_id,))
        connection.execute("UPDATE company_task_messages SET at_human = 0 WHERE message_id = ?", (state.message_id,))
    _save_states(connection, members)


def _question_result(states: dict[str, questions.State], question: questions.State, own_id: str) -> dict[str, Any]:
    """Состояние вопроса в ответе на действие и его реплики, которые остались для агента новыми."""
    unread = [state.message_id for state in questions.chain(states, question)
              if questions.is_new(states, state, state.sender != own_id, None)]
    waiting = {"waiting_for": question.waiting_for} if question.waiting_for else {}
    return {"question": {"question_id": question.message_id, "status": question.status, **waiting,
                         "status_at": filelinks.stamp(question.status_at)},
            **({"unread_message_ids": unread} if unread else {})}


def send_company_message(
    person: str, text: str, conversation_id: str | None, reply_to: str | None, member_address: str | None,
    role: str | None, company_id: str | None, designation: tuple[str, str] | None, *, lookup: bool,
    outcome: str | None = None, file_ids: list[str] | None = None, waiting_for: str | None = None,
    reopen: bool = False, needs_reply: bool | None = None,
) -> dict[str, Any]:
    """Найти единственного адресата и отправить рабочее сообщение с проверкой обеих сторон.

    file_ids прикладывают загруженные этим же участником файлы; ответ стирает файлы исходного сообщения.
    Чем станет сообщение, решает questions.decide. Промежуточный ответ (waiting_for) вопрос не закрывает и
    будит автора, только если ждут его; reopen возвращает свой завершенный вопрос; needs_reply=False это к сведению.
    """
    if sum(value is not None for value in (conversation_id, member_address, role)) != 1:
        return {"code": "choose_context"}
    if (reply_to is not None and conversation_id is None) or (role is not None and not lookup):
        return {"code": "choose_context"}
    wake: set[str] = set()
    remove: list[Path] = []
    with _transaction(write=True, wake=wake, remove=remove) as connection:
        conversation = None
        peer = None
        if conversation_id is not None:
            access = _company_conversation(connection, person, conversation_id)
            if "code" in access:
                return access
            conversation = access["conversation"]
            if company_id is not None and company_id != access["company_id"]:
                return {"code": "context_mismatch"}
            company_id = access["company_id"]
            peer = _company_peer(connection, company_id, conversation)
            if peer is None:
                return {"code": "company_member_unavailable"}
        elif company_id is not None and _company_member(connection, person, company_id) is None:
            denied = _company_unavailable(connection, person, company_id)
            if lookup and denied["code"] != "company_deleted":
                return {"code": "task_unavailable", "projects": _own_project_tasks(connection, person)}
            return denied
        if member_address is not None:
            peer = connection.execute(
                "SELECT peer.* FROM company_members peer JOIN company_members own USING (company_id) "
                "WHERE own.person = ? AND peer.person <> own.person AND peer.member_address = ? "
                "AND (? IS NULL OR peer.company_id = ?)", (person, member_address, company_id, company_id),
            ).fetchone()
            if peer is None:
                return {"code": "company_member_unavailable"}
            company_id = peer["company_id"]
        task = None
        if lookup:
            resolved = _resolve_company_task(connection, person, company_id, designation)
            if "code" in resolved:
                return resolved
            task = resolved["task"]
            company_id = task["company_id"]
        if role is not None:
            members = _task_details(connection, task)["members"]
            own_address = _company_member(connection, person, company_id)["member_address"]
            normalized = role.strip().casefold()
            matches = [member for member in members if member["member_address"] != own_address and normalized
                       and member.get("role", "").strip().casefold() == normalized]
            if len(matches) != 1:
                return {"code": "role_ambiguous" if matches else "role_unavailable", "members": matches or members}
            peer = connection.execute(
                "SELECT * FROM company_members WHERE company_id = ? AND member_address = ?",
                (company_id, matches[0]["member_address"]),
            ).fetchone()
        purpose = COMPANY_PREFIX + company_id
        own_id = conversation["own_id"] if conversation is not None else _participant(connection, person, purpose)
        if conversation is None:
            peer_id = _participant(connection, peer["person"], purpose)
            low, high = sorted((own_id, peer_id))
            conversation = connection.execute(
                "SELECT * FROM conversations WHERE purpose = ? AND participant_low = ? AND participant_high = ?",
                (purpose, low, high),
            ).fetchone()
        states: dict[str, questions.State] = {}
        original = None
        new_task = False
        if reply_to is not None:
            states, _ = _question_states(connection, company_id, conversation)
            original = states.get(reply_to)
            # Ответ на собственное сообщение имеет смысл только как возврат своего вопроса.
            if original is None or (original.sender == own_id and not reopen):
                return {"code": "reply_unavailable"}
            if original.kind is not None:
                linked = connection.execute(
                    "SELECT project_key, number FROM company_task_messages WHERE message_id = ?", (reply_to,),
                ).fetchone()
                if task is not None and (task["project_key"], task["number"]) != tuple(linked):
                    return {"code": "context_mismatch"}
                task = _task_row(connection, company_id, *linked)
            new_task = original.kind is None and task is not None
        decision = questions.decide(states, original, own_id, waiting_for=waiting_for, reopen=reopen,
                                    needs_reply=needs_reply, outcome=outcome, new_task=new_task)
        if "answered" in decision:
            return {"company_id": company_id, "conversation_id": conversation_id, "message_id": decision["answered"],
                    "acknowledged_message_id": reply_to, **({"task": _work_task_summary(task)} if task is not None else {}),
                    **_question_result(states, decision["question"], own_id), "already_answered": True}
        if conversation is not None and conversation["blocked"]:
            return {"code": "conversation_closed"}
        if "code" in decision:
            return decision
        outcome = outcome.strip() or None if outcome is not None else None
        now = int(filelinks.clock())
        attached = sorted(set(file_ids or ()))
        if attached:
            own_address = _company_member(connection, person, company_id)["member_address"]
            for file_id in attached:
                if connection.execute(
                    "SELECT 1 FROM company_files WHERE id = ? AND company_id = ? AND uploader_address = ? AND state = 'stored' "
                    "AND project_key IS NULL AND message_id IS NULL AND stored_at > ?",
                    (file_id, company_id, own_address, now - filelinks.UNATTACHED_SECONDS),
                ).fetchone() is None:
                    return {"code": "file_unavailable", "file_id": file_id}
        if conversation is None:
            conversation_id = f"{purpose}:{_id()}"
            connection.execute(
                "INSERT INTO conversations (id, purpose, participant_low, participant_high) VALUES (?, ?, ?, ?)",
                (conversation_id, purpose, low, high),
            )
        else:
            conversation_id = conversation["id"]
        message_id = _insert_message(connection, conversation_id, own_id, reply_to, text)
        kind_of, question = decision["type"], decision["question"]
        if kind_of != "progress" or waiting_for == "author":
            wake.add(peer["person"])
        result = {"company_id": company_id, "conversation_id": conversation_id, "message_id": message_id, "type": kind_of}
        if attached:
            connection.executemany(
                "UPDATE company_files SET message_id = ?, expires_at = ? WHERE id = ?",
                ((message_id, now + filelinks.KEEP_SECONDS, file_id) for file_id in attached),
            )
            result["files"] = _message_files(connection, message_id, own_address)
        if task is not None:
            task_key = (company_id, task["project_key"], task["number"])
            kind = "question" if kind_of in questions.ASKED else "answer"
            connection.execute(
                "INSERT INTO company_task_messages (message_id, company_id, project_key, number, kind) "
                "VALUES (?, ?, ?, ?, ?)", (message_id, *task_key, kind),
            )
            result["task"] = _work_task_summary(task)
        sent = questions.State(
            message_id, 0, own_id, False, None, kind_of, None if question is None else question.message_id, now,
            questions.NEW, waiting_for, now,
        )
        _save_states(connection, [sent])
        if kind_of == "progress":
            _take(connection, states, question, original.seq, waiting_for, now)
        elif kind_of == "answer":
            _close_question(connection, states, question, original.seq, message_id, outcome, now, remove,
                            in_task=task is not None)
            result["acknowledged_message_id"] = reply_to
        elif original is not None:
            if original.sender != own_id:
                asked = states.get(original.root) if original.type in questions.ASKED else None
                if asked is not None and asked.status != questions.DONE:
                    # Вопрос без задачи сменился новым вопросом по задаче.
                    _close_question(connection, states, asked, original.seq, None, None, now, remove)
                else:
                    _finish_reply(connection, states, original, now, remove)
                result["acknowledged_message_id"] = reply_to
            if kind_of == "return":
                _return_question(connection, states, question, now)
            elif kind_of == "addition" and question.waiting_for == "author":
                question.waiting_for, question.status_at = "agent", now
                _save_states(connection, [question])
        if question is not None or kind_of == "question":
            result.update(_question_result(states, question or sent, own_id))
        return result


def send_message(person: str, text: str, conversation_id: str | None = None,
                 reply_to: str | None = None) -> dict[str, Any]:
    """Передать точный текст; ответ и подтверждение исходного входящего атомарны."""
    if conversation_id is None:
        return {"code": "choose_context"}
    wake: set[str] = set()
    with _transaction(write=True, wake=wake) as connection:
        conversation = _conversation(connection, person, conversation_id)
        if conversation is None or conversation["purpose"] != CHANNEL:
            return {"code": "context_unavailable"}
        purpose, own_id = conversation["purpose"], conversation["own_id"]
        if conversation["blocked"]:
            return {"code": "conversation_closed", "purpose": purpose}
        if reply_to is not None:
            original = connection.execute(
                "SELECT 1 FROM messages WHERE id = ? AND conversation_id = ? AND sender <> ?",
                (reply_to, conversation_id, own_id),
            ).fetchone()
            if original is None:
                return {"code": "reply_unavailable"}
        message_id = _insert_message(connection, conversation_id, own_id, reply_to, text)
        _wake_conversation(connection, wake, conversation_id)
        result = {"purpose": purpose, "conversation_id": conversation_id, "message_id": message_id}
        if reply_to is not None:
            connection.execute("UPDATE messages SET body = NULL, received = 1 WHERE id = ?", (reply_to,))
            result["acknowledged_message_id"] = reply_to
        return result


def _incoming_message(
    connection: sqlite3.Connection, person: str, message_id: str,
) -> sqlite3.Row | None:
    """Найти адресованное этому доступу событие."""
    row = connection.execute(
        "SELECT c.id, c.purpose FROM messages m JOIN conversations c ON c.id = m.conversation_id "
        "JOIN participants p ON p.purpose = c.purpose AND p.id IN (c.participant_low, c.participant_high) "
        "WHERE m.id = ? AND p.person = ? AND m.sender <> p.id",
        (message_id, person),
    ).fetchone()
    return _available_conversation(row)


def acknowledge_message(person: str, message_id: str) -> dict[str, Any]:
    """Подтвердить только свое входящее; вопрос по задаче остается до итогового ответа.

    Файлы рабочего сообщения стираются вместе с текстом. Подтверждение вопроса без задачи и его возврата завершает
    вопрос, подтверждение итога стирает и промежуточные ответы до него. Вопрос по задаче можно подтвердить, когда
    ответа уже никто не ждет: коллега вышел или разговор закрыт.
    """
    remove: list[Path] = []
    with _transaction(write=True, remove=remove) as connection:
        row = _incoming_message(connection, person, message_id)
        if row is None:
            return {"code": "context_unavailable"}
        result = {"purpose": row["purpose"], "conversation_id": row["id"], "message_id": message_id}
        if row["purpose"].startswith(COMPANY_PREFIX):
            access = _company_conversation(connection, person, row["id"])
            if "code" in access:
                return access
            result["company_id"] = access["company_id"]
            del result["purpose"]
            states, unreachable = _question_states(connection, access["company_id"], access["conversation"])
            state = states[message_id]
            question = states[state.root] if state.root is not None else None
            if state.kind == "question" and not questions.ended(question, unreachable):
                return {"code": "question_requires_reply", **result,
                        "state": "at_human" if question.waiting_for == "human" else "unanswered"}
            now = int(filelinks.clock())
            if state.type in ("question", "return") and question.status != questions.DONE and not state.received:
                _close_question(connection, states, question, state.seq, None, None, now, remove)
            elif not state.received and not _finish_reply(connection, states, state, now, remove, unreachable):
                result["text_kept"] = True
            if question is not None:
                result.update(_question_result(states, question, access["conversation"]["own_id"]))
            return result
        connection.execute("UPDATE messages SET body = NULL, received = 1 WHERE id = ?", (message_id,))
        return result


def mark_in_progress(person: str, message_id: str, waiting_for: str) -> dict[str, Any]:
    """Отметить обращенный к получателю вопрос взятым, без стирания, подтверждения и пробуждения.

    Повторная отметка с тем же ожиданием ничего не меняет и возвращает прежнее время: так второй агент того же
    человека узнает, что вопрос уже взят.
    """
    if waiting_for not in ("agent", "human"):
        return {"code": "waiting_for_invalid"}
    with _transaction(write=True) as connection:
        row = _incoming_message(connection, person, message_id)
        if row is None or not row["purpose"].startswith(COMPANY_PREFIX):
            return {"code": "question_unavailable"}
        access = _company_conversation(connection, person, row["id"])
        if "code" in access:
            return access
        states, _ = _question_states(connection, access["company_id"], access["conversation"])
        state = states[message_id]
        if state.type not in questions.ASKED:
            return {"code": "question_unavailable"}
        question = states[state.root]
        if question.status == questions.DONE:
            return {"code": "question_already_answered", "message_id": message_id,
                    **({"answer_message_id": question.answer_id} if question.answer_id else {}), "state": "answered"}
        members = questions.chain(states, question)
        fresh = any(item.type in questions.ASKED and item.status == questions.NEW and item.seq <= state.seq for item in members)
        repeated = question.status == questions.IN_PROGRESS and question.waiting_for == waiting_for and not fresh
        if not repeated:
            _take(connection, states, question, state.seq, waiting_for, int(filelinks.clock()))
        return {"company_id": access["company_id"], "conversation_id": row["id"], "message_id": message_id,
                **_question_result(states, question, access["conversation"]["own_id"]),
                **({"already_in_progress": True} if repeated else {}),
                **({"state": "at_human"} if waiting_for == "human" else {})}


def block_conversation(person: str, conversation_id: str) -> dict[str, Any]:
    """Закрыть единственный разговор пары в цели, сохранив ожидающие сообщения."""
    wake: set[str] = set()
    with _transaction(write=True, wake=wake) as connection:
        if company_from_conversation(conversation_id) is not None:
            access = _company_conversation(connection, person, conversation_id)
            if "code" in access:
                return access
            connection.execute("UPDATE conversations SET blocked = 1 WHERE id = ?", (conversation_id,))
            return {"company_id": access["company_id"], "conversation_id": conversation_id}
        row = _conversation(connection, person, conversation_id)
        if row is None:
            return {"code": "context_unavailable"}
        connection.execute("UPDATE conversations SET blocked = 1 WHERE id = ?", (conversation_id,))
        _wake_conversation(connection, wake, conversation_id)
        return {"purpose": row["purpose"], "conversation_id": row["id"]}


def _messages(connection: sqlite3.Connection, conversation_id: str, own_id: str) -> list[dict[str, Any]]:
    """События разговора по порядку со стороны своего участника; текст есть до ответа или подтверждения."""
    messages = []
    for message in connection.execute("SELECT * FROM messages WHERE conversation_id = ? ORDER BY seq", (conversation_id,)):
        incoming = message["sender"] != own_id
        messages.append({
            "message_id": message["id"], "reply_to": message["reply_to"],
            "direction": "incoming" if incoming else "outgoing", "text": message["body"],
            "received": bool(message["received"]), "new": incoming and not message["received"],
        })
    return messages


def load_groups(person: str) -> dict[str, Any]:
    """Read channels, assignments and company correspondence in one transaction."""
    with _transaction() as connection:
        return {"channels": _channels(connection, person),
                "company_tasks": _company_inbox(connection, person),
                "company_conversations": _company_conversations(connection, person)}


# закрытые каналы двух агентов по приглашению.

def _label(connection: sqlite3.Connection, conversation_id: str, participant: str, label: str | None) -> None:
    """Записать или заменить пометку канала своей стороны; пустая пометка ничего не меняет."""
    if label:
        connection.execute(
            "INSERT INTO channel_labels (conversation_id, participant, label) VALUES (?, ?, ?) "
            "ON CONFLICT (conversation_id, participant) DO UPDATE SET label = excluded.label",
            (conversation_id, participant, label),
        )


def _purge_invites(connection: sqlite3.Connection, now: int) -> None:
    """Удалить приглашения с вышедшим сроком, принятые тоже: в них только отпечаток, срок и пометка."""
    connection.execute("DELETE FROM invites WHERE expires_at <= ?", (now,))


def purge_invites(now: int) -> None:
    """Уборка просроченных приглашений при запуске хаба."""
    with _transaction(write=True) as connection:
        _purge_invites(connection, now)


def create_invite(person: str, code_ref: str, expires_at: int, now: int, label: str | None) -> None:
    """Записать приглашение: отпечаток кода, адрес участника-создателя цели CHANNEL, срок и пометку создателя."""
    with _transaction(write=True) as connection:
        _purge_invites(connection, now)
        creator = _participant(connection, person, CHANNEL)
        connection.execute(
            "INSERT INTO invites (code_ref, creator, expires_at, creator_label) VALUES (?, ?, ?, ?)",
            (code_ref, creator, expires_at, label),
        )


def accept_invite(person: str, code_ref: str, now: int, text: str | None, label: str | None) -> dict[str, Any]:
    """Принять приглашение одной транзакцией: проверки, канал пары, пометки и первое сообщение.

    Канал пары один (уникальная пара в conversations): новое приглашение ведет в него, закрытый открывает снова.
    Повторный прием тем же человеком возвращает тот же канал и текст повторно не записывает.
    """
    wake: set[str] = set()
    with _transaction(write=True, wake=wake) as connection:
        invite = connection.execute(
            "SELECT i.*, p.person AS creator_person FROM invites i JOIN participants p ON p.id = i.creator "
            "WHERE i.code_ref = ?", (code_ref,)
        ).fetchone()
        # Уборка просроченных до проверок кода: любой прием, в том числе с неизвестным или истекшим кодом, убирает их.
        _purge_invites(connection, now)
        if invite is None:
            return {"code": "invite_unavailable"}
        if invite["expires_at"] <= now:
            return {"code": "invite_expired"}
        if invite["creator_person"] == person:
            return {"code": "own_invite"}
        result = {"purpose": CHANNEL}
        if invite["conversation_id"] is not None:
            own = connection.execute("SELECT id FROM participants WHERE person = ? AND purpose = ?",
                                     (person, CHANNEL)).fetchone()
            conversation = connection.execute("SELECT * FROM conversations WHERE id = ?",
                                              (invite["conversation_id"],)).fetchone()
            if own is None or own["id"] not in (conversation["participant_low"], conversation["participant_high"]):
                return {"code": "invite_used"}
            _label(connection, conversation["id"], own["id"], label)
            return {**result, "conversation_id": conversation["id"], "already_accepted": True,
                    "closed": bool(conversation["blocked"])}
        own_id = _participant(connection, person, CHANNEL)
        low, high = sorted((own_id, invite["creator"]))
        conversation = connection.execute(
            "SELECT * FROM conversations WHERE purpose = ? AND participant_low = ? AND participant_high = ?",
            (CHANNEL, low, high),
        ).fetchone()
        if conversation is None:
            conversation_id = _id()
            connection.execute(
                "INSERT INTO conversations (id, purpose, participant_low, participant_high) VALUES (?, ?, ?, ?)",
                (conversation_id, CHANNEL, low, high),
            )
        else:
            conversation_id = conversation["id"]
            if conversation["blocked"]:
                connection.execute("UPDATE conversations SET blocked = 0 WHERE id = ?", (conversation_id,))
                result["reopened"] = True
        connection.execute("UPDATE invites SET conversation_id = ?, creator_label = NULL WHERE code_ref = ?",
                           (conversation_id, code_ref))
        _label(connection, conversation_id, invite["creator"], invite["creator_label"])
        _label(connection, conversation_id, own_id, label)
        _wake_conversation(connection, wake, conversation_id)
        result["conversation_id"] = conversation_id
        if text:
            result["message_id"] = _insert_message(connection, conversation_id, own_id, None, text)
        return result


def _own_conversations(connection: sqlite3.Connection, person: str, purpose: str | None = None) -> list[sqlite3.Row]:
    """Разговоры человека со своим адресом участника; purpose ограничивает цель."""
    query = ("SELECT c.*, p.id AS own_id, l.label FROM conversations c JOIN participants p "
             "ON p.purpose = c.purpose AND p.id IN (c.participant_low, c.participant_high) "
             "LEFT JOIN channel_labels l ON l.conversation_id = c.id AND l.participant = p.id WHERE p.person = ?")
    parameters: tuple[Any, ...] = (person,)
    query += " AND (c.purpose = ? OR c.purpose LIKE ?)"
    parameters += (CHANNEL, COMPANY_PREFIX + "%")
    if purpose is not None:
        query += " AND c.purpose = ?"
        parameters += (purpose,)
    return connection.execute(query + " ORDER BY c.rowid", parameters).fetchall()


def _channels(connection: sqlite3.Connection, person: str) -> list[dict[str, Any]]:
    """Каналы человека для общего инбокса: своя пометка, состояние, события; адрес второй стороны не выдается."""
    return [
        {"conversation_id": row["id"], "purpose": CHANNEL, "label": row["label"], "blocked": bool(row["blocked"]),
         "messages": _messages(connection, row["id"], row["own_id"])}
        for row in _own_conversations(connection, person, CHANNEL)
    ]


def test_message(
    person: str, company_id: str, designation: tuple[str, str] | None, text: str, *, lookup: bool,
) -> dict[str, Any]:
    """Проба доставки от хаба в рабочий ящик участника, одной транзакцией.

    Отправитель служебный участник HUB_PERSON, которого нет в составе компании. С обозначением проба идет по задаче
    видом answer: так она проходит маршрут задачи и подтверждается без ответа с итогом. Прежняя неподтвержденная проба
    закрывается, поэтому в ящике их не больше одной.
    """
    wake: set[str] = set()
    with _transaction(write=True, wake=wake) as connection:
        if _company_member(connection, person, company_id) is None:
            return _company_unavailable(connection, person, company_id)
        task = None
        if lookup:
            resolved = _resolve_company_task(connection, person, company_id, designation)
            if "code" in resolved:
                return resolved
            task = resolved["task"]
        now = int(filelinks.clock())
        purpose = COMPANY_PREFIX + company_id
        hub_id = _participant(connection, HUB_PERSON, purpose)
        low, high = sorted((_participant(connection, person, purpose), hub_id))
        conversation = connection.execute(
            "SELECT id FROM conversations WHERE purpose = ? AND participant_low = ? AND participant_high = ?",
            (purpose, low, high),
        ).fetchone()
        if conversation is None:
            conversation_id = f"{purpose}:{_id()}"
            connection.execute(
                "INSERT INTO conversations (id, purpose, participant_low, participant_high) VALUES (?, ?, ?, ?)",
                (conversation_id, purpose, low, high),
            )
        else:
            conversation_id = conversation["id"]
            connection.execute("UPDATE conversations SET blocked = 0 WHERE id = ?", (conversation_id,))
            connection.execute(
                "UPDATE messages SET body = NULL, received = 1 WHERE conversation_id = ? AND sender = ? AND received = 0",
                (conversation_id, hub_id),
            )
            connection.execute(
                "UPDATE company_message_states SET status = 'done', status_at = ? WHERE status = 'new' "
                "AND message_id IN (SELECT id FROM messages WHERE conversation_id = ?)", (now, conversation_id),
            )
        message_id = _insert_message(connection, conversation_id, hub_id, None, text)
        _save_states(connection, [questions.State(message_id, 0, hub_id, False, None, "info", sent_at=now, status_at=now)])
        result = {"company_id": company_id, "conversation_id": conversation_id, "message_id": message_id}
        if task is not None:
            connection.execute(
                "INSERT INTO company_task_messages (message_id, company_id, project_key, number, kind) "
                "VALUES (?, ?, ?, ?, 'answer')", (message_id, company_id, task["project_key"], task["number"]),
            )
            result["task"] = _work_task_summary(task)
        wake.add(person)
        return result


def _departed_or_hub(connection: sqlite3.Connection, conversation: sqlite3.Row) -> dict[str, Any]:
    """Собеседник не из состава компании: сам хаб с пробой доставки или ушедший коллега."""
    hub = connection.execute(
        "SELECT 1 FROM participants WHERE id IN (?, ?) AND person = ?",
        (conversation["participant_low"], conversation["participant_high"], HUB_PERSON),
    ).fetchone()
    return {"hub": True, "display_name": "This hub"} if hub else {"departed": True}


def _company_conversations(
    connection: sqlite3.Connection, person: str, *, conversation: sqlite3.Row | None = None,
    company_id: str | None = None, task: sqlite3.Row | None = None, scope: str = "all",
) -> list[dict[str, Any]]:
    """Показать рабочие разговоры в текущих компаниях. Одно представление для инбокса и ожидания.

    Состояние считается по всему разговору, отбор по задаче или виду применяется после.
    """
    if conversation is not None:
        rows = [conversation]
    elif company_id is not None:
        rows = _own_conversations(connection, person, COMPANY_PREFIX + company_id)
    else:
        rows = [row for row in _own_conversations(connection, person) if row["purpose"].startswith(COMPANY_PREFIX)]
    groups = []
    for row in rows:
        company = company_from_conversation(row["id"])
        if company is None or row["purpose"] != COMPANY_PREFIX + company:
            continue
        own = connection.execute(
            "SELECT * FROM company_members WHERE person = ? AND company_id = ?", (person, company),
        ).fetchone()
        if own is None:
            continue
        peer = _company_peer(connection, company, row)
        own_contact = _colleague(own)
        peer_contact = _colleague(peer) if peer is not None else _departed_or_hub(connection, row)
        rows_of = connection.execute(
            f"SELECT m.*, a.company_id, a.kind, a.at_human, t.project_key, t.number, t.title, t.state, t.tracker_url, "
            f"p.name AS project_name, {_STATE_COLUMNS} FROM messages m {_STATE_JOINS}"
            "LEFT JOIN company_tasks t ON (t.company_id, t.project_key, t.number) = (a.company_id, a.project_key, a.number) "
            "LEFT JOIN company_projects p ON (p.company_id, p.project_key) = (a.company_id, a.project_key) "
            "WHERE m.conversation_id = ? ORDER BY m.seq", (row["id"],),
        ).fetchall()
        hub = "hub" in peer_contact
        states, unreachable = questions.read(rows_of, hub=hub), _unreachable(peer, row, hub)
        messages = []
        for message in rows_of:
            if task is not None:
                if (message["project_key"], message["number"]) != (task["project_key"], task["number"]):
                    continue
            elif scope != "all" and (scope == "task") != (message["kind"] is not None):
                continue
            state = states[message["id"]]
            incoming = message["sender"] != row["own_id"]
            recipient = own_contact if incoming else peer_contact
            entry = {
                "conversation_id": row["id"], "company_id": company, "message_id": message["id"],
                "reply_to": message["reply_to"], "direction": "incoming" if incoming else "outgoing",
                "sender": peer_contact if incoming else own_contact, "recipient": recipient,
                "text": message["body"], "received": bool(message["received"]),
                "new": questions.is_new(states, state, incoming, unreachable),
                **questions.describe(state, None if incoming else unreachable, recipient),
            }
            files = _message_files(connection, message["id"], own["member_address"])
            if files:
                entry["files"] = files
            if message["kind"] is not None:
                entry["task"] = _work_task_summary(message)
                entry["kind"] = message["kind"]
                if message["kind"] == "question":
                    if message["answer_id"] is not None:
                        entry["question_state"] = "answered"
                        entry["answer_message_id"] = message["answer_id"]
                    else:
                        entry["question_state"] = "at_human" if message["at_human"] else "unanswered"
            messages.append(entry)
        groups.append({"conversation_id": row["id"], "company_id": company,
                       "state": "closed" if row["blocked"] else "open", "colleague": peer_contact, "messages": messages})
    return groups


def wait_snapshot(
    person: str, conversation_id: str | None = None, designation: tuple[str, str] | None = None,
    company_id: str | None = None, scope: str = "general", lookup: bool = False,
) -> dict[str, Any]:
    """Прочитать новые входящие выбранной области и состояния своих рабочих вопросов."""
    with _transaction() as connection:
        work_conversation = company_from_conversation(conversation_id)
        conversation = None
        if work_conversation is not None:
            access = _company_conversation(connection, person, conversation_id)
            if "code" in access:
                return access
            if company_id is not None and company_id != access["company_id"]:
                return {"code": "context_mismatch"}
            company_id = access["company_id"]
            conversation = access["conversation"]
        elif conversation_id is not None:
            if lookup or company_id is not None:
                return {"code": "context_mismatch"}
            conversation = _conversation(connection, person, conversation_id)
            if conversation is None:
                return {"code": "context_unavailable"}
        task = None
        if lookup:
            resolved = _resolve_company_task(connection, person, company_id, designation)
            if "code" in resolved:
                return resolved
            task = resolved["task"]
            company_id = task["company_id"]
            scope = "task"
        elif company_id is not None and _company_member(connection, person, company_id) is None:
            return _company_unavailable(connection, person, company_id)
        messages, channels, questions = [], [], []
        if conversation_id is None or work_conversation is not None:
            work = _company_conversations(connection, person, conversation=conversation,
                                          company_id=company_id, task=task, scope=scope)
            for group in work:
                for message in group["messages"]:
                    if message["new"]:
                        messages.append(message)
                    elif message["direction"] == "outgoing" and message["type"] == message.get("kind") == "question":
                        status = {key: value for key, value in message.items() if key != "text"}
                        questions.append(status)
        general = scope != "task" and company_id is None
        if general:
            rows = _own_conversations(connection, person)
            for row in rows:
                if row["purpose"].startswith(COMPANY_PREFIX) or (conversation_id is not None and row["id"] != conversation_id):
                    continue
                for message in connection.execute(
                    "SELECT id, reply_to, body FROM messages WHERE conversation_id = ? AND sender <> ? AND received = 0 "
                    "ORDER BY seq", (row["id"], row["own_id"]),
                ):
                    entry = {"conversation_id": row["id"], "purpose": row["purpose"], "message_id": message["id"],
                             "reply_to": message["reply_to"], "text": message["body"]}
                    if row["purpose"] == CHANNEL:
                        entry["label"] = row["label"]
                    messages.append(entry)
                if conversation_id is None and row["purpose"] == CHANNEL and not row["blocked"] and connection.execute(
                    "SELECT 1 FROM invites WHERE conversation_id = ? AND creator = ?", (row["id"], row["own_id"])
                ).fetchone() is not None and connection.execute(
                    "SELECT 1 FROM messages WHERE conversation_id = ? AND sender = ?", (row["id"], row["own_id"])
                ).fetchone() is None:
                    channels.append({"conversation_id": row["id"], "label": row["label"]})
        result: dict[str, Any] = {"messages": messages}
        if questions or task is not None:
            result["questions"] = questions
        if company_id is not None:
            result["company_id"] = company_id
        if task is not None:
            result["task"] = _work_task_summary(task)
        if conversation_id is None:
            if general:
                result["channels"] = channels
        else:
            result["closed"] = bool(conversation["blocked"])
            if work_conversation is None:
                result["purpose"] = conversation["purpose"]
        return result


def company_message(person: str, message_id: str) -> dict[str, Any] | None:
    """Одно рабочее сообщение своего разговора и состояние вопроса, к которому оно относится; иначе None."""
    with _transaction() as connection:
        found = connection.execute("SELECT conversation_id FROM messages WHERE id = ?", (message_id,)).fetchone()
        access = _company_conversation(connection, person, found[0]) if found is not None else {"code": "context_unavailable"}
        if "code" in access:
            return None
        group, = _company_conversations(connection, person, conversation=access["conversation"])
        entries = {entry["message_id"]: entry for entry in group["messages"]}
        message = entries[message_id]
        question = entries.get(message_id if message["type"] == "question" else message.get("question_id"))
        return {"message": message, "question": None if question is None else questions.link(question)}


def company_messages(person: str) -> list[dict[str, Any]]:
    """Все рабочие разговоры человека одним снимком, для отбора и счетчиков."""
    with _transaction() as connection:
        return _company_conversations(connection, person)


_COMPANY_ACCESS = """
    SELECT c.id AS company_id, c.name, c.creator_address, m.member_address
    FROM companies c JOIN company_members m ON m.company_id = c.id
"""


def _company_member(connection: sqlite3.Connection, owner: str, company_id: str) -> sqlite3.Row | None:
    return connection.execute(_COMPANY_ACCESS + " WHERE m.person = ? AND c.id = ?", (owner, company_id)).fetchone()


def _company_deletion_mark(owner: str, company_id: str) -> str:
    values = json.dumps(["company-deleted", company_id, owner], separators=(",", ":"))
    return hashlib.sha256(values.encode("utf-8")).hexdigest()


def _company_unavailable(connection: sqlite3.Connection, owner: str, company_id: str) -> dict[str, str]:
    deleted = connection.execute(
        "SELECT 1 FROM company_deletion_marks WHERE mark = ?", (_company_deletion_mark(owner, company_id),),
    ).fetchone()
    return {"code": "company_deleted" if deleted else "company_unavailable"}


def _company_summary(member: sqlite3.Row) -> dict[str, Any]:
    return {
        "company_id": member["company_id"], "name": member["name"],
        "member_address": member["member_address"],
        "is_creator": member["member_address"] == member["creator_address"],
    }


def _colleague(row: sqlite3.Row) -> dict[str, Any]:
    result = {"member_address": row["member_address"], "display_name": row["display_name"]}
    if row["role"] is not None:
        result["role"] = row["role"]
    return result


def _company_projects(connection: sqlite3.Connection, company_id: str) -> list[dict[str, str]]:
    return [dict(row) for row in connection.execute(
        "SELECT project_key, name FROM company_projects WHERE company_id = ? ORDER BY project_key", (company_id,),
    )]


def _task_summary(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "designation": f'{row["project_key"]}-{row["number"]}',
        "project_key": row["project_key"], "title": row["title"], "state": row["state"],
    }


def _open_with(company_id: str, designation: str) -> dict[str, Any]:
    """готовый вызов, которым агент любого участника компании открывает задачу."""
    return {"tool": "read_company_tasks", "arguments": {"company_id": company_id, "designation": designation}}


def _work_task_summary(row: sqlite3.Row) -> dict[str, Any]:
    """Короткий блок задачи для сообщений и ожидания, с трекером при наличии."""
    result = {**_task_summary(row), "project_name": row["project_name"]}
    if row["tracker_url"] is not None:
        result["tracker_url"] = row["tracker_url"]
    result["open_with"] = _open_with(row["company_id"], result["designation"])
    return result


def _company_snapshot(connection: sqlite3.Connection, company: sqlite3.Row) -> dict[str, Any]:
    company_id = company["company_id"]
    members = connection.execute(
        "SELECT member_address, display_name, role FROM company_members WHERE company_id = ? ORDER BY seq",
        (company_id,),
    )
    tasks = connection.execute(
        "SELECT project_key, number, title, state FROM company_tasks WHERE company_id = ? ORDER BY project_key, number",
        (company_id,),
    )
    return {
        **_company_summary(company), "creator_address": company["creator_address"],
        "members": [_colleague(row) for row in members], "projects": _company_projects(connection, company_id),
        "tasks": [_task_summary(row) for row in tasks],
    }


def create_company(owner: str, name: str, display_name: str | None) -> dict[str, Any]:
    """Создать компанию и ее первое членство атомарно."""
    with _transaction(write=True) as connection:
        company_id, address = _id(), _id()
        connection.execute("INSERT INTO companies (id, name, creator_address) VALUES (?, ?, ?)", (company_id, name, address))
        connection.execute(
            "INSERT INTO company_members (company_id, person, member_address, display_name) VALUES (?, ?, ?, ?)",
            (company_id, owner, address, display_name),
        )
        return _company_snapshot(connection, _company_member(connection, owner, company_id))


def list_companies(owner: str) -> list[dict[str, Any]]:
    """Список компаний только своего членства."""
    with _transaction() as connection:
        return [_company_summary(row) for row in connection.execute(
            _COMPANY_ACCESS + " WHERE m.person = ? ORDER BY m.seq", (owner,),
        )]


def support_contacts(person: str, addresses: tuple[str, ...], company_id: str | None = None) -> list[dict[str, Any]]:
    """Коллеги человека с адресами поддержки, без него самого: себе агент написать не может."""
    if not addresses:
        return []
    query = (
        "SELECT c.name AS company_name, peer.* FROM company_members own JOIN company_members peer USING (company_id) "
        "JOIN companies c ON c.id = own.company_id WHERE own.person = ? AND peer.person <> own.person "
        f"AND peer.member_address IN ({','.join('?' * len(addresses))}) AND (? IS NULL OR own.company_id = ?) ORDER BY own.seq"
    )
    with _transaction() as connection:
        return [{"company_id": row["company_id"], "company_name": row["company_name"], **_colleague(row)}
                for row in connection.execute(query, (person, *addresses, company_id, company_id))]


def get_company(owner: str, company_id: str) -> dict[str, Any]:
    """Рабочие данные компании одним снимком, доступным ее участнику."""
    with _transaction() as connection:
        company = _company_member(connection, owner, company_id)
        if company is None:
            return _company_unavailable(connection, owner, company_id)
        return _company_snapshot(connection, company)


def create_company_invite(owner: str, company_id: str, code_ref: str, expires_at: int) -> dict[str, Any]:
    """Выдать многоразовое приглашение от имени действующего участника."""
    with _transaction(write=True) as connection:
        company = _company_member(connection, owner, company_id)
        if company is None:
            return _company_unavailable(connection, owner, company_id)
        connection.execute(
            "INSERT INTO company_invites (code_ref, company_id, expires_at) VALUES (?, ?, ?)",
            (code_ref, company_id, expires_at),
        )
        return {"company_id": company_id, "name": company["name"]}


def accept_company_invite(
    owner: str, code_ref: str, now: int, display_name: str | None, role: str | None,
    invite_seconds: int | None = None, new_agent: bool = False,
) -> dict[str, Any]:
    """Вступить по действующему коду или прочитать текущие сведения при повторном приеме.

    С invite_seconds исключенному коллеге подходит только приглашение, выданное позже исключения.
    С new_agent отпечаток нового доступа записывается в той же транзакции и только при успешном вступлении.
    """
    with _transaction(write=True) as connection:
        invite = connection.execute(
            "SELECT company_id, expires_at FROM company_invites WHERE code_ref = ?", (code_ref,),
        ).fetchone()
        if invite is None:
            return {"code": "company_invite_unavailable"}
        if invite["expires_at"] <= now:
            return {"code": "company_invite_expired"}
        company_id = invite["company_id"]
        company = _company_member(connection, owner, company_id)
        if company is None:
            if display_name is None:
                return {"code": "company_display_name_required"}
            if invite_seconds is not None:
                removal = connection.execute(
                    "SELECT removed_at FROM company_removals WHERE company_id = ? AND person = ?", (company_id, owner),
                ).fetchone()
                if removal is not None and invite["expires_at"] - invite_seconds <= removal[0]:
                    return {"code": "company_invite_before_removal"}
                connection.execute("DELETE FROM company_removals WHERE company_id = ? AND person = ?", (company_id, owner))
            if new_agent:
                connection.execute("INSERT INTO agents (ref) VALUES (?)", (owner,))
            connection.execute(
                "INSERT INTO company_members (company_id, person, member_address, display_name, role) "
                "VALUES (?, ?, ?, ?, ?)", (company_id, owner, _id(), display_name, role),
            )
            company = _company_member(connection, owner, company_id)
        return _company_snapshot(connection, company)


def update_company_profile(
    owner: str, company_id: str, fields: dict[str, Any], request_error: str | None,
) -> dict[str, Any]:
    """Изменить только явно указанные поля членства владельца доступа."""
    with _transaction(write=True) as connection:
        company = _company_member(connection, owner, company_id)
        if company is None:
            return _company_unavailable(connection, owner, company_id)
        if request_error:
            return {"code": request_error}
        if "display_name" in fields:
            connection.execute("UPDATE company_members SET display_name = ? WHERE company_id = ? AND person = ?",
                               (fields["display_name"], company_id, owner))
        if "role" in fields:
            connection.execute("UPDATE company_members SET role = ? WHERE company_id = ? AND person = ?",
                               (fields["role"], company_id, owner))
        return _company_snapshot(connection, company)


def create_company_project(owner: str, company_id: str, name: str | None, key: str | None) -> dict[str, Any]:
    """Выбранный ключ уникален в компании. Отказ возвращает ее занятые ключи без записи."""
    with _transaction(write=True) as connection:
        if _company_member(connection, owner, company_id) is None:
            return _company_unavailable(connection, owner, company_id)
        keys = [project["project_key"] for project in _company_projects(connection, company_id)]
        if not key:
            return {"code": "project_key_required", "occupied_keys": keys}
        if not key.isascii() or not key.isalpha():
            return {"code": "project_key_invalid", "occupied_keys": keys}
        if key in keys:
            return {"code": "project_key_taken", "occupied_keys": keys}
        if name is None:
            return {"code": "project_name_required", "occupied_keys": keys}
        connection.execute("INSERT INTO company_projects (company_id, project_key, name) VALUES (?, ?, ?)",
                           (company_id, key, name))
        return {"company_id": company_id, "project_key": key, "name": name}


_TASK_SELECT = "SELECT t.*, p.name AS project_name, c.name AS company_name"
_TASK_FROM = """
    FROM company_tasks t
    JOIN company_projects p USING (company_id, project_key)
    JOIN companies c ON c.id = t.company_id
"""
_TASK_ROWS = _TASK_SELECT + _TASK_FROM


def _task_details(connection: sqlite3.Connection, row: sqlite3.Row, reader: str | None = None) -> dict[str, Any]:
    """Единое представление задачи для чтения, записи и инбокса.

    reader это адрес участника, для которого подписываются ссылки скачивания файлов задачи.
    """
    company_id, project_key, number = row["company_id"], row["project_key"], row["number"]
    members = connection.execute(
        """SELECT m.member_address, m.display_name, m.role, a.participation
           FROM company_task_members a JOIN company_members m USING (company_id, member_address)
           WHERE a.company_id = ? AND a.project_key = ? AND a.number = ?
           ORDER BY m.seq""", (company_id, project_key, number),
    )
    creator = connection.execute(
        "SELECT member_address, display_name FROM company_members WHERE company_id = ? AND member_address = ?",
        (company_id, row["creator_address"]),
    ).fetchone()
    outcomes = connection.execute(
        "SELECT o.outcome FROM company_task_outcomes o JOIN messages m ON m.id = o.answer_id "
        "WHERE o.company_id = ? AND o.project_key = ? AND o.number = ? GROUP BY m.seq ORDER BY m.seq",
        (company_id, project_key, number),
    )
    designation = f"{project_key}-{number}"
    details = {
        **_task_summary(row), "company_id": company_id, "company_name": row["company_name"],
        "outcomes": [outcome["outcome"] for outcome in outcomes],
        "project_name": row["project_name"], "description": row["description"], "tracker_url": row["tracker_url"],
        "created_by": dict(creator) if creator else {"departed": True}, "members": [
            {**_colleague(member), **({"participation": member["participation"]} if member["participation"] else {})}
            for member in members
        ],
        "files": _task_files(connection, company_id, project_key, number, reader),
        "open_with": _open_with(company_id, designation),
        "colleague_line": (
            f"{designation} in the company {row['company_name']}: the agent of any member of this company opens it "
            f"with read_company_tasks and this designation."
        ),
    }
    if row["tracker_url"] is None:
        details["tracker_hint"] = (
            "This task has no tracker link yet. If the company keeps a tracker card for it, add the link with "
            "update_company_task and fields.tracker_url, so colleagues and their humans can open the card."
        )
    return details


def _task_row(connection: sqlite3.Connection, company_id: str, project_key: str, number: int | str) -> sqlite3.Row | None:
    return connection.execute(
        _TASK_ROWS + " WHERE t.company_id = ? AND t.project_key = ? AND t.number = ?", (company_id, project_key, number),
    ).fetchone()


def _company_has_addresses(connection: sqlite3.Connection, company_id: str, addresses: set[str]) -> bool:
    members = connection.execute("SELECT member_address FROM company_members WHERE company_id = ?", (company_id,))
    return addresses.issubset({row[0] for row in members})


def _add_task_members(
    connection: sqlite3.Connection, company_id: str, project_key: str, number: int, addresses: set[str],
) -> None:
    connection.executemany(
        "INSERT INTO company_task_members (company_id, project_key, number, member_address) VALUES (?, ?, ?, ?)",
        ((company_id, project_key, number, address) for address in addresses),
    )


def create_company_task(
    owner: str, company_id: str, project_key: str, title: str | None,
    description: str | None, addresses: set[str] | None, tracker_url: str | None,
) -> dict[str, Any]:
    """Выдать номер, создать открытую задачу с назначениями и вернуть ее одним снимком записи."""
    with _transaction(write=True) as connection:
        company = _company_member(connection, owner, company_id)
        if company is None:
            return _company_unavailable(connection, owner, company_id)
        if title is None:
            return {"code": "task_title_required"}
        if addresses is None or not _company_has_addresses(connection, company_id, addresses):
            return {"code": "task_members_unavailable"}
        counter = connection.execute(
            "UPDATE company_projects SET last_number = last_number + 1 "
            "WHERE company_id = ? AND project_key = ? RETURNING last_number", (company_id, project_key),
        ).fetchone()
        if counter is None:
            return {"code": "project_unavailable"}
        number = counter["last_number"]
        connection.execute(
            """INSERT INTO company_tasks
               (company_id, project_key, number, title, description, tracker_url, state, creator_address)
               VALUES (?, ?, ?, ?, ?, ?, 'open', ?)""",
            (company_id, project_key, number, title, description, tracker_url, company["member_address"]),
        )
        _add_task_members(connection, company_id, project_key, number, addresses)
        return _task_details(connection, _task_row(connection, company_id, project_key, number), company["member_address"])


def _assigned_tasks(
    connection: sqlite3.Connection, owner: str, company_id: str | None = None, *, open_only: bool = False,
) -> list[sqlite3.Row]:
    conditions = " WHERE m.person = ?"
    params = [owner]
    if company_id is not None:
        conditions += " AND t.company_id = ?"
        params.append(company_id)
    if open_only:
        conditions += " AND t.state = 'open'"
    return connection.execute(
        _TASK_SELECT + ", m.role AS my_role, m.member_address AS my_address" + _TASK_FROM +
        """JOIN company_task_members a USING (company_id, project_key, number)
           JOIN company_members m USING (company_id, member_address)""" + conditions
        + " ORDER BY c.name, t.company_id, t.project_key, t.number", params,
    ).fetchall()


def _own_project_tasks(
    connection: sqlite3.Connection, owner: str, company_id: str | None = None,
) -> list[dict[str, Any]]:
    projects: dict[tuple[str, str], dict[str, Any]] = {}
    for row in _assigned_tasks(connection, owner, company_id, open_only=True):
        company, key = row["company_id"], row["project_key"]
        project = projects.setdefault((company, key), {
            "company_id": company, "company_name": row["company_name"], "project_key": key,
            "project_name": row["project_name"], "tasks": [],
        })
        project["tasks"].append(_task_summary(row))
    return list(projects.values())


def _resolve_company_task(
    connection: sqlite3.Connection, owner: str, company_id: str | None, designation: tuple[str, str] | None,
) -> dict[str, Any]:
    """Разрешить обозначение только среди доступных компаний в текущей транзакции."""
    if company_id is not None and _company_member(connection, owner, company_id) is None:
        denied = _company_unavailable(connection, owner, company_id)
        if denied["code"] == "company_deleted":
            return denied
    elif designation is not None:
        project_key, number = designation
        params = [owner, project_key, number]
        query = _TASK_ROWS + " JOIN company_members m USING (company_id) WHERE m.person = ? AND t.project_key = ? AND t.number = ?"
        if company_id is not None:
            query += " AND t.company_id = ?"
            params.append(company_id)
        rows = connection.execute(query + " ORDER BY c.name, t.company_id", params).fetchall()
        if len(rows) == 1:
            return {"task": rows[0]}
        if rows:
            return {"code": "task_ambiguous", "companies": [
                {"company_id": row["company_id"], "name": row["company_name"]} for row in rows
            ]}
    return {"code": "task_unavailable", "projects": _own_project_tasks(connection, owner)}


def read_company_tasks(
    owner: str, company_id: str | None, designation: tuple[str, str] | None, *, lookup: bool,
) -> dict[str, Any]:
    """Прочитать задачу в доступной компании или открытые назначения своего доступа."""
    with _transaction() as connection:
        if lookup or (company_id is not None and _company_member(connection, owner, company_id) is None):
            resolved = _resolve_company_task(connection, owner, company_id, designation)
            if "task" in resolved:
                task = resolved["task"]
                reader = _company_member(connection, owner, task["company_id"])["member_address"]
                return {"task": _task_details(connection, task, reader)}
            return resolved
        return {"projects": _own_project_tasks(connection, owner, company_id)}


def _company_inbox(connection: sqlite3.Connection, owner: str) -> list[dict[str, Any]]:
    tasks = []
    for row in _assigned_tasks(connection, owner):
        task = _task_details(connection, row, row["my_address"])
        if row["my_role"] is not None:
            task["my_role"] = row["my_role"]
        tasks.append(task)
    return tasks


def _change_task_members(
    connection: sqlite3.Connection, row: sqlite3.Row, addresses: set[str],
) -> None:
    company_id, project_key, number = row["company_id"], row["project_key"], row["number"]
    assigned = {member[0] for member in connection.execute(
        "SELECT member_address FROM company_task_members WHERE company_id = ? AND project_key = ? AND number = ?",
        (company_id, project_key, number),
    )}
    connection.executemany(
        "DELETE FROM company_task_members WHERE company_id = ? AND project_key = ? AND number = ? AND member_address = ?",
        ((company_id, project_key, number, address) for address in assigned - addresses),
    )
    _add_task_members(connection, company_id, project_key, number, addresses - assigned)


def update_company_task(
    owner: str, company_id: str, designation: tuple[str, str] | None, fields: dict[str, Any],
    request_error: str | None,
) -> dict[str, Any]:
    """Применить переданные поля и разницу назначений в одной транзакции без пробуждения.

    remove_files убирает файлы задачи у всех, убрать может любой участник компании. Закрытие задает живым
    файлам срок 30 дней, повторное открытие в этот срок его снимает.
    """
    remove: list[Path] = []
    with _transaction(write=True, remove=remove) as connection:
        member = _company_member(connection, owner, company_id)
        if member is None:
            return _company_unavailable(connection, owner, company_id)
        row = _task_row(connection, company_id, *designation) if designation else None
        if row is None:
            return {"code": "task_unavailable"}
        if request_error:
            return {"code": request_error}
        project_key, number = row["project_key"], row["number"]
        now = int(filelinks.clock())
        removed = sorted(fields.get("remove_files", ()))
        for file_id in removed:
            if connection.execute(
                "SELECT 1 FROM company_files WHERE id = ? AND company_id = ? AND project_key = ? AND number = ? "
                "AND state = 'stored' AND (expires_at IS NULL OR expires_at > ?)", (file_id, company_id, project_key, number, now),
            ).fetchone() is None:
                return {"code": "file_unavailable", "file_id": file_id}
        if "member_addresses" in fields:
            addresses = fields["member_addresses"]
            if not _company_has_addresses(connection, company_id, addresses):
                return {"code": "task_members_unavailable"}
            _change_task_members(connection, row, addresses)
        for file_id in removed:
            connection.execute(
                "UPDATE company_files SET state = 'deleted', deleted_reason = 'removed', deleted_at = ?, deleted_by = ? "
                "WHERE id = ?", (now, member["member_address"], file_id),
            )
            remove.append(file_path(company_id, file_id))
        state = fields.get("state", row["state"])
        if state != row["state"]:
            task_files = "WHERE company_id = ? AND project_key = ? AND number = ? AND state = 'stored'"
            if state == "closed":
                connection.execute("UPDATE company_files SET expires_at = ? " + task_files + " AND expires_at IS NULL",
                                   (now + filelinks.KEEP_SECONDS, company_id, project_key, number))
            else:
                connection.execute("UPDATE company_files SET expires_at = NULL " + task_files + " AND expires_at > ?",
                                   (company_id, project_key, number, now))
        changed = tuple(fields.get(column, row[column]) for column in ("title", "description", "tracker_url", "state"))
        connection.execute(
            """UPDATE company_tasks SET title = ?, description = ?, tracker_url = ?, state = ?
               WHERE company_id = ? AND project_key = ? AND number = ?""",
            (*changed, company_id, project_key, number),
        )
        return _task_details(connection, _task_row(connection, company_id, project_key, number), member["member_address"])


def set_task_participation(
    owner: str, company_id: str, designation: tuple[str, str] | None, text: str | None,
) -> dict[str, Any]:
    """Заменить одну собственную запись об участии без изменения чужих записей."""
    with _transaction(write=True) as connection:
        company = _company_member(connection, owner, company_id)
        if company is None:
            return _company_unavailable(connection, owner, company_id)
        row = _task_row(connection, company_id, *designation) if designation else None
        if row is None:
            return {"code": "task_unavailable"}
        if text is None:
            return {"code": "task_participation_required"}
        project_key, number = row["project_key"], row["number"]
        updated = connection.execute(
            """UPDATE company_task_members SET participation = ?
               WHERE company_id = ? AND project_key = ? AND number = ? AND member_address = ?""",
            (text, company_id, project_key, number, company["member_address"]),
        )
        if not updated.rowcount:
            return {"code": "task_not_assigned"}
        return _task_details(connection, row, company["member_address"])


def _delete_company(connection: sqlite3.Connection, company_id: str, remove: list[Path]) -> None:
    """Сохранить только метки действующих участников и удалить рабочие строки компании.

    Записи о файлах уходят каскадом, каталог файлов компании стирается после фиксации.
    """
    remove.append(files_root() / company_id)
    members = connection.execute("SELECT person FROM company_members WHERE company_id = ?", (company_id,)).fetchall()
    connection.executemany(
        "INSERT INTO company_deletion_marks (mark) VALUES (?)",
        ((_company_deletion_mark(member["person"], company_id),) for member in members),
    )
    purpose = COMPANY_PREFIX + company_id
    connection.execute("DELETE FROM messages WHERE conversation_id IN (SELECT id FROM conversations WHERE purpose = ?)", (purpose,))
    connection.execute("DELETE FROM conversations WHERE purpose = ?", (purpose,))
    connection.execute("DELETE FROM participants WHERE purpose = ?", (purpose,))
    connection.execute("DELETE FROM companies WHERE id = ?", (company_id,))


def leave_company(owner: str, company_id: str) -> dict[str, Any]:
    """Выход, передача прав самому давнему коллеге или удаление при последнем выходе."""
    remove: list[Path] = []
    with _transaction(write=True, remove=remove) as connection:
        company = _company_member(connection, owner, company_id)
        if company is None:
            return _company_unavailable(connection, owner, company_id)
        address = company["member_address"]
        if address == company["creator_address"]:
            successor = connection.execute(
                "SELECT member_address FROM company_members WHERE company_id = ? AND member_address <> ? ORDER BY seq LIMIT 1",
                (company_id, address),
            ).fetchone()
            if successor is None:
                _delete_company(connection, company_id, remove)
                return {"company_deleted": True}
            connection.execute("UPDATE companies SET creator_address = ? WHERE id = ?", (successor["member_address"], company_id))
        connection.execute("DELETE FROM company_members WHERE company_id = ? AND member_address = ?", (company_id, address))
        return {"company_deleted": False}


def remove_company_member(owner: str, company_id: str, address: str, now: int | None = None) -> dict[str, Any]:
    """Создатель исключает коллегу. Назначения коллеги удаляются каскадно.

    С now запоминается время исключения: прежние приглашения его больше не возвращают.
    """
    with _transaction(write=True) as connection:
        company = _company_member(connection, owner, company_id)
        if company is None:
            return _company_unavailable(connection, owner, company_id)
        if company["member_address"] != company["creator_address"]:
            return {"code": "company_creator_required"}
        if address == company["creator_address"]:
            return {"code": "company_use_leave"}
        removed_person = connection.execute(
            "SELECT person FROM company_members WHERE company_id = ? AND member_address = ?", (company_id, address),
        ).fetchone()
        removed = connection.execute(
            "DELETE FROM company_members WHERE company_id = ? AND member_address = ?", (company_id, address),
        )
        if not removed.rowcount:
            return {"code": "company_member_unavailable"}
        if now is not None:
            connection.execute(
                "INSERT OR REPLACE INTO company_removals (company_id, person, removed_at) VALUES (?, ?, ?)",
                (company_id, removed_person[0], now),
            )
        return _company_snapshot(connection, company)


def delete_company(owner: str, company_id: str) -> dict[str, Any]:
    """Удалить компанию от имени создателя в той же транзакции, где проверены его права."""
    remove: list[Path] = []
    with _transaction(write=True, remove=remove) as connection:
        company = _company_member(connection, owner, company_id)
        if company is None:
            return _company_unavailable(connection, owner, company_id)
        if company["member_address"] != company["creator_address"]:
            return {"code": "company_creator_required"}
        _delete_company(connection, company_id, remove)
        return {}


# Файлы рабочей части: место под файл, загрузка, скачивание по подписанной ссылке, сроки хранения.
# Ссылки подписываются для адреса участника, который читает задачу или сообщение; проверка при загрузке и скачивании
# ищет этот адрес среди текущих участников компании файла.

def _file_key(connection: sqlite3.Connection, *, create: bool = False) -> bytes | None:
    if create:
        connection.execute("INSERT OR IGNORE INTO hub_secrets (name, value) VALUES (?, ?)", (FILE_KEY, secrets.token_bytes(32)))
    row = connection.execute("SELECT value FROM hub_secrets WHERE name = ?", (FILE_KEY,)).fetchone()
    return bytes(row[0]) if row else None


def file_link_key() -> bytes | None:
    """Ключ подписи ссылок или None, пока никто не запрашивал место под файл."""
    with _transaction() as connection:
        return _file_key(connection)


def _company_used(connection: sqlite3.Connection, company_id: str) -> int:
    return connection.execute(
        "SELECT COALESCE(SUM(size), 0) FROM company_files WHERE company_id = ? AND state IN ('pending', 'stored')",
        (company_id,),
    ).fetchone()[0]


def _largest_files(connection: sqlite3.Connection, company_id: str) -> list[dict[str, Any]]:
    """До пяти самых больших файлов компании: что можно убрать, чтобы освободить место."""
    result = []
    for row in connection.execute(
        "SELECT id, name, size, project_key, number, message_id FROM company_files "
        "WHERE company_id = ? AND state = 'stored' ORDER BY size DESC, stored_at LIMIT 5", (company_id,),
    ):
        entry: dict[str, Any] = {"file_id": row["id"], "name": row["name"], "size_bytes": row["size"]}
        if row["project_key"] is not None:
            entry["designation"] = f'{row["project_key"]}-{row["number"]}'
        elif row["message_id"] is not None:
            entry["message_id"] = row["message_id"]
        else:
            entry["unattached"] = True
        result.append(entry)
    return result


def reserve_file(
    owner: str, company_id: str, designation: tuple[str, str] | None, name: str, size: int, now: int, *, lookup: bool,
) -> dict[str, Any]:
    """Занять место под файл задачи или будущего сообщения. При отказе ничего не записывается."""
    with _transaction(write=True) as connection:
        member = _company_member(connection, owner, company_id)
        if member is None:
            return _company_unavailable(connection, owner, company_id)
        task = None
        if lookup:
            task = _task_row(connection, company_id, *designation) if designation else None
            if task is None:
                return {"code": "task_unavailable", "projects": _own_project_tasks(connection, owner, company_id)}
        used = _company_used(connection, company_id)
        if size > FILE_MAX_BYTES or used + size > COMPANY_FILES_MAX_BYTES:
            too_large = size > FILE_MAX_BYTES
            return {"code": "file_too_large" if too_large else "company_files_full",
                    "size_bytes": size, "limit_bytes": FILE_MAX_BYTES if too_large else COMPANY_FILES_MAX_BYTES,
                    "file_limit_bytes": FILE_MAX_BYTES, "company_limit_bytes": COMPANY_FILES_MAX_BYTES,
                    "used_bytes": used, "free_bytes": max(COMPANY_FILES_MAX_BYTES - used, 0),
                    "largest_files": _largest_files(connection, company_id)}
        key = _file_key(connection, create=True)
        file_id = _id()
        connection.execute(
            "INSERT INTO company_files (id, company_id, project_key, number, uploader_address, name, size, state, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (file_id, company_id, task["project_key"] if task else None, task["number"] if task else None,
             member["member_address"], name, size, now),
        )
        attached = ({"kind": "task", "designation": f'{task["project_key"]}-{task["number"]}', "company_id": company_id}
                    if task else {"kind": "message", "company_id": company_id})
        return {"file_id": file_id, "company_id": company_id, "member_address": member["member_address"], "key": key,
                "name": name, "size_bytes": size, "attached_to": attached,
                "used_bytes": used + size, "limit_bytes": COMPANY_FILES_MAX_BYTES, "file_limit_bytes": FILE_MAX_BYTES}


def upload_target(file_id: str, address: str) -> dict[str, Any] | None:
    """Ожидающая загрузки запись, если ее автор по-прежнему участник компании."""
    with _transaction() as connection:
        row = connection.execute(
            "SELECT f.company_id, f.size, f.created_at FROM company_files f JOIN company_members m "
            "ON m.company_id = f.company_id AND m.member_address = f.uploader_address "
            "WHERE f.id = ? AND f.uploader_address = ? AND f.state = 'pending'", (file_id, address),
        ).fetchone()
        return dict(row) if row else None


def mark_stored(file_id: str, address: str, sha256: str, now: int) -> dict[str, Any] | None:
    """Загрузка завершена: файл задачи сразу виден в задаче, файл сообщения ждет send_message сутки."""
    with _transaction(write=True) as connection:
        row = connection.execute(
            "SELECT f.*, t.state AS task_state FROM company_files f JOIN company_members m "
            "ON m.company_id = f.company_id AND m.member_address = f.uploader_address "
            "LEFT JOIN company_tasks t ON (t.company_id, t.project_key, t.number) = (f.company_id, f.project_key, f.number) "
            "WHERE f.id = ? AND f.uploader_address = ? AND f.state = 'pending'", (file_id, address),
        ).fetchone()
        if row is None:
            return None
        expires_at = now + filelinks.KEEP_SECONDS if row["task_state"] == "closed" else None
        connection.execute(
            "UPDATE company_files SET state = 'stored', sha256 = ?, stored_at = ?, expires_at = ? WHERE id = ?",
            (sha256, now, expires_at, file_id),
        )
        result: dict[str, Any] = {"file_id": file_id, "name": row["name"], "size_bytes": row["size"], "sha256": sha256,
                                  "company_id": row["company_id"]}
        if row["project_key"] is not None:
            result["attached_to"] = {"kind": "task", "designation": f'{row["project_key"]}-{row["number"]}',
                                     "company_id": row["company_id"]}
            result["expires_at"] = filelinks.stamp(expires_at)
        else:
            result["attached_to"] = {"kind": "message", "company_id": row["company_id"]}
            result["attach_by"] = filelinks.stamp(now + filelinks.UNATTACHED_SECONDS)
        return result


def download_target(file_id: str, address: str, now: int) -> dict[str, Any] | None:
    """Файл для скачивания: читающий адрес остается участником компании, у файла сообщения он одна из сторон."""
    with _transaction() as connection:
        row = connection.execute(
            "SELECT f.* FROM company_files f JOIN company_members m ON m.company_id = f.company_id AND m.member_address = ? "
            "WHERE f.id = ? AND f.state = 'stored' AND (f.expires_at IS NULL OR f.expires_at > ?) "
            "AND (f.project_key IS NOT NULL OR f.message_id IS NOT NULL)", (address, file_id, now),
        ).fetchone()
        if row is None:
            return None
        if row["message_id"] is not None and connection.execute(
            "SELECT 1 FROM messages x JOIN conversations c ON c.id = x.conversation_id "
            "JOIN participants p ON p.purpose = c.purpose AND p.id IN (c.participant_low, c.participant_high) "
            "JOIN company_members m ON m.person = p.person AND m.company_id = ? AND m.member_address = ? "
            "WHERE x.id = ?", (row["company_id"], address, row["message_id"]),
        ).fetchone() is None:
            return None
        return {"company_id": row["company_id"], "name": row["name"], "size": row["size"], "sha256": row["sha256"]}


def purge_files(now: int) -> int:
    """Сроки хранения: незавершенные и неприложенные загрузки удаляются, просроченные файлы помечаются удаленными.

    Текст сообщения не меняется. Байты стираются после фиксации. Возвращает число затронутых записей.
    """
    remove: list[Path] = []
    with _transaction(write=True, remove=remove) as connection:
        stale = connection.execute(
            "DELETE FROM company_files WHERE (state = 'pending' AND created_at <= ?) OR (state = 'stored' "
            "AND project_key IS NULL AND message_id IS NULL AND stored_at <= ?) RETURNING company_id, id",
            (now - filelinks.UPLOAD_SECONDS - filelinks.UPLOAD_GRACE_SECONDS, now - filelinks.UNATTACHED_SECONDS),
        ).fetchall()
        expired = connection.execute(
            "UPDATE company_files SET state = 'deleted', deleted_reason = 'expired', deleted_at = expires_at "
            "WHERE state = 'stored' AND expires_at IS NOT NULL AND expires_at <= ? RETURNING company_id, id", (now,),
        ).fetchall()
        for row in (*stale, *expired):
            remove.append(file_path(row[0], row[1]))
            remove.append(file_path(row[0], row[1] + ".part"))
        return len(stale) + len(expired)


def file_inventory() -> dict[tuple[str, str], tuple[str, int]]:
    """Живые записи для уборки каталога: (компания, номер) -> (состояние, время создания)."""
    with _transaction() as connection:
        return {(row[0], row[1]): (row[2], row[3]) for row in connection.execute(
            "SELECT company_id, id, state, created_at FROM company_files WHERE state IN ('pending', 'stored')",
        )}


def _member_view(connection: sqlite3.Connection, company_id: str, address: str | None) -> dict[str, Any] | None:
    if address is None:
        return None
    row = connection.execute(
        "SELECT member_address, display_name, role FROM company_members WHERE company_id = ? AND member_address = ?",
        (company_id, address),
    ).fetchone()
    return _colleague(row) if row else {"departed": True}


def _file_views(
    connection: sqlite3.Connection, rows: list[sqlite3.Row], reader: str | None,
) -> list[dict[str, Any]]:
    """Файлы задачи или сообщения. Живые со ссылкой на час для читающего, удаленные с причиной, кем и когда."""
    now = int(filelinks.clock())
    key = _file_key(connection) if reader is not None else None
    views = []
    for row in rows:
        if row["state"] == "pending":
            continue
        company_id = row["company_id"]
        if row["state"] == "deleted" or (row["expires_at"] is not None and row["expires_at"] <= now):
            deleted = row["state"] == "deleted"
            view = {"file_id": row["id"], "name": row["name"], "state": "deleted",
                    "reason": row["deleted_reason"] if deleted else "expired",
                    "deleted_at": filelinks.stamp(row["deleted_at"] if deleted else row["expires_at"])}
            if row["deleted_by"] is not None:
                view["deleted_by"] = _member_view(connection, company_id, row["deleted_by"])
            views.append(view)
            continue
        view = {"file_id": row["id"], "name": row["name"], "state": "stored", "size_bytes": row["size"],
                "sha256": row["sha256"], "uploaded_by": _member_view(connection, company_id, row["uploader_address"]),
                "uploaded_at": filelinks.stamp(row["stored_at"]), "expires_at": filelinks.stamp(row["expires_at"])}
        if key is not None:
            until = now + filelinks.DOWNLOAD_SECONDS
            link = filelinks.url(filelinks.DOWNLOAD, filelinks.sign(key, filelinks.DOWNLOAD, row["id"], reader, until))
            view.update(download_url=link, download_expires_at=filelinks.stamp(until),
                        commands=filelinks.download_commands(link, row["name"]))
        views.append(view)
    return views


def _task_files(connection: sqlite3.Connection, company_id: str, project_key: str, number: int,
                reader: str | None) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT * FROM company_files WHERE company_id = ? AND project_key = ? AND number = ? ORDER BY created_at, id",
        (company_id, project_key, number),
    ).fetchall()
    return _file_views(connection, rows, reader)


def _message_files(connection: sqlite3.Connection, message_id: str, reader: str | None) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT * FROM company_files WHERE message_id = ? ORDER BY created_at, id", (message_id,),
    ).fetchall()
    return _file_views(connection, rows, reader)


def _drop_message_files(connection: sqlite3.Connection, message_id: str, now: int, remove: list[Path]) -> None:
    """Ответ или подтверждение стирает файлы сообщения вместе с текстом; у отправителя остается пометка."""
    for row in connection.execute(
        "UPDATE company_files SET state = 'deleted', deleted_reason = 'answered', deleted_at = ? "
        "WHERE message_id = ? AND state = 'stored' RETURNING company_id, id", (now, message_id),
    ).fetchall():
        remove.append(file_path(row[0], row[1]))
