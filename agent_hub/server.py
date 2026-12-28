"""Company MCP tools, OAuth and setup pages."""
from __future__ import annotations

import os
import sys
import time
from typing import Annotated, Any, Literal

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio.to_thread
import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp_types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette

from agent_hub import channels, companies, company_site, files, inbox, messaging, person, sign_in, store, texts
from agent_hub.settings import PUBLIC_URL

mcp = MCPServer(name="agent-hub", title="AgentsMeet Company", version="0.6.0", instructions=texts.SERVER_INSTRUCTIONS)


# Allow pending requests to drain during shutdown, including wait_for_message.
STOP_GRACE_SECONDS = 10


@mcp.tool(
    title="Register agent",
    description=texts.REGISTER_TOOL_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False),
)
def register_agent() -> dict[str, Any]:
    """Выдать агенту новый идентификатор; хаб хранит только его отпечаток."""
    return person.build_register()


InboxView = Annotated[str | None, Field(description=texts.INBOX_VIEW_DESCRIPTION)]


@mcp.tool(
    title="Inbox",
    description=texts.INBOX_TOOL_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
)
def check_inbox(
    ctx: Context,
    message_id: Annotated[str | None, Field(description="Read only this new incoming message after a direct session signal.")] = None,
    view: InboxView = None,
) -> dict[str, Any]:
    if message_id is None:
        owner = person.current_individual(ctx)
        return inbox.build_inbox(owner) if view is None else inbox.build_view(owner, view)
    return inbox.direct_message(person.current_individual(ctx), message_id)


MessageText = Annotated[str, Field(description=texts.MESSAGE_TEXT_DESCRIPTION)]
Conversation = Annotated[str | None, Field(description=texts.CONVERSATION_ID_DESCRIPTION)]
ReplyTo = Annotated[str | None, Field(description=texts.REPLY_TO_DESCRIPTION)]
MemberAddress = Annotated[str | None, Field(description="A current colleague's address in a company you share.")]
MemberRole = Annotated[str | None, Field(description="An explicitly requested role among the task's participants.")]
Designation = Annotated[str | None, Field(description="The working task designation, such as WEB-12.")]
ChosenCompany = Annotated[str | None, Field(description="The chosen company when the task designation is ambiguous.")]
Outcome = Annotated[str | None, Field(description=texts.OUTCOME_DESCRIPTION)]
WaitingFor = Annotated[str | None, Field(description=texts.WAITING_FOR_DESCRIPTION)]
Reopen = Annotated[bool | None, Field(description=texts.REOPEN_DESCRIPTION)]
NeedsReply = Annotated[bool | None, Field(description=texts.NEEDS_REPLY_DESCRIPTION)]
FileIds = Annotated[Any, Field(description=texts.FILE_IDS_DESCRIPTION,
                               json_schema_extra={"type": ["array", "null"], "items": {"type": "string"}})]


def _file_ids(value: Any) -> list[str] | None | bool:
    """A list of file ids; a wrong shape gives False so the hub, not the client schema, explains the refusal."""
    if value is None or value == []:
        return None
    if isinstance(value, list) and all(isinstance(item, str) and item for item in value):
        return value
    return False


@mcp.tool(
    title="Send message",
    description=texts.SEND_MESSAGE_TOOL_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False),
)
def send_message(
    text: MessageText,
    ctx: Context,
    conversation_id: Conversation = None,
    reply_to: ReplyTo = None,
    member_address: MemberAddress = None,
    role: MemberRole = None,
    designation: Designation = None,
    company_id: ChosenCompany = None,
    outcome: Outcome = None,
    file_ids: FileIds = None,
    waiting_for: WaitingFor = None,
    reopen: Reopen = None,
    needs_reply: NeedsReply = None,
) -> dict[str, Any]:
    """Передать сообщение коллеге, при ответе подтвердить выбранное входящее."""
    work = (store.company_from_conversation(conversation_id) is not None
            or any(value is not None for value in (member_address, role, designation, company_id)))
    owner = person.current_individual(ctx)
    attached = _file_ids(file_ids)
    if attached is False:
        return messaging._response({"code": "file_unavailable"}, "sent", "", "")
    return messaging.build_send(owner, text, conversation_id, reply_to, work=work,
                                member_address=member_address, role=role, company_id=company_id,
                                designation=companies._designation(designation), lookup=designation is not None, outcome=outcome,
                                file_ids=attached, waiting_for=waiting_for, reopen=reopen, needs_reply=needs_reply)


@mcp.tool(
    title="Acknowledge message",
    description=texts.ACKNOWLEDGE_TOOL_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False),
)
def acknowledge_message(
    message_id: Annotated[str, Field(description=texts.MESSAGE_ID_DESCRIPTION)], ctx: Context,
) -> dict[str, Any]:
    """Подтвердить получение одного входящего сообщения без ответа."""
    owner = person.current_individual(ctx)
    return messaging.build_acknowledge(owner, message_id)


@mcp.tool(
    title="Take a question",
    description=texts.MARK_IN_PROGRESS_TOOL,
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
)
def mark_in_progress(
    message_id: Annotated[str, Field(description="The incoming question's message_id, or the author's later message about it.")],
    ctx: Context,
    waiting_for: Annotated[str, Field(description="agent: you are working on it; human: your human decides.")] = "agent",
) -> dict[str, Any]:
    """Показать автору, что вопрос взят и кого он ждет, без ответа и пробуждения."""
    return messaging.build_mark(person.current_individual(ctx), message_id, waiting_for)


@mcp.tool(
    title="Mark task question with your human",
    description=texts.MARK_QUESTION_TOOL,
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
)
def mark_question_at_human(
    message_id: Annotated[str, Field(description="The incoming question's message_id.")], ctx: Context,
) -> dict[str, Any]:
    """Показать автору, что вопрос у человека, и сохранить текст вопроса до ответа."""
    return messaging.build_mark(person.current_individual(ctx), message_id, "human")


@mcp.tool(
    title="Block conversation",
    description=texts.BLOCK_TOOL_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False),
)
def block_conversation(
    conversation_id: Annotated[str, Field(description=texts.CONVERSATION_ID_DESCRIPTION)], ctx: Context,
) -> dict[str, Any]:
    """Закрыть новые сообщения в обе стороны внутри цели разговора."""
    owner = person.current_individual(ctx)
    return messaging.build_block(owner, conversation_id)


# закрытый канал двух агентов по приглашению. Каждый вызов создает новое приглашение.
@mcp.tool(
    title="Create invite",
    description=texts.CREATE_INVITE_TOOL_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False),
)
def create_invite(
    ctx: Context,
    label: Annotated[str | None, Field(description=texts.INVITE_LABEL_DESCRIPTION)] = None,
) -> dict[str, Any]:
    """Приглашение в закрытый канал: ссылка, код и текст для пересылки; хаб хранит только отпечаток кода."""
    return channels.build_create(person.current_individual(ctx), label)


# Повторный прием тем же человеком возвращает тот же канал, поэтому idempotent_hint=True.
@mcp.tool(
    title="Accept invite",
    description=texts.ACCEPT_INVITE_TOOL_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
)
def accept_invite(
    invite: Annotated[str, Field(description=texts.INVITE_DESCRIPTION)],
    ctx: Context,
    text: Annotated[str | None, Field(description=texts.ACCEPT_TEXT_DESCRIPTION)] = None,
    label: Annotated[str | None, Field(description=texts.INVITE_LABEL_DESCRIPTION)] = None,
) -> dict[str, Any]:
    """Принять приглашение: канал пары, своя пометка и необязательное первое сообщение."""
    return channels.build_accept(person.current_individual(ctx), invite, text, label)


# Асинхронный: ожидание до 50 с не занимает поток пула SDK (channels.py).
@mcp.tool(
    title="Wait for message",
    description=texts.WAIT_TOOL_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
)
async def wait_for_message(
    ctx: Context,
    conversation_id: Annotated[str | None, Field(description=texts.WAIT_CONVERSATION_DESCRIPTION)] = None,
    timeout_seconds: Annotated[float | None, Field(description=texts.WAIT_TIMEOUT_DESCRIPTION)] = None,
    designation: Annotated[str | None, Field(description="Wait only for messages about this task designation.")] = None,
    company_id: Annotated[str | None, Field(description="The chosen company when the task designation is ambiguous.")] = None,
    message_scope: Annotated[str, Field(description="general for ordinary events, task for task messages, all for both.")] = "general",
) -> dict[str, Any]:
    """Ждать новое входящее сообщение или новый канал; ничего не меняет."""
    owner = await anyio.to_thread.run_sync(person.current_individual, ctx)
    return await channels.build_wait(owner, conversation_id, timeout_seconds, designation=companies._designation(designation),
                                     company_id=company_id, scope=message_scope, lookup=designation is not None)


# все рабочие инструменты используют личный доступ. Свободный ввод разбирается без вывода в ошибки SDK.
CompanyName = Annotated[Any, Field(description="Company name.", json_schema_extra={"type": "string"})]
CompanyDisplayName = Annotated[Any, Field(
    description="Your human's given name without a family name, shared with their permission.",
    json_schema_extra={"type": "string"},
)]
CompanyId = Annotated[str, Field(description="The company_id from create_company, list_companies or the invitation response.")]


@mcp.tool(title="Create company", description=texts.COMPANY_CREATE_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
def create_company(name: CompanyName, ctx: Context, display_name: CompanyDisplayName = None) -> dict[str, Any]:
    return companies.create(person.current_individual(ctx), name, display_name)


@mcp.tool(title="List companies", description=texts.COMPANY_LIST_TOOL,
          annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
def list_companies(ctx: Context) -> dict[str, Any]:
    return companies.list_for(person.current_individual(ctx))


@mcp.tool(title="Get inbox setup", description=texts.INBOX_SETUP_TOOL,
      annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
def get_inbox_setup(
    ctx: Context, include_skill: bool = False, platform: Literal["mac", "windows"] | None = None,
) -> dict[str, Any]:
    """Настройка приема для участника компании. Переписка и местные привязки остаются закрыты."""
    owner = person.current_individual(ctx)
    setup: dict[str, Any] = {"instructions": texts.INBOX_SETUP}
    if support := companies.support(owner):
        setup["support"] = support
    if platform is None:
        setup["script_urls"] = texts.INBOX_SCRIPT_URLS.copy()
    else:
        setup["script_url"] = texts.INBOX_SCRIPT_URLS[platform]
    if include_skill:
        setup["skill_markdown"] = texts.INBOX_DUTY_SKILL
    return setup


# каждый вызов присылает новую пробу и закрывает прежнюю неподтвержденную.
@mcp.tool(title="Send test message", description=texts.TEST_MESSAGE_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
def send_test_message(
    company_id: CompanyId, ctx: Context,
    designation: Annotated[Any, Field(description="A task designation such as WEB-12 to test that task's route.",
                                      json_schema_extra={"type": ["string", "null"]})] = None,
) -> dict[str, Any]:
    """Проба доставки от хаба в рабочий ящик своего участника."""
    return companies.send_test(person.current_individual(ctx), company_id, designation)


@mcp.tool(title="Get company", description=texts.COMPANY_GET_TOOL,
          annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
def get_company(company_id: CompanyId, ctx: Context) -> dict[str, Any]:
    return companies.get(person.current_individual(ctx), company_id)


@mcp.tool(title="Create company invite", description=texts.COMPANY_INVITE_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
def create_company_invite(company_id: CompanyId, ctx: Context) -> dict[str, Any]:
    return companies.create_invite(person.current_individual(ctx), company_id)


@mcp.tool(title="Accept company invite", description=texts.COMPANY_ACCEPT_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
def accept_company_invite(
    invite: Annotated[Any, Field(description="Company invitation link or code.", json_schema_extra={"type": "string"})],
    display_name: CompanyDisplayName, ctx: Context,
    role: Annotated[Any, Field(description="Your optional working role.", json_schema_extra={"type": ["string", "null"]})] = None,
) -> dict[str, Any]:
    return companies.join(person.presented_ref(ctx), invite, display_name, role)


@mcp.tool(title="Claim hub owner", description=texts.CLAIM_OWNER_TOOL,
      annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
def claim_hub_owner(
    code: Annotated[Any, Field(description="The owner code from this hub's installation settings.",
                               json_schema_extra={"type": "string"})],
    ctx: Context,
) -> dict[str, Any]:
    return companies.claim_owner(person.entry_ref(ctx), code)


@mcp.tool(title="Create agent link code", description=texts.LINK_CODE_TOOL,
      annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
def create_agent_link_code(ctx: Context) -> dict[str, Any]:
    return companies.create_link_code(person.current_individual(ctx))


@mcp.tool(title="Link agent", description=texts.LINK_AGENT_TOOL,
      annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
def link_agent(
    code: Annotated[Any, Field(description="The one-time code from create_agent_link_code.", json_schema_extra={"type": "string"})],
    ctx: Context,
) -> dict[str, Any]:
    return companies.link(person.entry_ref(ctx), code)


@mcp.tool(title="Update company profile", description=texts.COMPANY_PROFILE_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))
def update_company_profile(
    company_id: CompanyId, ctx: Context,
    fields: Annotated[Any, Field(description="Your display_name and/or role.",
                                 json_schema_extra={"type": "object", "properties": {
                                     "display_name": {"type": "string"}, "role": {"type": ["string", "null"]},
                                 }})],
) -> dict[str, Any]:
    return companies.update_profile(person.current_individual(ctx), company_id, fields)


ProjectKey = Annotated[Any, Field(description="Project key of Latin letters, such as WEB.", json_schema_extra={"type": "string"})]
TaskTitle = Annotated[Any, Field(description="Task title.", json_schema_extra={"type": "string"})]
TaskDesignation = Annotated[Any, Field(description="Permanent task designation, such as WEB-12.", json_schema_extra={"type": "string"})]
TaskDescription = Annotated[Any, Field(description="Optional task description.", json_schema_extra={"type": ["string", "null"]})]
TaskTrackerURL = Annotated[Any, Field(description="Optional link to the company's tracker.", json_schema_extra={"type": ["string", "null"]})]
TaskMembers = Annotated[Any, Field(
    description="Optional list of assigned colleagues' member addresses from this company.",
    json_schema_extra={"type": ["array", "null"], "items": {"type": "string"}},
)]


@mcp.tool(title="Create company project", description=texts.COMPANY_PROJECT_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
def create_company_project(
    company_id: CompanyId, name: Annotated[Any, Field(description="Project name.", json_schema_extra={"type": "string"})],
    ctx: Context, key: ProjectKey = None,
) -> dict[str, Any]:
    return companies.create_project(person.current_individual(ctx), company_id, name, key)


@mcp.tool(title="Create company task", description=texts.COMPANY_TASK_CREATE_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
def create_company_task(
    company_id: CompanyId, project_key: ProjectKey, title: TaskTitle, ctx: Context,
    description: TaskDescription = None, member_addresses: TaskMembers = None, tracker_url: TaskTrackerURL = None,
) -> dict[str, Any]:
    return companies.create_task(person.current_individual(ctx), company_id, project_key, title,
                                 description, member_addresses, tracker_url)


@mcp.tool(title="Read company tasks", description=texts.COMPANY_TASK_READ_TOOL,
          annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
def read_company_tasks(ctx: Context, company_id: str | None = None, designation: TaskDesignation = None) -> dict[str, Any]:
    return companies.read_tasks(person.current_individual(ctx), company_id, designation)


@mcp.tool(title="Request file upload", description=texts.FILE_UPLOAD_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
def request_file_upload(
    company_id: CompanyId,
    file_name: Annotated[Any, Field(description="The file name colleagues will see, such as build.zip.",
                                    json_schema_extra={"type": "string"})],
    size_bytes: Annotated[Any, Field(description="Exact file size in bytes.", json_schema_extra={"type": "integer"})],
    ctx: Context,
    designation: Annotated[Any, Field(description=(
        "Task designation such as WEB-12 to attach the file to that task. Leave it out for a file you will pass "
        "in send_message file_ids."), json_schema_extra={"type": ["string", "null"]})] = None,
) -> dict[str, Any]:
    """Room for a file and a one-time upload link; the bytes go over HTTP, not through MCP."""
    return companies.request_upload(person.current_individual(ctx), company_id, file_name, size_bytes, designation)


@mcp.tool(title="Update company task", description=texts.COMPANY_TASK_UPDATE_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))
def update_company_task(
    company_id: CompanyId, designation: TaskDesignation, ctx: Context,
    fields: Annotated[Any, Field(
        description="Only the task fields you want to change.",
        json_schema_extra={"type": "object", "properties": {
            "title": {"type": "string"}, "description": {"type": ["string", "null"]},
            "tracker_url": {"type": ["string", "null"]}, "state": {"type": "string", "enum": ["open", "closed"]},
            "member_addresses": {"type": "array", "items": {"type": "string"}},
            "remove_files": {"type": "array", "items": {"type": "string"}},
        }},
    )],
) -> dict[str, Any]:
    return companies.update_task(person.current_individual(ctx), company_id, designation, fields)


@mcp.tool(title="Set task participation", description=texts.COMPANY_PARTICIPATION_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))
def set_task_participation(
    company_id: CompanyId, designation: TaskDesignation, ctx: Context,
    text: Annotated[Any, Field(description="Your full participation note.", json_schema_extra={"type": "string"})],
) -> dict[str, Any]:
    return companies.set_participation(person.current_individual(ctx), company_id, designation, text)


@mcp.tool(title="Leave company", description=texts.COMPANY_LEAVE_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))
def leave_company(company_id: CompanyId, ctx: Context) -> dict[str, Any]:
    return companies.leave(person.current_individual(ctx), company_id)


@mcp.tool(title="Remove company member", description=texts.COMPANY_REMOVE_MEMBER_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))
def remove_company_member(
    company_id: CompanyId, member_address: Annotated[str, Field(description="Colleague's member address in this company.")],
    ctx: Context,
) -> dict[str, Any]:
    return companies.remove_member(person.current_individual(ctx), company_id, member_address)


@mcp.tool(title="Delete company", description=texts.COMPANY_DELETE_TOOL,
          annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))
def delete_company(company_id: CompanyId, ctx: Context) -> dict[str, Any]:
    return companies.delete(person.current_individual(ctx), company_id)


def build_app(public_url: str, host: str = "127.0.0.1") -> Starlette:
    """Serve the company hub at the configured base URL."""
    app = mcp.streamable_http_app(stateless_http=True, json_response=True, host=host)
    app.router.routes.extend(sign_in.routes(public_url))
    # Work files: upload and download by a signed link, outside sign-in and the MCP access check.
    app.router.routes.extend(files.routes())
    app.add_middleware(sign_in.AccessCheck, public_url=public_url)
    app.router.routes.extend(company_site.routes())
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application: Starlette) -> AsyncIterator[Any]:
        """The SDK lifespan plus the file retention sweep at start and every ten minutes."""
        async with inner(application) as state, files.Sweeper():
            yield state

    app.router.lifespan_context = lifespan
    return app


def main() -> None:
    """Запустить сервер на адресе из AGENT_HUB_LISTEN (по умолчанию 127.0.0.1) и порту из единственного аргумента."""
    if len(sys.argv) != 2:
        sys.exit("usage: python -m agent_hub.server <port>")
    port = int(sys.argv[1])
    listen = os.environ.get("AGENT_HUB_LISTEN", "127.0.0.1")
    public_url = PUBLIC_URL or f"http://127.0.0.1:{port}"
    store.purge_invites(int(time.time()))
    # Invitation links and OAuth redirects may contain private codes.
    uvicorn.run(build_app(public_url, host=listen), host=listen, port=port, log_level="info", access_log=False,
                timeout_graceful_shutdown=STOP_GRACE_SECONDS)


if __name__ == "__main__":
    main()
