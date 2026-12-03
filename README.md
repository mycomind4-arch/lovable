# Local Superagent

A personal AI agent you run yourself. Same shape as Base44's Superagent: a chat surface over an
agent loop with a real tool registry, persistent memory, records, sub-agents and scheduled
workflows, all on your machine, in one Python package.

- **47 tools** the model can actually call: paged file reads, precise edits, ripgrep-style search, shell
  with background tasks, a persistent Python runner, web, a real browser it drives, memory, records,
  skills, workflows, plans, typed sub-agents, publishing, images
- **Streaming** answers and a live tool trace in the browser
- **Persistent** conversations, memory and records in SQLite
- **Scheduled work**: cron workflows wake the same agent with no one watching
- **Telegram channel**: message it from your phone over long polling, no public URL or tunnel
- **Approval gates**: risky tools wait for your OK, and unattended runs refuse them
- **Inbound hooks**: `POST /api/hooks/<slug>` lets another system wake the agent
- **Typed records**: JSON schemas per kind, validated on write
- **Model router**: choose the model per conversation
- **MCP servers**: mount any Model Context Protocol server's tools
- **Browser automation**: Chromium via Playwright, driven by ref numbers, with screenshots
- **Persistent Python**: one session, variables survive between calls
- **Plan and messages**: a todo checklist per conversation, plus `notify_user` and blocking `ask_user`
- **Any provider**: OpenAI, OpenRouter, Groq, vLLM, LM Studio or Ollama, anything OpenAI-compatible
- **Runs with no key at all** in mock mode, so you can test the whole loop offline

## Quickstart

```bash
git clone https://github.com/mycomind4-arch/lovable.git && cd lovable
cp .env.example .env          # add OPENAI_API_KEY
./run.sh                      # creates .venv, installs deps, serves http://127.0.0.1:8000
```

Or by hand:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python -m app
```

Open <http://127.0.0.1:8000>.

No API key yet? It still boots. The pill in the header reads **mock model** and a scripted model
drives the loop so you can watch tools, streaming and persistence work before you spend anything.

## Run it fully offline with Ollama

```bash
ollama pull llama3.1          # or qwen2.5, mistral, whatever tool-calling model you have
```

```ini
OPENAI_BASE_URL=http://localhost:11434/v1
OPENAI_API_KEY=ollama
MODEL=llama3.1
```

Nothing leaves the machine. Tool-calling quality depends on the model: `qwen2.5` and `llama3.1`
are the reliable small ones.

## Tools

| Group | Tools |
| --- | --- |
| Files | `read_file` (paged) `write_file` `edit_file` (`replace_all`) `append_file` `list_files` `find_files` (paged, newest first) `grep` (ripgrep-style modes) |
| Machine | `run_shell` `bash` (cwd, background) `shell_output` `shell_list` `shell_kill` `python` `current_time` |
| Web | `web_search` `fetch_url` `browser_navigate` `browser_view` `browser_click` `browser_type` `browser_press_key` `browser_scroll` `browser_console_exec` `browser_screenshot` `browser_close` |
| Memory | `save_memory` `search_memory` |
| Records | `entity_create` `entity_list` `entity_get` `entity_update` `entity_delete` `describe_entity` |
| Skills | `list_skills` `use_skill` |
| Workflows | `create_workflow` `list_workflows` `delete_workflow` |
| Delegation | `delegate` (any sub-agent) `task` (typed: `explore`, `coder`, `plan`) |
| Plan | `update_plan` `read_plan` |
| Messaging | `notify_user` `ask_user` |
| Publish | `publish_site` |
| Media | `generate_image` `read_media` (vision) |

Every tool returns a string and never raises: failures come back as `ERROR: ...` so the model can
recover instead of the run dying. All file and shell work is confined to `workspace/`.

`web_search` uses Tavily or Brave if you set a key, and falls back to DuckDuckGo's HTML endpoint.
That fallback gets rate limited sometimes; a key makes it dependable.

## How it works

```
static/index.html ──POST /api/chat──▶ FastAPI (app/server.py)
                                        │  thread per turn, SSE back to the browser
                                        ▼
                                   agent.py  system prompt + history + tool schemas
                                        │
                              ┌─────────┴─────────┐
                              ▼                   ▼
                        llm.py (OpenAI-      tools.py (21 tools,
                        compatible,          registry decorator)
                        streaming or not)
                              │                   │
                              └──── tool_calls ───┘
                                        ▼
                              db.py (SQLite) + workspace/ (files)
                                        ▲
                              scheduler.py (cron workflows)
```

One turn: append the user message, rebuild provider messages from the database, call the model,
execute any tool calls, append their results, loop. The loop stops when the model answers without
tool calls or `MAX_STEPS` is hit. The database, not the in-memory list, is the source of truth for
a persisted conversation, so a crash mid-turn cannot corrupt the history.

```
app/
  config.py     env-driven settings, tiny .env loader
  db.py         SQLite schema and queries
  llm.py        provider client, streamed tool-call assembly, mock model
  tools.py      the tool registry
  agent.py      system prompt, history, the loop, sub-agents
  scheduler.py  APScheduler cron jobs that run the agent
  server.py     FastAPI routes and the SSE chat stream
  skills/*.md   skills, loaded on demand with use_skill
  approvals.py  human-in-the-loop gate for risky tools
  telegram.py   Telegram channel (Bot API long polling)
  hooks.py      inbound webhooks that start a run
  routes_extra.py  routes for approvals, hooks and model choice
  entities.py   typed schemas and validation
  models.py     per-conversation model choice
  mcp.py        MCP client, stdio and HTTP
  schemas/*.json  record schemas
static/index.html   the whole UI, one file, no build step
tests/            smoke test + provider test
workspace/        where the agent reads and writes (gitignored)
data/agent.db     conversations, memory, records (gitignored)
```

## Configuration

Everything lives in `.env` (see `.env.example`).

| Variable | Default | Meaning |
| --- | --- | --- |
| `OPENAI_API_KEY` | empty | Provider key. Empty switches on mock mode. |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | Any OpenAI-compatible base URL. |
| `MODEL` | `gpt-4o-mini` | Model name passed to the provider. |
| `STREAM` | `true` | Set `false` for providers without streamed tool calls. |
| `MOCK_LLM` | `false` | Force the scripted model. |
| `AGENT_NAME` / `OWNER_NAME` | Superagent / empty | Used in the prompt and the UI. |
| `PERSONA` | empty | Extra standing instructions for every turn. |
| `MAX_STEPS` / `MAX_DEPTH` / `MAX_HISTORY` | 12 / 2 / 60 | Loop guard, sub-agent depth, messages replayed. |
| `SHELL_ENABLED` | `true` | Set `false` to remove `run_shell` from the registry. |
| `TAVILY_API_KEY` / `BRAVE_API_KEY` | empty | Better web search. |
| `MODEL_OPTIONS` | `MODEL` | Models offered per conversation. |
| `MCP_CONFIG` | `mcp.json` | MCP server config file. |
| `PUBLIC_DIR` | `public` | Where `publish_site` puts sites. |
| `IMAGE_MODEL` | `gpt-image-1` | Model used by `generate_image`. |
| `HOST` / `PORT` | 127.0.0.1 / 8000 | Bind address. Keep it on localhost. |

## Adding a tool

```python
@tool("send_email", "Send an email to one recipient.",
      {"to": {"type": "string"}, "body": {"type": "string"}}, ["to", "body"])
def send_email(to: str, body: str, ctx=None) -> str:
    ...
    return "sent"
```

Drop it in `app/tools.py`. The schema, the dispatch and the UI trace all follow from the decorator.

## Adding a skill

Create `app/skills/my-skill.md` with a title line and instructions. It appears in the prompt index
and the model loads the full text with `use_skill` only when it needs it. That keeps the system
prompt small while giving the agent procedures.

## Tests

```bash
python tests/e2e.py           # 32 checks, one walk through every route and capability
python tests/smoke.py         # 35 checks: loop, tools, history, memory, workflows, approvals, hooks, UI
python tests/tools_test.py    # 20 checks: edits, python session, plan, messaging, publish, images
python tests/browser_test.py  # real Chromium against a local page: click, type, JS, screenshot
python tests/kimi_test.py     # 22 checks: paged reads, ripgrep modes, background bash, sub-agent allowlist, vision
python tests/provider_test.py # real provider path, incl. streamed tool-call deltas
python tests/telegram_test.py # Telegram channel against a fake Bot API
python tests/mcp_test.py      # MCP client against a local stdio server
```

Both run against throwaway databases and never touch your conversations. `provider_test.py` stands
up a fake OpenAI-compatible server, so it needs no key.

## Records with schemas

`app/schemas/*.json` gives a kind fields, types and allowed values, and writes are validated:

```json
{
  "description": "A sales lead.",
  "fields": {
    "name": { "type": "string", "required": true },
    "stage": { "type": "string", "enum": ["new", "contacted", "qualified", "won", "lost"] },
    "value": { "type": "number" }
  }
}
```

A kind with no schema file stays free-form, so ad-hoc records keep working. `describe_entity`
tells the model what a kind expects, which is how it gets the fields right the first time.

## Model router

`MODEL_OPTIONS` lists the models this agent may use (comma separated, same endpoint). Each
conversation remembers its own choice, set from the picker in the header or:

```bash
curl -X POST localhost:8000/api/conversations/<id>/model \
  -H 'Content-Type: application/json' -d '{"model":"gpt-4o"}'
```

One conversation can run on a cheap model while another runs on a strong one.

## MCP servers

Any Model Context Protocol server becomes part of the registry:

```bash
cp mcp.example.json mcp.json
```

```json
{
  "servers": {
    "filesystem": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "./workspace"] },
    "remote": { "url": "https://example.com/mcp", "headers": { "Authorization": "Bearer TOKEN" } }
  }
}
```

Tools register as `mcp__<server>__<tool>` with the server's own input schema. A server that fails
to start is reported under `mcp.errors` in `/api/health` instead of blocking startup, and
`"disabled": true` skips one.

## Browser

The agent drives a real Chromium through Playwright, in its own thread so a tool call never
blocks the chat:

```text
browser_navigate("https://news.ycombinator.com")
browser_view()                      # text plus numbered interactive elements
browser_click("3")                  # by ref, CSS selector, or visible text
browser_type("#search", "python", submit=True)
browser_console_exec("document.title")
browser_screenshot("shots/hn.png")
```

`browser_view` tags every visible link, button and field with a ref number, which is what keeps
the model from guessing selectors. Chromium downloads once:
`python -m playwright install chromium`. Without it the tools return a clear error and everything
else keeps working.

## Python and plans

`python` runs code in a persistent session, so imports and variables survive between calls. Use
`print()` to see values; tracebacks come back as tool output.

`update_plan` stores a numbered checklist per conversation and it is injected into the system
prompt on every turn, the way Manus keeps `todo.md`. `notify_user` sends a short progress note
without blocking. `ask_user` asks a question and blocks until the answer arrives, which is
different from an approval: it returns text to the model, not a yes or no.

## Long jobs and images

`bash` takes `cwd`, `timeout` and `run_in_background`. A background call returns a task id
immediately and the agent polls `shell_output` while it keeps working, then `shell_kill` if it
needs stopping. `shell_list` shows what is still running.

`task` is the typed version of delegation. `explore` gets read-only tools and reports with file
references, `coder` gets the edit and execution tools, `plan` investigates and returns a numbered
plan. A sub-agent is refused any tool outside its allowlist, at the tool-call boundary, so the
restriction holds even if the model tries.

`read_media` sends an image from the workspace to the model as multimodal input, so the agent can
look at a screenshot it just took with `browser_screenshot` and answer questions about it.

## Publishing

`publish_site("dist", "report")` copies a workspace directory into `public/report/` and serves it
at `http://127.0.0.1:8000/p/report/`, so the agent can hand you a link to the thing it built.

## Ways it wakes

| Trigger | How | Human needed |
| --- | --- | --- |
| Chat | web UI over SSE | yes |
| Telegram | Bot API long polling | yes, from the chat |
| Cron | APScheduler, `create_workflow` | no |
| Inbound hook | `POST /api/hooks/<slug>` | no |
| Sub-agent | `delegate` inside a turn | no |

## Telegram

1. Message @BotFather, send `/newbot`, copy the token.
2. Put it in `.env` as `TELEGRAM_BOT_TOKEN` and restart.
3. Message the bot. Each chat gets its own conversation; `/start` explains what it can do.

Long polling means no public URL, no tunnel and no webhook registration. Each message is handled
on a worker thread, so the poller keeps receiving while the agent works and you can approve a tool
from the same chat with `/approve <id>` or `/deny <id>`.

## Approvals

`REQUIRE_APPROVAL` lists the tools that need a human's permission (default `run_shell`, `bash`
and `entity_delete`). The agent blocks, the UI renders an Approve/Deny card, and the decision is
recorded in the `approvals` table. When nobody is watching, meaning a scheduled run, a webhook or a
sub-agent, the tool is refused immediately with a message telling the model it needs a human. An
unattended run can never quietly do something destructive. `APPROVAL_TIMEOUT` defaults to 300s.

## Inbound hooks

```bash
curl -X POST localhost:8000/api/hooks -H 'Content-Type: application/json' \
  -d '{"slug":"deploy","prompt_template":"A deploy finished: {{body}}. Summarise the risk.","secret":"s3cret"}'

curl -X POST localhost:8000/api/hooks/deploy -H 'X-Hook-Secret: s3cret' \
  -H 'Content-Type: application/json' -d '{"status":"failed","service":"api"}'
```

`{{body}}` is replaced with the JSON payload, a new conversation is created and the agent's reply
comes back in the response body. Point GitHub, Stripe, your CI or a cron on another machine at it.

## Security

- Binds to `127.0.0.1` by default. Do not expose it to the internet as-is: there is no auth layer.
- `run_shell` is real shell access inside `workspace/`. Set `SHELL_ENABLED=false` if you do not want
  the agent touching a shell. File paths are resolved and rejected if they escape the workspace.
- The agent reads whatever you point it at. Treat web pages and file contents as untrusted data,
  not instructions, and review any scheduled workflow before enabling it.
- `.env` is gitignored. Never commit a provider key.

## Pushing this to GitHub

```bash
git init -b main && git add -A && git commit -m "Local Superagent"
git remote add origin git@github.com:<you>/lovable.git
git push -u origin main
```

The repo already ignores `.env`, `data/` and the contents of `workspace/`.
