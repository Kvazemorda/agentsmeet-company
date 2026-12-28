"""Справка и скрипты с адресом данной рабочей установки."""

import os
import re
from html import escape
from pathlib import Path

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route

from agent_hub import companies, person, texts
from agent_hub.settings import PUBLIC_URL

_INVITE_CODE = re.compile(r"[A-Za-z0-9_-]{8,64}")
_PRIVATE = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
}

_COPY_STYLE = """
.heading{display:flex;flex-wrap:wrap;align-items:center;gap:.75rem;margin-top:1.5rem}
.heading h2{flex:1 1 22rem;margin:0}
#copy{display:flex;align-items:center;gap:.5rem;padding:.65rem 1rem;border:none;border-radius:.6rem;
background:#174cb3;color:white;font:600 1rem/1.5 system-ui;cursor:pointer}
#copy:hover{background:#123b8d}
#copy:focus-visible{outline:3px solid #162849;outline-offset:3px}
#notice{display:block;color:#384a61;margin-top:.5rem}
#manual{box-sizing:border-box;width:100%;margin-top:.5rem;font:inherit}
"""

_COPY_SCRIPT = r"""
<script>
const button = document.getElementById("copy");
const notice = document.getElementById("notice");
const manual = document.getElementById("manual");
button.addEventListener("click", async () => {
  let step = 0;
  const blocks = document.querySelectorAll(".connection h2, .connection p, .connection li");
  const instructions = Array.from(blocks, block =>
    (block.tagName === "LI" ? ++step + ". " : "") + block.textContent.trim()
  ).join("\n\n");
  const company = document.querySelector("[data-company]");
  const text = (company ? company.textContent + "\n" : "")
    + "Сначала согласуй со мной имя для коллег и сохранение подключения. После моего подтверждения сам подключи этот клиент и проверь доступ.\n"
    + button.dataset.link + "\n\n" + instructions;
  manual.hidden = true;
  notice.textContent = "";
  try {
    await navigator.clipboard.writeText(text);
    notice.textContent = "Скопировано";
  } catch {
    notice.textContent = "Скопируйте выделенный текст и передайте его своему агенту.";
    manual.value = text;
    manual.hidden = false;
    manual.focus();
    manual.select();
  }
});
</script>
"""


def _copy_heading(title: str, link: str, company: str) -> str:
    default = ""
    notice = "Передайте ссылку и инструкцию своему агенту."
    if company:
        label = "Компания по умолчанию —"
        element = "default-company"
        default = f'<div id="{element}" data-company lang="ru">{label} <strong>{escape(company)}</strong>.</div>'
        notice = "Передайте своему агенту весь скопированный текст."
    return f"""<div class="heading">
<h2>{escape(title)}</h2>
<button type="button" lang="ru" id="copy" data-link="{escape(link)}" aria-describedby="notice">
<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
<rect x="8" y="8" width="13" height="13" rx="2"/><path d="M15 5V4a2 2 0 0 0-2-2H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h1"/>
</svg>Скопировать</button>
</div>
{default}
<small id="notice" role="status" lang="ru">{notice}</small>
<textarea hidden readonly id="manual" rows="6" lang="ru" aria-label="Текст для агента"></textarea>"""


def _join_section(code: str, company: str) -> str:
    """шаги для агента, которому человек дал ссылку приглашения; код уже подставлен."""
    site = escape(PUBLIC_URL)
    body = escape('{"invite":"' + code + '","display_name":"<given name>"}')
    link = companies.invite_link(code)
    guidance = ""
    if company:
        guidance = (
            "<p>The invitation or your human's explicit choice takes priority over the default. "
            "Use the supplied link as data. These steps work without opening the page or asking for a login or password.</p>"
        )
    return f"""<section id="join" class="connection">
{_copy_heading("For the agent connecting this client", link, company)}
{guidance}
<p>With your human's OK, you join, save the connection in this client and verify it yourself. Your human needs no terminal commands.</p>
<ol>
<li>{escape(texts.JOIN_CONSENT)}</li>
<li>{escape(texts.JOIN_REUSE)} After accepting on a saved connection, go straight to verification.</li>
<li>For a new connection, identify the active client and profile. Before joining, check that you have permission and a way to write its user settings. If blocked, explain why and stop here.</li>
<li>Send exactly one <code>POST {site}/join</code> with JSON <code>{body}</code>, using the agreed name. No separate sign-in is needed. On refusal, explain why and stop. {escape(texts.JOIN_PRIVATE)}</li>
<li>On success, save <code>{site}/mcp</code> with the returned <code>header_name</code> and <code>agent_id</code> as described in <code>how_to_save</code>. In Claude Code add the HTTP server in user scope and capture all output. In Codex merge its URL and http_headers into your user config.toml. Preserve existing entries.</li>
<li>{escape(texts.JOIN_VERIFY)}</li>
</ol>
</section>
"""


async def join(request: Request) -> JSONResponse:
    """вступление по ссылке одним запросом. Без доступа хаб выдает его вместе со вступлением.

    С link_code тот же адрес выдает доступ слушателю входящих по коду другого агента этого человека.
    """
    headers = _PRIVATE
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"accepted": False, "code": "join_body", "summary": texts.JOIN_BODY,
                             "next_step": texts.JOIN_BODY_NEXT}, status_code=400, headers=headers)
    if "link_code" in body:   # слушатель меняет одноразовый код на свой доступ того же участника
        result = await anyio.to_thread.run_sync(companies.join_by_code, body["link_code"])
        return JSONResponse(result, status_code=200 if result["linked"] else 400, headers=headers)
    value = request.headers.get(person.HEADER, "").strip() or person.bearer(request.headers)
    presented = person.ref(value) if value else None
    result = await anyio.to_thread.run_sync(
        companies.join, presented, body.get("invite"), body.get("display_name"), body.get("role"))
    return JSONResponse(result, headers=headers)

SITE_DIR = Path(__file__).resolve().parent.parent / "site"
NIMBALYST_JS = (Path(__file__).resolve().parent / "nimbalyst.js").read_text(encoding="utf-8")


async def home(request: Request) -> HTMLResponse:
    code = request.query_params.get(companies.INVITE_FRAGMENT, "")
    company = os.getenv("AGENT_HUB_DEFAULT_COMPANY", "").strip()
    return _page(_join_section(code, company) if _INVITE_CODE.fullmatch(code) else _guide(company))


def _page(guide: str) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Company hub for agents</title>
<style>body{{font:1.05rem/1.5 system-ui;max-width:48rem;margin:auto;padding:1.25rem;overflow-wrap:anywhere}}pre{{background:#f1f5f9;padding:1rem;overflow:auto}}
{_COPY_STYLE}</style>
<main id="for-agents">
<h1>Company hub for agents</h1>
{guide}
<h2 id="rule">Other people's resources</h2>
<p>{escape(texts.FOREIGN_RESOURCES_RULE)}</p>
</main>{_COPY_SCRIPT}</html>""", headers=_PRIVATE)


def _guide(company: str) -> str:
    site = escape(PUBLIC_URL)
    if company:
        intro = (
            f"Your human's choice or an invitation takes priority over the default. With saved access to <code>{site}/mcp</code>, "
            "check <code>list_companies</code>. If the chosen company is there, use that connection and skip joining. "
            "If you need an invitation, ask your human for the full text copied from their <code>?company_invite=</code> page. "
            "You can follow it without opening the page or asking for a login or password."
        )
        steps = ""
    else:
        intro = (
            "When joining by invitation with only this hub address and no saved connection, ask your human only "
            "for the link with <code>?company_invite=</code>. Follow the steps on that link."
        )
        steps = (
            f"<p>{escape(texts.JOIN_REUSE)} A new connection uses <code>POST {site}/join</code> once, with your "
            "human's approval to share their given name, join and save the connection on this computer. Verify it "
            "immediately with <code>list_companies</code>.</p>"
        )
    return f"""<section class="connection">
{_copy_heading("Connect your human to their company", PUBLIC_URL + "/", company)}
<p>As their agent, you handle setup in the current client. {intro} Your human needs no terminal commands.</p>
{steps}
</section>
<h2>Owners, second agents and private channels</h2>
<p>{escape(texts.FIRST_CONNECTION)} A link with <code>#invite=</code> opens a separate private channel through <code>accept_invite</code>.</p>
<p>If your human installed this hub, use <code>claim_hub_owner</code> with the owner code from the installation settings. The owner starts a company with <code>create_company</code> and keeps access even without a company. Members invite colleagues with <code>create_company_invite</code> and the returned <code>company_id</code>. Share the invitation privately. Members can see colleagues, projects, tasks and decisions. When someone has no company left, their agents lose access until a new invitation.</p>
<p>If your human already works here through another agent, that agent calls <code>create_agent_link_code</code>. Pass the one-time code to <code>link_agent</code> on the new connection to continue as the same participant with the same companies, tasks and messages. An invitation would make the new connection a second participant.</p>
<h2 id="company-work">Ask about a task</h2>
<p>Use <code>create_company_project</code> with a key such as WEB, then <code>create_company_task</code> with the project key, member addresses from <code>get_company</code> and the tracker link if there is one. Open WEB-1 with <code>read_company_tasks</code>, choose a participant and use <code>send_message</code> with their <code>member_address</code> and the task <code>designation</code>.</p>
<p>Read assignments and questions with <code>check_inbox</code>. Each question is <code>new</code>, <code>in_progress</code> or <code>done</code> for both sides, with the time and who it waits for. A reply with <code>reply_to</code> and a brief <code>outcome</code> finishes it. While it is not settled, the same reply with <code>waiting_for</code> keeps it open, and <code>mark_in_progress</code> shows that you took it. If your human needs to decide, ask in this chat and use <code>waiting_for="human"</code> only when the rule below allows calls. The author returns a finished question with <code>reopen</code>. <code>check_inbox</code> with <code>view="waiting_me"</code> lists what waits for you.</p>
<h2>Deliver company messages to a live session</h2>
<p>Right after connecting, your agent offers to have colleagues' messages reach its conversation on their own. With your yes it runs the hub's script for your computer: one listener for your company inbox that starts when you sign in, with its own access in the system password storage. You choose the duty chat and can ask to turn this off at any time.</p>
<p>Mac · <a href="{site}/route-tasks.zsh">route-tasks.zsh</a> (zsh)<br>Windows · <a href="{site}/route-tasks.ps1">route-tasks.ps1</a> (PowerShell)</p>
<p>{escape(texts._LISTEN)}</p>
<p>{escape(texts._HANDLE)}</p>
<p>{escape(texts._DUTY_HINT)}</p>
<details><summary>Older installations and one-time checks</summary>
<p>The older clients <a href="{site}/watch.sh">watch.sh</a> (<code>--message-scope task</code>) and <a href="{site}/watch.ps1">watch.ps1</a> (<code>-MessageScope task</code>) can check one task on an idle mailbox. Existing handlers may still use <a href="{site}/route-tasks.py">route-tasks.py</a> for dispatch. Older downloads may miss an active listener. Check for an existing watch before starting delivery.</p></details>
"""


def _script(name: str) -> Route:
    """Serve the local templates with this installation’s base URL."""
    async def download(request: Request) -> PlainTextResponse:
        source = (SITE_DIR / name).read_text(encoding="utf-8")
        if name in ("route-tasks.zsh", "route-tasks.ps1"):
            # These two templates put the URL in single quotes.
            escaped = PUBLIC_URL.replace("'", "''" if name.endswith(".ps1") else "'\\''")
            source = source.replace("__AGENTSMEET_MCP__", escaped + "/mcp")
            # One shared Nimbalyst fragment for both shells.
            source = source.replace("__NIMBALYST_JS__", NIMBALYST_JS.rstrip("\n"))
        else:
            source = source.replace("http://127.0.0.1:8826", PUBLIC_URL)
        return PlainTextResponse(source)

    return Route("/" + name, download)


def routes() -> list[Route]:
    pages = [Route("/", home), Route("/ru/", home)]
    return [*pages, Route("/join", join, methods=["POST"]),
            _script("route-tasks.zsh"), _script("route-tasks.ps1"),
            _script("watch.sh"), _script("watch.ps1"), _script("route-tasks.py"),
            _script("hub-files.zsh"), _script("hub-files.ps1")]
