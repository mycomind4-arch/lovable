# Local Superagent

A personal AI agent you run yourself. Same shape as Base44's Superagent: a chat surface over an
agent loop with a real tool registry, persistent memory, records, sub-agents and scheduled
workflows, all on your machine, in one Python package.

- **21 tools** the model can actually call: files, shell, web, memory, records, skills, workflows, delegation
- **Streaming** answers and a live tool trace in the browser
- **Persistent** conversations, memory and records in SQLite
- **Scheduled work**: cron workflows wake the same agent with no one watching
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
| Files | `read_file` `write_file` `list_files` `grep` |
| Machine | `run_shell` `current_time` |
| Web | `web_search` `fetch_url` |
| Memory | `save_memory` `search_memory` |
| Records | `entity_create` `entity_list` `entity_get` `entity_update` `entity_delete` |
| Skills | `list_skills` `use_skill` |
| Workflows | `create_workflow` `list_workflows` `delete_workflow` |
| Delegation | `delegate` (a sub-agent with the same tools, capped by `MAX_DEPTH`) |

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
python tests/smoke.py        # 25 checks: loop, tools, history, memory, workflows, UI
python tests/provider_test.py # real provider path, incl. streamed tool-call deltas
```

Both run against throwaway databases and never touch your conversations. `provider_test.py` stands
up a fake OpenAI-compatible server, so it needs no key.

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
