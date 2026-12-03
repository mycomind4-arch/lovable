# Local Superagent

A personal AI agent you run yourself. A chat surface over an agent loop with a
real tool registry, persistent memory, checkpoints, records, knowledge base, app
building, scheduled work and an admin panel, all on your machine, in one Python
package.

- **118 tools** the model can actually call, each with a declared risk level
- **Three operating modes**: `auto`, `ask` (gate risky tools on a human), `plan` (read-only)
- **Checkpoints**: a workspace snapshot before every mutating turn, with `rewind`
- **Knowledge base** with BM25 retrieval, no embedding service required
- **Documents**: Word, PowerPoint, Excel, PDF and HTML from markdown
- **App builder**: scaffold, dev server, build, preview, GitHub push, deploy
- **Wide research**: parallel searches, pages read, one cited answer
- **Any model**: OpenAI, Anthropic, Gemini, OpenRouter, Groq, vLLM, LM Studio, Ollama
- **Admin**: API keys with roles, host allowlist, rate limits, audit log, spend, backup
- **Streaming** answers with a live tool trace in the browser
- **Runs with no key at all** in mock mode, so you can exercise the whole loop offline

See [docs/CAPABILITIES.md](docs/CAPABILITIES.md) for the full inventory and an
honest comparison against Kimi, Manus, Lovable and Bolt.

## Quickstart

```bash
git clone https://github.com/mycomind4-arch/lovable.git && cd lovable
cp .env.example .env          # add a key, or leave it blank for mock mode
./run.sh                      # creates .venv, installs deps, serves http://127.0.0.1:8000
```

Or by hand:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium     # once, for the browser tools
cp .env.example .env
python -m app
```

No API key yet? It still boots. The header pill reads **mock model** and a
scripted model drives the loop so you can watch tools, streaming, checkpoints and
persistence work before you spend anything.

### Fully offline with Ollama

```ini
OPENAI_BASE_URL=http://localhost:11434/v1
OPENAI_API_KEY=ollama
MODEL=llama3.1
```

## What changed in v2

Every defect from the audit is fixed, with a regression test in
`tests/v2_test.py` for each one.

| Defect | Fix |
| --- | --- |
| Long conversations kept the **oldest** 60 messages, so any chat past that point looped until it gave up | The window now keeps the newest messages, ordered by insertion `rowid` rather than a one-second timestamp |
| `bash` was missing from `REQUIRE_APPROVAL` in `.env.example`, so the quickstart left a shell ungated | Gating is by **risk class** as well as by name; `GATED_RISKS=high` covers shell, python, deletes, publishing and scheduling, including tools added later |
| The `python` tool ran arbitrary code with no approval | `python` is high risk and gated in `ask` mode, blocked in `plan` mode |
| Shell ran unconfined while the README claimed it was confined | `app/sandbox.py` runs commands under bubblewrap (read-only root, writable workspace) when installed, and reports `unconfined` honestly when it is not |
| Scheduled workflows blocked for the full approval timeout instead of refusing | The scheduler passes `interactive=False`; unattended runs are refused immediately |
| `use_skill` could read any `.md` file on the machine | The name is sanitised and the resolved path must stay inside the skills directory |
| Five tools were registered twice, so import order decided which ran | One registration per name, enforced by a test |
| Hook secrets were compared with `!=` | `hmac.compare_digest` |
| Deleting a conversation orphaned its plans, model choice, approvals and snapshots | Cascade delete across every table that references a conversation |
| The shared Python session could interleave two concurrent turns | A per-session lock |
| No retry on provider 429/5xx, no token or cost accounting | Retries with backoff; usage and cost recorded per call and shown in the UI |

## Discovery Lab

The Discovery Lab gives the agent a persistent, evidence-oriented research loop.
It can create long-running missions, record falsifiable hypotheses, log
experiments with supporting or contradictory outcomes, review a mission board,
and promote bounded findings into the local BM25 knowledge base.

- `discovery_create_mission` defines the question, success criteria and constraints.
- `discovery_record_hypothesis` requires a falsification test and records confidence.
- `discovery_record_experiment` records method, observed result, evidence and outcome.
- `discovery_board` retrieves the complete mission history.
- `discovery_promote_finding` preserves findings together with evidence and limitations.
- `discovery_update_mission` pauses, resumes, completes or archives a mission.
- `discovery_convene_review` runs three independent read-only reviewers: advocate, skeptic and experiment designer.
- `discovery_list_reviews` retrieves the saved peer-review reports.

The lab records work; it does not pretend that a proposed experiment has been
run. Keep claims, observations and interpretations distinct. External spending,
publishing, machine-wide changes and permission changes remain subject to the
existing approval system.

## How it works

```
static/ (chat, files, terminal, preview, timeline, knowledge, admin)
        │  POST /api/chat  (server-sent events)
        ▼
   server.py ── middleware: host allowlist, auth, rate limit, audit
        │
        ▼
   agent.py ── system prompt + AGENTS.md + history + tool schemas
        │            │
        │            ├── slash.py      /init /compact /mode /rewind /cost
        │            ├── approvals.py  risk-class gating, plan mode
        │            └── snapshots.py  checkpoint before the first mutation
        ▼
   llm.py (openai | anthropic | gemini, retries, usage)
        │
        └── tool_calls ──▶ tools.py registry ──▶ tools_kimi.py, tools_extra.py,
                                                 tools_v2.py, browser_tools.py, mcp.py
        ▼
   db.py (SQLite) + workspace/ (files) + data/snapshots/ (checkpoints)
```

One turn: append the user message, rebuild provider messages from the database,
call the model, execute tool calls, append results, loop. The loop stops when the
model answers without tool calls or `MAX_STEPS` is hit. The database, not an
in-memory list, is the source of truth, so a crash mid-turn cannot corrupt the
history.

```
app/
  config.py       env-driven settings, risk classes, modes
  db.py           SQLite: conversations, messages, memory, entities, snapshots,
                  knowledge, usage, audit, keys, settings
  llm.py          three provider protocols, retries, usage, mock model
  pricing.py      per-model cost table
  tools.py        the registry: risk levels, categories, dispatch
  tools_kimi.py   code work: paged reads, grep, patches, background shell
  tools_extra.py  python session, plan, messaging, publish, images
  tools_v2.py     checkpoints, knowledge, documents, research, app builder, system
  browser_tools.py Playwright, one dedicated thread
  agent.py        prompt, history window, loop, gating, checkpoints
  approvals.py    human-in-the-loop, risk based
  snapshots.py    workspace checkpoints and rewind
  knowledge.py    chunking and BM25 retrieval
  documents.py    docx, pptx, xlsx, pdf, html
  research.py     parallel search and synthesis
  appbuilder.py   scaffold, dev, build, preview, git, deploy
  sandbox.py      bubblewrap confinement
  security.py     keys, roles, host check, rate limit
  admin.py        overview, audit, usage, keys, settings, backup, metrics
  slash.py        slash commands
  scheduler.py    cron workflows
  telegram.py     Telegram channel (long polling)
  hooks.py        inbound webhooks
  mcp.py          MCP client, stdio and HTTP
  static/         the whole UI: three files, no build step
tests/            9 suites, ~240 checks
workspace/        where the agent reads and writes (gitignored)
data/agent.db     conversations, memory, records, spend (gitignored)
```

## Tools

Full list in [docs/CAPABILITIES.md](docs/CAPABILITIES.md). Every tool returns a
string and never raises: failures come back as `ERROR: ...` so the model can
recover instead of the run dying.

Adding a tool is one decorator:

```python
@tool("send_email", "Send an email to one recipient.",
      {"to": {"type": "string"}, "body": {"type": "string"}}, ["to", "body"],
      risk="high", category="messaging")
def send_email(to: str, body: str, ctx=None) -> str:
    ...
    return "sent"
```

The schema, the dispatch, the UI trace and the approval gate all follow from it.
Because gating is by risk class, a new high-risk tool is gated the moment it
exists.

## Modes and permissions

Three layers decide whether a tool call runs. They are checked in this order.

1. **The safety floor.** A short list of catastrophic patterns (recursive delete
   of `/` or home, piping a download into a shell, writing to a disk device,
   force-pushing `main`, shutting the machine down) is always refused. No rule,
   mode or approval can lift it.
2. **Your policy rules** (persistent, in the database). A rule is a tool name or
   glob, an optional regex over the call's arguments, an action (`allow`, `ask`
   or `deny`) and a scope (`global`, `interactive` or `unattended`). `deny`
   beats `ask` beats `allow`; within one action the most specific rule wins.
3. **The mode and risk class**, as before, when no rule matches.

| Mode | Behaviour |
| --- | --- |
| `auto` | Everything runs. Use it when you are watching. |
| `ask` (default) | High-risk tools wait for your approval in the chat. |
| `plan` | Every mutating tool is blocked, whatever the rules say. |

An empty policy behaves exactly as before. Rules are what let unattended work
happen safely: a nightly job is refused any gated tool by default, and an
`unattended` `allow` rule such as `bash` matching `^git (pull|status)` lets
exactly that through while the same command in chat still asks.

```bash
curl -X POST localhost:8000/api/permissions -H 'content-type: application/json' \
  -d '{"tool":"bash","match":"^npm (test|run build)","action":"allow","scope":"unattended"}'
curl -X POST localhost:8000/api/permissions/preset/developer   # sensible starting rules
curl -X POST localhost:8000/api/permissions/check -d '{"tool":"bash","args":{"command":"git push"}}'
```

The agent can read the policy and dry-run a call with `check_permission`, but
`set_permission` and `remove_permission` are high risk, so it can never loosen
its own limits in an unattended run.

Switch mode with `/mode`, the header pill, or `POST /api/admin/settings`.
`GATED_RISKS=high` is the safety net, `REQUIRE_APPROVAL` adds names, and
`APPROVAL_ALLOW` pre-approves names.

## Memory

Memory carries across conversations and is relevant rather than merely recent.

- `save_memory` upserts: restating a known fact updates it instead of piling up,
  and `replaces` corrects an outdated one. Memories have a kind, category,
  importance (1 to 5) and a pin.
- The system prompt carries pinned memories, standing instructions and the ones
  that match what you are asking now (BM25, no embedding service), not just the
  newest 40.
- Every finished multi-turn conversation leaves a one-line episode digest, so a
  new chat can `search_memory` for what was done before. Old episodes fade;
  facts, preferences and instructions never do.
- Existing databases are migrated in place.

## Background jobs

`start_job` runs a goal as its own unattended agent and returns at once; the
chat stays free. `job_status`, `job_result`, `list_jobs` and `cancel_job` follow
it, and a finished job leaves a note in the inbox (`read_inbox`, `/api/inbox`).
At most `JOBS_MAX_CONCURRENT` (3) run at once and the rest queue. Each has a
step budget (`JOBS_MAX_STEPS`). Cancel is cooperative: it lands at the next safe
point, never mid-write. A job that was running when the server died is marked
`interrupted`, not left looking alive. A job cannot start another job.

## GitHub

Twenty-one tools inspect and maintain repositories with `GITHUB_TOKEN`: list
repos, read files, search code, branches, commits, issues, pull requests, diffs
and CI status (all low risk); create issues, comment, branch, commit a file and
open a pull request (medium); merge (high). Commits to the default or any
protected branch are refused, so work goes through a branch and a pull request.
There is deliberately no tool to delete a repository or branch, force push,
change settings or touch secrets. The token is scrubbed from every error.

## Build, test and launch

`detect_project` reads the project's own files (node, python, rust, go, make)
and reports the exact build, test, lint and run commands. `run_tests` runs them
and returns counts and the names of failing tests for pytest, unittest, jest,
vitest, cargo and go; the exit code is the authority, and output it does not
recognise is reported as unparsed rather than guessed. `launch_app` starts an
app and waits until it really answers HTTP, reporting `running`, `exited` (with
the log), `timeout` or `port_in_use`; a failed launch is stopped, and stopping
kills child processes so the port is actually freed.

## Scheduled tasks

`schedule_task` runs work later with nobody present: `cron`, `interval` (every N
minutes) or `once`, each in an IANA timezone. A task still running when it is
due again is skipped, not stacked. Failed runs retry with backoff up to
`max_retries`. `pause_schedule`, `resume_schedule`, `update_schedule`,
`run_schedule_now` and `schedule_history` manage them, and a failure leaves an
inbox note. After a restart, interrupted runs are closed out and a one-time task
that came due while the server was down still runs (within 24 hours). Scheduled
runs are unattended, so the permission policy decides what they may do, and an
unattended run cannot create more schedules.

## Checkpoints

Before the first mutating tool in each turn, the workspace is zipped into
`data/snapshots/`. Then:

- `/rewind` or the Timeline panel restores the last checkpoint
- `snapshot(label=...)` and `rewind(id=...)` are also tools the agent can call
- `snapshot_diff(id)` shows what appeared and disappeared since then
- `SNAPSHOT_KEEP` caps how many are retained

This is what makes an autonomous agent safe to leave running: any turn can be
undone.

## Knowledge base

```bash
# from the UI, or:
curl -X POST localhost:8000/api/kb -H 'Content-Type: application/json' \
  -d '{"title":"Runbook","text":"Rollback is one command..."}'
curl 'localhost:8000/api/kb/search?q=rollback'
```

Documents are chunked with overlap and ranked by BM25, so retrieval works
offline with no embedding service. The agent uses `kb_search` before asking you
to repeat yourself.

## Documents

`create_document` writes real files: `.docx`, `.pptx`, `.xlsx`, `.pdf`, `.html`,
`.md`. Markdown `## ` headings become slides or sections. The optional libraries
are imported lazily, so a missing one produces an install hint, not a crash.

## App builder

```text
scaffold_app(name="demo", template="vite-react", title="Demo")
dev_server(project="demo")          # npm install, then a real dev server
build_app(project="demo")           # production build, errors surfaced
preview_app(project="demo")         # served at /p/demo/
git_publish(project="demo", repo="demo")   # needs GITHUB_TOKEN
deploy_app(project="demo", target="netlify")  # needs NETLIFY_TOKEN
```

Templates: `vite-react`, `next`, `fastapi`, `static`. Node has to be installed
for the JavaScript ones; the tool says so instead of pretending.

## Admin and security

- **API keys** with `viewer`, `admin`, `owner` roles: `POST /api/admin/keys`
  returns the key exactly once. Keys are stored as SHA-256 hashes.
- **Auth turns on** when `API_TOKEN` is set or `AUTH_REQUIRED=true`. Minting a key
  does not lock your browser out mid-session.
- **Host allowlist** blocks DNS-rebinding attempts against a local server.
- **Rate limiting** per actor, default 120 writes a minute.
- **Audit log** of every mutation, approval, file write, terminal command and key
  change, readable at `/api/admin/audit`.
- **Spend**: prompt and completion tokens plus cost per model, per conversation.
- **Backup**: `POST /api/admin/backup` zips the database, snapshots and workspace.

Admin routes: `/api/admin/overview`, `/audit`, `/usage`, `/keys`, `/settings`,
`/backup`, `/vacuum`, `/metrics`.

## Slash commands

```
/help /tools /cost /plan /files /status
/snapshot [label]  /rewind [id]
/mode auto|ask|plan   /model <name>
/init        write AGENTS.md from the workspace inventory
/compact     summarise older messages, keep the transcript intact
```

## Telegram, hooks and MCP

- **Telegram**: set `TELEGRAM_BOT_TOKEN`, message the bot. Long polling, no
  tunnel, each chat gets its own conversation, `/approve <id>` works from the
  phone.
- **Inbound hooks**: `POST /api/hooks/<slug>` with `X-Hook-Secret` starts a run
  and returns the reply. Point GitHub, Stripe or your CI at it.
- **MCP**: copy `mcp.example.json` to `mcp.json`. stdio and HTTP servers both
  work; tools appear as `mcp__<server>__<tool>`.

## Tests

```bash
python tests/v2_test.py          # 106 checks: the fixes plus the capability layer
python tests/smoke.py            # loop, tools, history, approvals, hooks, UI
python tests/e2e.py              # 32 checks: every public route
python tests/tools_test.py       # edits, python session, plan, publish
python tests/kimi_test.py        # paging, ripgrep, background bash, vision
python tests/permissions_test.py # 53 checks: rules, safety floor, scopes, enforcement
python tests/memory_test.py      # 48 checks: upsert, recall, migration, episodes
python tests/jobs_test.py        # 48 checks: queue, cap, cancel, recovery
python tests/github_test.py      # 76 checks: a fake GitHub, token hygiene
python tests/devtools_test.py    # 88 checks: real projects, real processes
python tests/schedules_test.py   # 111 checks: kinds, timezones, retries, recovery
python tests/provider_test.py    # streamed tool-call deltas against a fake provider
python tests/mcp_test.py         # MCP round trip against a fake server
python tests/telegram_test.py    # Telegram channel against a fake Bot API
python tests/browser_test.py     # real Chromium: click, type, JS, screenshot
```

All pass in mock mode with no credentials. None of them touch a real GitHub
account: `v2_test` forces an empty token, and `github_test` replaces the network
with an in-memory GitHub.

The GitHub Actions workflow lives in `ci/github-actions.yml`. Copy it to
`.github/workflows/ci.yml` once, or push with a token that has the `workflow`
scope: a token without that scope cannot create workflow files.

## Deployment

```bash
docker compose up --build
```

The image installs bubblewrap and Chromium. The compose file binds to
127.0.0.1:8000. If you expose it, set `API_TOKEN` first: without it, anyone who
can reach the port can use the agent's shell.

## Limits, stated plainly

- One process, SQLite, in-process scheduler. Not built to scale horizontally.
- Scheduled tasks and background jobs live in this process: they run only while
  the server is up. A one-time task missed by more than 24 hours is reported, not run.
- Permission rules match on a call's arguments with a regex. That is a guard
  against mistakes, not a security boundary against a determined attacker who can
  phrase a command a rule did not anticipate; real isolation needs bubblewrap.
- Test-output parsing covers pytest, unittest, jest, vitest, cargo and go.
  Anything else is reported as unparsed with its exit code.
- One owner per install. Many keys, but not many tenants.
- Shell confinement needs bubblewrap; without it the agent runs with your
  permissions and tells you so.
- The knowledge base is BM25, not embeddings. Good for finding passages, not for
  fuzzy semantic recall.
- Generated apps are files. There is no hosted database or auth layer for them.
- No visual point-and-edit UI, no in-browser runtime, no prompt enhancer.


## Capability Foundry

Capability Foundry turns a missing ability into a tracked engineering proposal.
The agent can describe a capability, stage its Python module and tests, and
inspect the resulting review package. Staged Python files are parsed with
`ast.parse` for syntax only. They are stored as inert text under
`DATA_DIR/capability_staging/<proposal-id>/`; they are never imported or run.

A staged proposal moves to `awaiting_owner_review`. It is **not installed**.
The owner must inspect the source and tests, run them in an appropriate isolated
environment, review permissions and dependencies, and manually integrate the
code. Capability Foundry deliberately has no self-approval, self-install or
generated-code execution tool.

- `capability_propose` records the problem, intended behavior and acceptance criteria.
- `capability_stage` stores source and optional tests with SHA-256 hashes and syntax-checks Python.
- `capability_list` and `capability_inspect` track and inspect proposals.


## Self-Evolution Engine

The Self-Evolution Engine creates an evidence-led improvement loop from observed
failures, friction, opportunities and user feedback. It records observations,
links them to bounded improvement proposals, defines measurable success and
falsification tests, and stores actual test outcomes and lessons.

It does not edit active code, change permissions, or deploy changes. Proposals
remain proposals until the owner reviews and implements them. A proposal is
marked successful only when a test outcome is explicitly recorded.

- `evolution_record_observation` captures concrete evidence and impact.
- `evolution_propose_improvement` links observations to a measurable change.
- `evolution_record_outcome` records the result of a real test.
- `evolution_dashboard` shows the backlog and learning history.
- `evolution_update_status` defers or resumes work.
