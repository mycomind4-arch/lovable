# Capabilities

What this agent can actually do, and where it stands against the four products
people compare it to. "Implemented" means there is code, a tool, and a test that
exercises it. "Partial" means the capability exists with a real limit named in
the row. "Not implemented" is not a to-do list dressed up as a feature.

## The tool surface

118 tools, each with a declared risk level, registered exactly once.

| Category | Tools |
| --- | --- |
| files | `read_file` `write_file` `append_file` `edit_file` `apply_patch` `list_files` `find_files` `grep` |
| machine | `bash` `run_shell` `shell_output` `shell_list` `shell_kill` `python` `current_time` |
| browser | `browser_navigate` `browser_view` `browser_click` `browser_type` `browser_press_key` `browser_scroll` `browser_console_exec` `browser_screenshot` `browser_close` |
| web | `web_search` `fetch_url` `http_request` |
| research | `research` |
| memory | `save_memory` `search_memory` `update_memory` `forget_memory` |
| knowledge | `kb_add` `kb_add_file` `kb_search` `kb_list` `kb_delete` |
| records | `entity_create` `entity_list` `entity_get` `entity_update` `entity_delete` `describe_entity` |
| checkpoints | `snapshot` `rewind` `list_snapshots` `snapshot_diff` |
| documents | `create_document` |
| app builder | `scaffold_app` `dev_server` `build_app` `preview_app` `git_publish` `deploy_app` |
| delegation | `delegate` `task` |
| workflows | `create_workflow` `list_workflows` `delete_workflow` |
| schedule | `schedule_task` `list_schedules` `schedule_history` `pause_schedule` `resume_schedule` `update_schedule` `delete_schedule` `run_schedule_now` |
| jobs | `start_job` `job_status` `job_result` `list_jobs` `cancel_job` `read_inbox` |
| github | `github_whoami` `github_list_repos` `github_repo_info` `github_list_files` `github_read_file` `github_search_code` `github_list_branches` `github_list_commits` `github_list_issues` `github_get_issue` `github_list_pulls` `github_get_pull` `github_pull_diff` `github_ci_status` `github_create_issue` `github_comment` `github_set_issue_state` `github_create_branch` `github_commit_file` `github_create_pull` `github_merge_pull` |
| devtools | `detect_project` `run_tests` `build_project` `lint_project` `launch_app` `running_apps` `app_logs` `stop_app` |
| permissions | `check_permission` `list_permissions` `set_permission` `remove_permission` |
| plan | `update_plan` `read_plan` |
| messaging | `notify_user` `ask_user` |
| publish | `publish_site` |
| media | `generate_image` `read_media` |
| skills | `list_skills` `use_skill` |
| system | `sandbox_status` `system_status` `audit_log` |

Anything an MCP server exposes is mounted as `mcp__<server>__<tool>`.

## Autonomy

| Capability | Status |
| --- | --- |
| Memory that persists across conversations, with upsert, pins, relevance recall and episode digests | Implemented |
| Background agent jobs: start, poll, cancel, queue, recover after a restart | Implemented |
| GitHub inspection and maintenance: repos, files, issues, PRs, diffs, CI, branch + PR workflow | Implemented. No delete, force push, settings or secrets tools exist |
| Detect, build, test and launch a local project, with parsed test results and a verified launch | Implemented. Test parsing covers pytest, unittest, jest, vitest, cargo, go |
| Scheduled tasks: cron, interval, one-time, timezones, retries, overlap guard, history | Implemented |
| Persistent permission policy: allow, ask, deny, scopes, always-on safety floor | Implemented. A guard against mistakes, not a security boundary without bubblewrap |
| Tasks that survive the server being down | Partial: a missed one-time task runs if less than 24 hours late; otherwise it is reported |
| Distributed workers or a job queue across machines | Not implemented: one process |

## Against Kimi (K2 / Kimi CLI)

| Capability | Status |
| --- | --- |
| Paged file reads with negative offsets | Implemented |
| Ripgrep-style search: glob, ignore case, three output modes, context lines | Implemented |
| Precise edits that refuse ambiguous matches, plus `replace_all` | Implemented |
| Unified-diff patching across several files | Implemented (`apply_patch`) |
| Background shell tasks with polling and kill | Implemented |
| Typed sub-agents with per-type tool allowlists (`explore`, `coder`, `plan`) | Implemented |
| Vision: read a local image and ask about it | Implemented |
| `AGENTS.md` project instructions loaded every turn | Implemented |
| Slash commands (`/init`, `/compact`, `/mode`, `/rewind`, `/cost`) | Implemented |
| Checkpoint and rewind | Implemented |
| 200k-token context handling | Partial: the window is `MAX_HISTORY` messages plus a `/compact` summary, not a native long context |
| IDE/ACP integration | Not implemented |

## Against Manus

| Capability | Status |
| --- | --- |
| Plan, browse, execute loop with a live todo list | Implemented |
| Real browser it drives, with refs and screenshots | Implemented |
| Sandboxed computer | Partial: bubblewrap gives a read-only root with a writable workspace when installed; otherwise the shell is unconfined and says so |
| Wide parallel research with citations | Implemented |
| Documents: Word, slides, spreadsheets, PDF, HTML | Implemented |
| Knowledge base with retrieval | Implemented (BM25, not embeddings) |
| Scheduled tasks that wake the same agent | Implemented |
| Shareable replay of a run | Partial: full transcript, tool trace, audit log and spend per conversation, but no video replay |
| Cloud VM per session | Not implemented: this runs on your machine |

## Against Lovable

| Capability | Status |
| --- | --- |
| Prompt to a real project on disk | Implemented (`scaffold_app`) |
| Live preview | Implemented (`dev_server`, `preview_app`) |
| Build and fix loop | Implemented (`build_app`) |
| GitHub sync | Implemented (`git_publish`, one-way push) |
| Publish to a host | Implemented (Netlify zip deploy; Vercel via CLI) |
| Version history and rollback | Implemented (workspace checkpoints, `rewind`) |
| Visual point-and-edit UI | Not implemented |
| Hosted database and auth for the generated app | Not implemented: generated apps are plain files |

## Against Bolt

| Capability | Status |
| --- | --- |
| Multi-model routing per conversation | Implemented (OpenAI-compatible, Anthropic, Gemini) |
| File tree, editor, terminal, preview in one UI | Implemented |
| Project import and export | Partial: any directory in the workspace is a project; `git_publish` exports it |
| Prompt enhancement | Not implemented |
| In-browser runtime (WebContainer) | Not implemented: the server runs node and python for real |
| Deploy to Netlify/Vercel | Implemented |

## Admin and advanced

| Capability | Status |
| --- | --- |
| API keys with roles (`viewer`, `admin`, `owner`) | Implemented |
| Host-header allowlist, rate limiting, audit log | Implemented |
| Token and cost accounting per model | Implemented |
| Risk-class tool gating, three operating modes | Implemented |
| Workspace checkpoints before every mutating turn | Implemented |
| Metrics endpoint, backup and restore, database vacuum | Implemented |
| Multi-tenant accounts | Not implemented: one owner per install, many keys |
| Horizontal scaling | Not implemented: SQLite, one process, in-process scheduler |
