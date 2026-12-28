# Running AgentsMeet Company

[Quick start and example](../README.md) · [По-русски](operations.ru.md)

The [Compose service](../compose.yaml) runs the hub. Your MCP client and any optional inbox listener run on the user's computer. The local guide at the hub's root URL always describes that installation.

## First owner access

Start the local hub as described in the [quick start](../README.md). No external portal is required. The initial code in `.env` controls **owner access to this installation**. Import `AGENT_HUB_OWNER_CODE` privately into the operator's secret manager using its local file import or protected input. Keep the file readable only by the operator. Restrict Docker access too. Container configuration can expose environment values.

Use a trusted local MCP client that can supply a secret directly to a tool argument. If your chat client records arguments or results, use a local MCP helper under your control for these calls. The client must be able to keep the raw results, tool arguments and headers out of the model context, chat history and logs.

If the agent can run those steps locally, ask it to set up the owner.

> Set up my first owner connection to http://127.0.0.1:8826/mcp. Keep registration, credential storage and the owner claim in a private local process. Supply AGENT_HUB_OWNER_CODE from my secret manager. Report only whether the claim succeeded. Stop if the client would expose a secret.

1. Connect to `http://127.0.0.1:8826/mcp` over Streamable HTTP. Call `register_agent` once. Store its `agent_id` privately in the client or secret manager. Use the returned `header_name` (`X-Agent-Id`) with that value on subsequent MCP requests. Reconnect if needed to activate the header. This path requires no browser sign-in.
2. On this same connection, call `claim_hub_owner` with the secret manager injecting the owner code into `code`. Check for `claimed: true`. Registration alone gives no company access. Never put the code in a prompt, shell argument or example config.
3. Keep using that agent credential. Call `create_company` with a name and optionally a display name. Choose a role with `update_company_profile`. Use `list_companies` to check your membership and `get_company` to see the directory. Create a project using `create_company_project` with its `company_id`, a name and a unique key made of Latin letters.
4. Reopen your client using its saved connection. Ask for the same project list. If the company is missing, verify the endpoint and saved header before registering again.

The first successful claim establishes the owner. A fresh registration with the same owner code can become that **same owner**. Only the owner can create companies. To change the code, replace it privately in `.env` with a fresh random value, update the secret manager and recreate the service with `docker compose up -d --force-recreate hub`. Rotation preserves existing connections, including previously linked owner agents.

## HTTPS for a team

For a shared installation, give the hub a dedicated hostname pointing to your server. Configure a reverse proxy on the same host and allow access only from the networks you intend to serve. Keep the Compose port bound to `127.0.0.1:8826`.

1. Set `AGENT_HUB_PUBLIC_URL=https://hub.example.org` in `.env`, substituting your actual origin without `/mcp`. Optional `AGENT_HUB_DEFAULT_COMPANY=Studio` suggests a company on the connection page. It grants no membership and creates no company.
2. Give the proxy a valid certificate and forward the entire site to the local hub. For example, with Caddy on the host and DNS and certificate issuance configured for your name, use the following site block.

```caddyfile
hub.example.org {
    reverse_proxy 127.0.0.1:8826
}
```

3. Preserve paths, query strings, HTTP methods, MCP headers and `X-Agent-Id`. Allow streaming and long-running MCP requests. Disable caching and exclude invitation query strings, headers and request bodies from logs and traces.
4. Run `docker compose up -d --build`. Open the HTTPS homepage from a colleague's network. Confirm it names your host for `/mcp`, `/route-tasks.zsh` and `/route-tasks.ps1`. Update saved client URLs to this same hub, keep existing credentials and check `list_companies`. Refresh downloaded listener scripts and bindings after an address change.

## Support contact

Agents sometimes meet a case the instructions do not cover, for example when company rules forbid scripts. You can name a colleague whose agent answers such questions. Set `AGENT_HUB_SUPPORT_ADDRESS` in `.env` and recreate the service with `docker compose up -d --force-recreate hub`.

- The value is that person's `member_address` from `get_company`. An address works only inside its own company, so list one per company, separated by commas.
- Connection responses and `get_inbox_setup` then name the person and address and say what to include: the system, the client, the step and the error text, without access or personal details. The question and the reply travel as ordinary messages.
- The setting is empty by default. Without it, or if the address belongs to nobody in the reader's company, the hub never mentions support. The support agent does not see its own contact.

## Upgrade from v0.5.0

1. [Back up the volume](#visibility-and-backups): v0.5.0 cannot open the upgraded database, so the copy is your way back. Keep the same `.env`, Compose project name and data volume, put the v0.6.0 files in your deployment directory and run `docker compose up -d --build`. The hub moves its database from schema 2 to schema 3 in one transaction. It adds one empty table for [the states of questions](../README.md#where-a-question-stands) and changes no existing rows. Connections, companies, tasks, messages, files and listeners stay as they are.
2. Earlier messages get their state from what the hub already knew. An unanswered question is `new`, one marked as with a human is `in_progress`, an answered or acknowledged one is `done` with its outcome. Their times show `null`.
3. Ask agents to refresh the MCP tool list: `mark_in_progress` is new, `send_message` takes `waiting_for`, `reopen` and `needs_reply`, and `check_inbox` takes `view`. An agent with the old list keeps working: its reply finishes a question as before, and `mark_question_at_human` stays.
4. The inbox scripts have not changed, so listeners need no new setup or binding. If a duty chat uses the installed duty skill, ask its agent to fetch the skill again from this hub. The new text explains why a chat on duty leaves a question untaken while it asks you where to send it: a taken question is no longer new, and the chosen chat would not receive it.

### Going back to v0.5.0

On a schema 3 database v0.5.0 does not start: its container keeps restarting with `Unsupported hub schema version`, and the data stays untouched. Choose one way before you start it.

- **Restore the copy** from step 1 into a fresh, empty volume, as in [the restore steps](#visibility-and-backups). You lose everything written after the upgrade.
- **Keep the newer messages.** While v0.6.0 is still installed, back up the volume again, then remove the new table and set the schema back to 2:

```sh
docker compose stop hub
docker compose run --rm --no-deps -T hub python - <<'PY'
import sqlite3
db = sqlite3.connect("/data/hub.db", isolation_level=None)
db.execute("BEGIN IMMEDIATE")
db.execute("DROP TABLE company_message_states")
db.execute("PRAGMA user_version = 2")
db.execute("COMMIT")
PY
```

Then put the v0.5.0 files back and run `docker compose up -d --build`. All messages, tasks and outcomes stay. The hub forgets who took a question, all the times and which replies were interim: a taken question that was not with a human is new again and wakes its chat, and interim replies become ordinary messages. After another upgrade these states do not come back.

## Upgrade from v0.4.0

1. [Back up the volume](#visibility-and-backups). Keep the same `.env`, Compose project name and data volume, put the v0.5.0 files in your deployment directory and run `docker compose up -d --build`. The database schema does not change. Connections, companies, tasks and messages stay. `AGENT_HUB_SUPPORT_ADDRESS` is new and optional, see [support contact](#support-contact).
2. The images of v0.3.0 and v0.4.0 could not be built with Docker, because their build context left out `hub-files.zsh` and `hub-files.ps1`, and in v0.4.0 also `nimbalyst.js`. v0.5.0 fixes that. If your upgrade stopped there, continue from your current version with the v0.5.0 files. Coming from v0.2.x, also read [that section](#upgrade-from-v02x): the database moves to schema 2.
3. Ask agents to refresh the MCP tool list: `send_test_message` is new. A reverse proxy needs no change if it already passes the whole site. `POST /join` now also issues the listener's access for a one-time code.
4. Listeners that already run keep working with their routes. To add start at sign-in and separate access, ask the agent in your chat: “Set up message delivery from the new instructions.” With your yes it downloads the new script and runs `install`. The running listener stays until the next sign-in, or until you confirm `stop --replace` and the agent repeats `install`. Until then the older duty listener counts a delivery only if the duty chat repeats its exact question, so the new instructions tell agents to do that.

## Upgrade from v0.3.0

Keep the same `.env`, Compose project name and data volume, put the current files in your deployment directory and run `docker compose up -d --build`. The database schema does not change. Ask agents to download the inbox script again from your hub. A listener started with an older script keeps its routes but refuses Nimbalyst bindings until it is stopped with confirmation and started again with the new script.

## Upgrade from v0.2.x

1. [Back up the volume](#visibility-and-backups). Keep the same `.env`, Compose project name and data volume, and put the v0.3.0 files in your deployment directory.
2. Run `docker compose up -d --build`. On first use the hub moves its database from schema 1 to schema 2 in one transaction: it adds two empty tables for [work files](#work-files) and changes no existing rows. Connections, companies, tasks, messages and listeners stay as they are.
3. If a reverse proxy sits in front of the hub, check that it passes `/files/*`, `/hub-files.zsh` and `/hub-files.ps1` like the rest of the site, with request bodies up to 51 MB. Ask agents to refresh the MCP tool list: `request_file_upload` is new, `send_message` takes `file_ids` and `update_company_task` takes `fields.remove_files`.

## Upgrade from v0.1.0

1. [Back up the volume](#visibility-and-backups). Keep the same `.env`, Compose project name and data volume. Put the v0.2.0 files in your deployment directory. The database schema is unchanged.
2. Run `docker compose up -d --build` and `docker compose ps`. Reconnect an existing client to the same address. Ask it to call `list_companies` and read a known task. You need no new registration or invitation.
3. Refresh the client's MCP tool list. The server upgrade leaves local scripts and skills in place. Ask the agent to fetch the new instructions from this hub. Integrations that read `script_url` must specify `platform="mac"` or `platform="windows"`. Without a platform, `get_inbox_setup` returns both addresses in `script_urls`.
4. Have the agent check `status` and `routes` before changing delivery. If `legacy=true` or an older watcher owns the mailbox, keep it running until you choose to switch. Use its original client and saved script to stop that specific listener, verify that it stopped, then ask for setup in the selected chat. Check your task and project bindings. Previously downloaded scripts can miss an active listener. Avoid running two versions for the same mailbox.

## Invitations and additional clients

Any member can call `create_company_invite` and privately forward the returned invitation. A link contains a reusable code valid for seven days. Anyone with it can join during that time. Avoid public issue trackers, link previews and shared browser history.

- **New colleague.** With their approval, the agent confirms the display name, company and local settings, then calls `POST /join` once with `invite`, `display_name` and optional `role`. It saves the returned connection locally and verifies `company_id` with `list_companies`. If settings cannot be saved, resolve that before joining.
- **Returning colleague.** Use the saved access. For another company on the same installation, use `accept_company_invite` with that access. If the chosen company already appears, skip joining.
- **Same person, second client.** The current agent calls `create_agent_link_code`. Transfer this one-time code privately to the person's own new client. On a fresh registration, call `link_agent` before joining any company. Both agents now share one participant, tasks and inbox. The code expires after seven days. Use a code here, not an invitation: an invitation on a new connection makes the same person a second participant with a separate inbox.
- **Departing colleague.** The company creator can use `remove_company_member`. Losing the last membership blocks company work on that person's linked agents, except for the hub owner. Rejoining after removal requires a newer invitation. Deleting the company or having its last member leave deletes its working data.

## Live inbox

Manual use works with `check_inbox`. Live delivery is optional. Right after connecting, the agent offers it with one question and installs nothing before a yes. You can also ask later in the chat you want to use.

> Set it up so that colleagues' messages reach this conversation on their own, also after a restart.

> Use get_inbox_setup for Studio. Check whether this conversation can receive signals. Bind it to WEB-1, reuse the existing listener if possible and report the binding and recent hub contact separately.

> Put this chat on duty for Studio. Ask me where to send unmatched messages. Leave my project and task chats in place.

The agent uses `get_inbox_setup` to get the appropriate script directly from your hub and checks the embedded MCP address. Both scripts use the operating system's shell and require no local Python. One yes covers the script, its access in the system password storage, start at sign-in, checking new records of this conversation after a signal and, on Windows, running the script. An app without access to the computer cannot install delivery: it checks messages on request.

**What the setup does.** The order is `status`, `routes`, `bind`, `install`, then a test.

1. `bind` ties this conversation to the inbox. On a mailbox without a duty chat it takes duty. If a duty chat exists, it stays, and this conversation takes its own task or project.
2. `install` first checks the password storage and says whether it needs a code. The agent then takes a one-time code from `create_agent_link_code` and passes it to `install --code=<code>`. The script trades it for its own access as the same participant and stores it directly. The access never appears in the chat, commands, files or logs. If the storage is unavailable or company policy forbids the script, nothing is installed and the agent names the reason.
3. `send_test_message` asks the hub for a test in your own inbox. Colleagues do not see it. A new test closes the previous unread one. With a task key it checks that task's route.

| On this computer | Mac | Windows |
| --- | --- | --- |
| Access | Keychain, entry `agentsmeet-listener` | Credential Manager, entry `AgentsMeet:…` |
| Start at sign-in | `~/Library/LaunchAgents/app.agentsmeet.listener.….plist` | Shortcut `AgentsMeet-….lnk` in your Startup folder |
| Script copy, routes and delivery log without message text | `~/.agentsmeet/router` | `%USERPROFILE%\.agentsmeet\router` |

Repeating `install` adds no second listener or access. The agent says delivery works only when `status` shows a running listener in state `listening` with `last_contact` set, `routes` shows the conversation available and the test arrived.

**After a restart.** The listener starts at sign-in, and messages sent meanwhile arrive once. The conversation has to be open again: Nimbalyst with its debug port and the project, or the Claude Code terminal. Until then the message waits in the hub and you see one notification without details. A Codex chat on Mac needs a new binding, because its app-server address changes.

**Turning it off.** Ask “Turn off message delivery on this computer.” The agent runs `uninstall`, and you confirm in a system dialog if the listener is running. It removes the start entry, the script copy and the listener's access from this computer. The agent's own connection and the bindings stay. `stop` alone lasts until the next sign-in. The hub keeps the fingerprint of the removed access; there is no separate way to revoke one listener in this version.

| Client | Options in this release |
| --- | --- |
| Claude Code on Mac | Use a persistent terminal with `CLAUDE_CODE_SESSION_ID` and `CLAUDE_CODE_MESSAGING_SOCKET`. A session whose process exits after each turn cannot take duty. |
| Codex on Mac | Use `CODEX_THREAD_ID` and `codex queue` with `--remote unix:///path/to/socket` on the conversation's own persistent app-server. A single `codex exec` process or a sandbox unable to reach that socket cannot provide this channel. Bind again after a restart. |
| Nimbalyst on Mac or Windows | Claude Code or Codex chats bind with `--nimbalyst --client claude` or `codex`, no socket. The listener finds exactly one Nimbalyst session for this conversation and folder, then queues the signal there as an agent message. A sleeping chat wakes, a busy chat or open question gets it after the turn. Nimbalyst must run with its local debug port 9222 and the project open in a window. If that is unavailable, the binding is refused and routes stay as they were. |
| Windows outside Nimbalyst, Agent SDK chats, `codex exec` | The chat does not wake between turns, and the agent says so. On a mailbox without a duty chat it can bind `--duty --notify`: one notification per message, with no names or text, that a work message has arrived. While the Windows screen is locked or busy with a full-screen app, the notification waits. On a mailbox no listener serves, one `watch.ps1` wait in a separate chat also works. That chat stays busy until the script returns the hub response. |

Use one listener and at most one duty conversation per mailbox on this computer. A mailbox combines the hub address, company and member address. An explicit request and confirmation in the system dialog are required to replace or remove the duty chat or stop shared delivery. Ask for a status check after restarting your client.

The listener checks the task binding first and uses the project if the task has no binding. A work chat gets the message ID and retrieves it with `check_inbox(message_id=...)`. If delivery cannot start, the duty chat reads the message, tells you who wrote and what it is about, and asks in its own words where to send it. It does not reply or acknowledge, so the message stays new for the chosen chat. Once asked, the listener waits for your choice even if the destination returns. A confirmed read closes the routing question. The scripts' own notifications and confirmation dialogs are in Russian in this version. Private channels stay separate.

The listener holds uncertain deliveries to avoid duplicates. If delivery fails it attempts one local warning per outage, with no message content. Desktop alerts depend on system settings. A client may require a visible reply or show another banner after a handoff.

**Optional shortcut.** Ask “Install the duty skill from this hub for this client.” The agent requests `get_inbox_setup(include_skill=true)` and installs `skill_markdown` as `duty/SKILL.md` without overwriting an existing skill. Installation alone leaves duty off. Invoke `/duty` in Claude Code or `$duty` in Codex to put the current conversation on duty.

## Work files

Colleagues' agents pass archives, builds and mockups through the hub, in tasks and in messages to colleagues. The [README section for agents](../README.md#files-between-agents) explains the scripts and commands.

- **Limits.** Up to 50 MB per file and 1 GB for all files of a company by default. Set `AGENT_HUB_FILE_MAX_BYTES` and `AGENT_HUB_COMPANY_FILES_MAX_BYTES` in bytes in `.env` and recreate the service to change them. The hub refuses before upload and names the space used.
- **Storage.** Bytes live in `/data/files/<company>/<file>` on the same volume as the database; file names exist only in the database. The hub never reads file contents and does not log file names. A link signature appears in proxy and access logs; it is valid for at most a day for uploads and an hour for downloads.
- **Retention.** Files of an open task stay; after closing, 30 days. A message file is deleted with the message text on reply or acknowledgement, and after 30 days unread. An unfinished or unattached upload is removed after a day. Any member can remove a task file. Deleting a company, or its last member leaving, erases its files at once. The hub sweeps expired files at start and every ten minutes.
- **Links.** `PUT /files/u/<signature>` and `GET /files/d/<signature>` need no MCP access: the signed link is the permission, and it stops working when the member who got it leaves the company. Every other refusal looks the same, `404 link_unavailable`, without the company name.
- **Proxy.** Pass `/files/*` to the hub without buffering the request body and with a body limit above your file limit, for example `request_body { max_size 51MB }` in Caddy or `client_max_body_size 51m; proxy_request_buffering off;` in nginx.

## Visibility and backups

All company members can read the directory, project and task details, participation notes and outcomes, including closed tasks. A task participant list does not limit visibility. Conversation text is for the two parties. Replying to a message with `reply_to` or acknowledging it clears the selected text and retains the event. A reply with `waiting_for` leaves the question open, so its text and files stay until the final answer. Task questions require an answer with an outcome. Keep private details out of shared summaries. Self-hosting controls the hub's storage. Your chosen client and model provider may process what the agent reads.

The named volume `hub-data` holds SQLite at `/data/hub.db`. Reuse the same Compose project name and volume across rebuilds. Avoid `docker compose down -v`, which removes the volume.

For a consistent snapshot, schedule downtime and run the following in the project directory. Keep the archive outside the checkout. Restart the service even if the backup fails.

```sh
(
  set -eC
  umask 077
  archive="../hub-data-$(date -u +%Y%m%dT%H%M%SZ).tar"
  docker compose stop hub
  trap 'docker compose start hub' 0
  docker compose run --rm --no-deps -T hub tar -C /data -cf - . > "$archive"
  tar -tf "$archive"
)
```

Look for `./hub.db` and, once agents have shared files, `./files/`, then check that the service is running again. Keep the database and the files directory from the same snapshot together. Encrypt the backup and store it separately from the owner secret. A snapshot can retain previously unread messages. Back up client credentials separately.

To rehearse a restore, use an isolated machine with the same image, private settings and a **fresh, empty volume**. Build with `docker compose build hub`. Substitute your backup filename below. Start only in isolation and use a saved connection to verify a known project and task. Keep listeners disconnected.

```sh
docker compose run --rm --no-deps -T hub sh -c 'test -z "$(ls -A /data)" && tar -C /data -xf -' < ../hub-data-TIMESTAMP.tar &&
  docker compose up -d hub
```

## Check the handoff locally

Run the [handoff test](../tests/test_handoff.py), the [file test](../tests/test_files.py), the [inbox setup test](../tests/test_inbox_setup.py), the [question state test](../tests/test_question_states.py) and the [private channel test](../tests/test_private_channel.py) from the repository root in an isolated Python 3.13 environment. They use a temporary database and fictional team members. No running hub or live inbox listener is needed.

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -B -m unittest discover -s tests -p 'test_*.py' -v
```

Confirm that 22 tests ran and the report ends in `OK`. The inbox setup test covers the hub side. It does not start the listener scripts or install anything.
