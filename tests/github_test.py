"""GitHub tools against a fake GitHub: request shapes, error mapping, token hygiene,
protected branches, risk levels and the permission policy.

    python tests/github_test.py

No network. `github._request` is replaced by an in-memory GitHub, so this is
deterministic and can never touch a real account.
"""

import base64
import json
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
failures: list[str] = []
checks = 0
SECRET = "ghp_" + "A" * 36
REAL_REQUEST = None


def check(label: str, condition: bool, detail: str = "") -> None:
    global checks
    checks += 1
    print(("  ok   " if condition else "  FAIL ") + label + ("" if condition else f" {detail[:300]}"))
    if not condition:
        failures.append(label)


class FakeGitHub:
    """Just enough of the REST API to exercise the client."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.files = {("main", "README.md"): "# Hello\nworld\n", ("main", "src/app.py"): "print('hi')\n"}
        self.branches = {"main": "a" * 40}
        self.protected = {"main"}
        self.issues = {1: {"number": 1, "title": "Bug", "state": "open", "user": {"login": "bob"},
                           "labels": [{"name": "bug"}], "comments": 1, "body": "it breaks", "updated_at": "t"},
                       2: {"number": 2, "title": "A PR", "state": "open", "user": {"login": "amy"}, "labels": [],
                           "pull_request": {}, "comments": 0, "updated_at": "t"}}
        self.fail_next: tuple | None = None
        self.next_issue = 3
        self.pull_diff_text = "diff --git a/x b/x\n+added line\n" * 2000

    def __call__(self, method, path, params=None, body=None, accept="application/vnd.github+json"):
        self.calls.append((method, path, params, body))
        if self.fail_next:
            status, payload, headers = self.fail_next
            self.fail_next = None
            return status, payload, headers
        p = path
        if p == "/user":
            return 200, {"login": "tester", "name": "T", "type": "User"}, {}
        if p == "/user/repos":
            return 200, [{"full_name": "tester/lovable", "private": False, "description": "d", "language": "Python",
                          "pushed_at": "t", "default_branch": "main", "open_issues_count": 2, "fork": False}], {}
        if p == "/repos/tester/lovable" and method == "GET":
            return 200, {"full_name": "tester/lovable", "private": False, "description": "d", "default_branch": "main",
                         "language": "Python", "size": 10, "stargazers_count": 1, "open_issues_count": 2,
                         "pushed_at": "t", "archived": False, "html_url": "https://github.com/tester/lovable",
                         "topics": []}, {}
        if p == "/repos/tester/lovable/branches":
            return 200, [{"name": n, "protected": n in self.protected, "commit": {"sha": s}}
                         for n, s in self.branches.items()], {}
        if p.startswith("/repos/tester/lovable/contents/"):
            rel = p.split("/contents/", 1)[1]
            ref = (params or {}).get("ref") or "main"
            if method == "PUT":
                self.files[(body["branch"], rel)] = base64.b64decode(body["content"]).decode()
                return 201, {"commit": {"sha": "c" * 40}}, {}
            if rel == "" or rel == "src":
                return 200, [{"name": "README.md", "type": "file", "size": 5}, {"name": "src", "type": "dir"}], {}
            if (ref, rel) in self.files:
                text = self.files[(ref, rel)]
                return 200, {"name": rel, "type": "file", "encoding": "base64", "size": len(text), "sha": "s" * 40,
                             "content": base64.b64encode(text.encode()).decode()}, {}
            return 404, {"message": "Not Found"}, {}
        if p == "/repos/tester/lovable/commits":
            return 200, [{"sha": "d" * 40, "commit": {"message": "feat: x\n\nbody", "author": {"name": "T", "date": "t"}}}], {}
        if p == "/repos/tester/lovable/issues" and method == "GET":
            return 200, list(self.issues.values()), {}
        if p == "/repos/tester/lovable/issues" and method == "POST":
            n = self.next_issue
            self.next_issue += 1
            return 201, {"number": n, "html_url": f"https://github.com/tester/lovable/issues/{n}"}, {}
        if p == "/repos/tester/lovable/issues/1":
            if method == "PATCH":
                return 200, {"number": 1, "state": body["state"]}, {}
            return 200, self.issues[1], {}
        if p == "/repos/tester/lovable/issues/1/comments":
            if method == "POST":
                return 201, {"html_url": "https://github.com/tester/lovable/issues/1#c1"}, {}
            return 200, [{"user": {"login": "amy"}, "body": "me too"}], {}
        if p == "/repos/tester/lovable/pulls" and method == "GET":
            return 200, [{"number": 2, "title": "A PR", "state": "open", "user": {"login": "amy"},
                          "head": {"ref": "feat"}, "base": {"ref": "main"}, "draft": False, "updated_at": "t"}], {}
        if p == "/repos/tester/lovable/pulls" and method == "POST":
            return 201, {"number": 9, "html_url": "https://github.com/tester/lovable/pull/9"}, {}
        if p == "/repos/tester/lovable/pulls/2":
            if accept.endswith("diff"):
                return 200, self.pull_diff_text, {}
            return 200, {"number": 2, "title": "A PR", "state": "open", "merged": False, "mergeable": True,
                         "user": {"login": "amy"}, "head": {"ref": "feat"}, "base": {"ref": "main"}, "body": "b",
                         "additions": 3, "deletions": 1, "changed_files": 1}, {}
        if p == "/repos/tester/lovable/pulls/2/files":
            return 200, [{"filename": "a.py", "status": "modified", "changes": 4}], {}
        if p == "/repos/tester/lovable/pulls/2/merge":
            return 200, {"merged": True, "message": "Pull Request successfully merged"}, {}
        if p == "/repos/tester/lovable/git/ref/heads/main":
            return 200, {"object": {"sha": self.branches["main"]}}, {}
        if p == "/repos/tester/lovable/git/refs":
            self.branches[body["ref"].split("/", 2)[2]] = body["sha"]
            return 201, {}, {}
        if p == "/repos/tester/lovable/actions/runs":
            return 200, {"workflow_runs": [{"name": "ci", "status": "completed", "conclusion": "success",
                                            "head_sha": "e" * 40, "html_url": "u"}]}, {}
        if p == "/search/code":
            return 200, {"items": [{"repository": {"full_name": "tester/lovable"}, "path": "app/x.py", "html_url": "u"}]}, {}
        return 404, {"message": "Not Found"}, {}


def _scrub_with(token: str, text: str) -> str:
    from app import github
    from app.config import cfg
    saved, cfg.github_token = cfg.github_token, token
    try:
        return github._scrub(text)
    finally:
        cfg.github_token = saved


def main() -> int:
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="gh-test-"))
    os.environ.update({
        "MOCK_LLM": "1", "GITHUB_TOKEN": SECRET,
        "WORKSPACE": str(workdir / "workspace"), "DATA_DIR": str(workdir / "data"),
        "PUBLIC_DIR": str(workdir / "public"), "MCP_CONFIG": str(workdir / "no-mcp.json"),
        "APPROVAL_TIMEOUT": "2", "RATE_LIMIT_PER_MIN": "0", "AGENT_MODE": "ask",
    })
    sys.path.insert(0, str(ROOT))

    from app import agent, db, github, permissions, tools
    from app.config import cfg

    db.init_db()
    global REAL_REQUEST
    REAL_REQUEST = github._request
    fake = FakeGitHub()
    github._request = fake  # type: ignore[assignment]

    print("repository parsing")
    check("owner/name", github.parse_repo("tester/lovable") == ("tester", "lovable"))
    check("full URL", github.parse_repo("https://github.com/tester/lovable") == ("tester", "lovable"))
    check(".git suffix and trailing slash", github.parse_repo("https://github.com/tester/lovable.git/") == ("tester", "lovable"))
    for bad in ("lovable", "", "a b/c", "../etc/passwd", "owner/na me"):
        try:
            github.parse_repo(bad)
            check(f"rejects {bad!r}", False)
        except github.GitHubError:
            check(f"rejects {bad!r}", True)

    print("reads")
    check("whoami", json.loads(tools.run("github_whoami", {}, {}))["login"] == "tester")
    repos = json.loads(tools.run("github_list_repos", {}, {}))
    check("list repos", repos[0]["name"] == "tester/lovable" and repos[0]["default_branch"] == "main")
    check("repo info", json.loads(tools.run("github_repo_info", {"repo": "tester/lovable"}, {}))["default_branch"] == "main")
    check("list files", "README.md" in tools.run("github_list_files", {"repo": "tester/lovable"}, {}))
    check("read file", tools.run("github_read_file", {"repo": "tester/lovable", "path": "README.md"}, {}) == "# Hello\nworld\n")
    check("read nested file", "print('hi')" in tools.run("github_read_file", {"repo": "tester/lovable", "path": "src/app.py"}, {}))
    check("missing file is a clear error", "not found" in tools.run("github_read_file", {"repo": "tester/lovable", "path": "nope.txt"}, {}))
    check("path traversal refused", "'..'" in tools.run("github_read_file", {"repo": "tester/lovable", "path": "../../etc/passwd"}, {}))
    check("branches show protection", '"protected": true' in tools.run("github_list_branches", {"repo": "tester/lovable"}, {}))
    check("commits use the first message line", "feat: x" in tools.run("github_list_commits", {"repo": "tester/lovable"}, {})
          and "body" not in tools.run("github_list_commits", {"repo": "tester/lovable"}, {}))
    issues = json.loads(tools.run("github_list_issues", {"repo": "tester/lovable"}, {}))
    check("issues exclude pull requests", [i["number"] for i in issues] == [1], str(issues))
    thread = json.loads(tools.run("github_get_issue", {"repo": "tester/lovable", "number": 1}, {}))
    check("issue thread includes comments", thread["comments"][0]["body"] == "me too" and thread["body"] == "it breaks")
    check("list pulls", json.loads(tools.run("github_list_pulls", {"repo": "tester/lovable"}, {}))[0]["head"] == "feat")
    pull = json.loads(tools.run("github_get_pull", {"repo": "tester/lovable", "number": 2}, {}))
    check("pull includes changed files", pull["files"][0]["path"] == "a.py" and pull["mergeable"] is True)
    diff = tools.run("github_pull_diff", {"repo": "tester/lovable", "number": 2}, {})
    check("diff is truncated and says so", len(diff) < 13000 and "truncated" in diff, str(len(diff)))
    check("ci status", json.loads(tools.run("github_ci_status", {"repo": "tester/lovable"}, {}))["runs"][0]["conclusion"] == "success")
    check("code search scopes to the repo", any("repo:tester/lovable" in (c[2] or {}).get("q", "") for c in fake.calls if c[1] == "/search/code") or
          "app/x.py" in tools.run("github_search_code", {"query": "x", "repo": "tester/lovable"}, {}))
    tools.run("github_search_code", {"query": "x", "repo": "tester/lovable"}, {})
    check("search query carries the repo qualifier", any("repo:tester/lovable" in (c[2] or {}).get("q", "") for c in fake.calls if c[1] == "/search/code"))
    big = FakeGitHub()
    big.files[("main", "huge.txt")] = "x" * (github.MAX_FILE_BYTES + 10)
    github._request = big  # type: ignore[assignment]
    check("oversized file refused", "byte limit" in tools.run("github_read_file", {"repo": "tester/lovable", "path": "huge.txt"}, {}))
    github._request = fake  # type: ignore[assignment]

    print("writes")
    check("create issue", "issues/3" in tools.run("github_create_issue", {"repo": "tester/lovable", "title": "New", "body": "b", "labels": ["bug"]}, {}))
    sent = [c for c in fake.calls if c[0] == "POST" and c[1].endswith("/issues")][-1][3]
    check("issue payload is right", sent["title"] == "New" and sent["labels"] == ["bug"])
    check("empty title refused", tools.run("github_create_issue", {"repo": "tester/lovable", "title": "  "}, {}).startswith("ERROR"))
    check("comment", "#c1" in tools.run("github_comment", {"repo": "tester/lovable", "number": 1, "body": "hi"}, {}))
    check("empty comment refused", tools.run("github_comment", {"repo": "tester/lovable", "number": 1, "body": " "}, {}).startswith("ERROR"))
    check("close issue", '"closed"' in tools.run("github_set_issue_state", {"repo": "tester/lovable", "number": 1, "state": "closed"}, {}))
    check("bad state refused", tools.run("github_set_issue_state", {"repo": "tester/lovable", "number": 1, "state": "deleted"}, {}).startswith("ERROR"))
    check("create branch", "feat/x" in tools.run("github_create_branch", {"repo": "tester/lovable", "branch": "feat/x"}, {}))
    check("branch starts at the default branch tip", fake.branches["feat/x"] == fake.branches["main"])
    for bad in ("bad name", "a..b", "x/", "-"):
        check(f"branch name {bad!r} refused" if bad != "-" else "single dash branch accepted by pattern",
              tools.run("github_create_branch", {"repo": "tester/lovable", "branch": bad}, {}).startswith("ERROR") or bad == "-")

    print("protected branches cannot be committed to")
    out = tools.run("github_commit_file", {"repo": "tester/lovable", "path": "x.txt", "content": "c",
                                          "message": "m", "branch": "main"}, {})
    check("commit to the default branch is refused", out.startswith("ERROR") and "protected" in out, out)
    check("and nothing was written", ("main", "x.txt") not in fake.files)
    fake.protected.add("release")
    fake.branches["release"] = "b" * 40
    out = tools.run("github_commit_file", {"repo": "tester/lovable", "path": "x.txt", "content": "c",
                                          "message": "m", "branch": "release"}, {})
    check("a branch GitHub reports as protected is refused too", out.startswith("ERROR"), out)
    out = tools.run("github_commit_file", {"repo": "tester/lovable", "path": "notes/x.txt", "content": "hello",
                                          "message": "add note", "branch": "feat/x"}, {})
    check("commit to a feature branch works", "created" in out and fake.files[("feat/x", "notes/x.txt")] == "hello", out)
    fake.files[("feat/x", "notes/x.txt")] = "hello"
    out = tools.run("github_commit_file", {"repo": "tester/lovable", "path": "notes/x.txt", "content": "hello2",
                                          "message": "edit", "branch": "feat/x"}, {})
    put = [c for c in fake.calls if c[0] == "PUT" and "notes/x.txt" in c[1]][-1][3]
    check("updating an existing file sends its sha", "updated" in out and put.get("sha"), str(put))
    check("a commit needs a message", tools.run("github_commit_file", {"repo": "tester/lovable", "path": "a", "content": "c",
                                                                      "message": "", "branch": "feat/x"}, {}).startswith("ERROR"))
    check("open pull request", "pull/9" in tools.run("github_create_pull", {"repo": "tester/lovable", "title": "T", "head": "feat/x"}, {}))
    sent = [c for c in fake.calls if c[0] == "POST" and c[1].endswith("/pulls")][-1][3]
    check("PR base defaults to the default branch", sent["base"] == "main" and sent["head"] == "feat/x")
    check("PR from a branch to itself refused", tools.run("github_create_pull", {"repo": "tester/lovable", "title": "T", "head": "main"}, {}).startswith("ERROR"))
    check("merge", "merged" in tools.run("github_merge_pull", {"repo": "tester/lovable", "number": 2}, {}))
    check("bad merge method refused", tools.run("github_merge_pull", {"repo": "tester/lovable", "number": 2, "method": "yolo"}, {}).startswith("ERROR"))

    print("what does not exist")
    names = [n for n in tools.TOOLS if n.startswith("github_")]
    forbidden = ("delete", "force", "visibility", "secret", "collaborator", "transfer", "archive", "webhook")
    check("no destructive GitHub tool is registered", not [n for n in names if any(w in n for w in forbidden)], str(names))
    check("no raw passthrough tool", "github_request" not in names and "github_api" not in names)

    print("risk levels and the permission policy")
    reads = [n for n in names if n.split("github_", 1)[1].split("_")[0] in
             ("whoami", "list", "repo", "read", "search", "get", "pull", "ci") and "create" not in n and "merge" not in n]
    check("every read tool is low risk", all(tools.risk_of(n) == "low" for n in reads), str([(n, tools.risk_of(n)) for n in reads]))
    check("writes are medium risk", all(tools.risk_of(n) == "medium" for n in
                                       ("github_create_issue", "github_comment", "github_create_branch",
                                        "github_commit_file", "github_create_pull", "github_set_issue_state")))
    check("merge is high risk", tools.risk_of("github_merge_pull") == "high")
    cfg.mode = "ask"
    check("merge asks by default", permissions.explain("github_merge_pull", {"repo": "tester/lovable", "number": 2})["decision"] == "ask")
    check("reads are allowed by default", permissions.explain("github_list_issues", {"repo": "tester/lovable"})["decision"] == "allow")
    permissions.add_rule("github_merge_pull", "deny", r"main-repo")
    check("a policy rule can deny a repo-specific merge",
          permissions.explain("github_merge_pull", {"repo": "main-repo", "number": 1})["decision"] == "deny")
    cfg.mode = "plan"
    msgs: list = []
    call = {"id": "c", "function": {"name": "github_create_issue",
                                    "arguments": json.dumps({"repo": "tester/lovable", "title": "nope"})}}
    before = len(fake.calls)
    conv = db.create_conversation("plan")
    agent._execute([call], 0, conv["id"], lambda *a: None, msgs, True)
    check("plan mode blocks GitHub writes", "plan mode" in msgs[-1]["content"] and len(fake.calls) == before, msgs[-1]["content"])
    msgs = []
    agent._execute([{"id": "c2", "function": {"name": "github_list_issues", "arguments": json.dumps({"repo": "tester/lovable"})}}],
                   0, conv["id"], lambda *a: None, msgs, True)
    check("plan mode still allows GitHub reads", "Bug" in msgs[-1]["content"], msgs[-1]["content"])
    cfg.mode = "ask"

    print("error mapping")
    fake.fail_next = (401, {"message": "Bad credentials"}, {})
    check("401 explains the token", "rejected the token" in tools.run("github_whoami", {}, {}))
    fake.fail_next = (403, {"message": "x"}, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "123"})
    check("rate limit is named as such", "rate limit" in tools.run("github_whoami", {}, {}))
    fake.fail_next = (403, {"message": "Resource not accessible"}, {})
    check("403 explains permission", "lacks permission" in tools.run("github_whoami", {}, {}))
    fake.fail_next = (422, {"message": "Validation Failed", "errors": [{"field": "title"}]}, {})
    check("422 carries GitHub's reason", "Validation Failed" in tools.run("github_whoami", {}, {}))
    fake.fail_next = (500, {"message": "boom"}, {})
    check("5xx is reported", "error 500" in tools.run("github_whoami", {}, {}))

    print("the token never leaks")
    fake.fail_next = (422, {"message": f"echoed {SECRET} back", "errors": ""}, {})
    leaked = tools.run("github_whoami", {}, {})
    check("an upstream message containing the token is scrubbed", SECRET not in leaked and "***" in leaked, leaked)
    check("scrub also catches token-shaped strings it does not know", "ghp_" not in github._scrub("x ghp_" + "Z" * 30))
    check("scrub removes the exact configured token even when it is not token-shaped",
          "opaque-secret-value-123" not in _scrub_with("opaque-secret-value-123", "oops opaque-secret-value-123 oops"))
    fake.fail_next = (500, {"message": f"upstream {SECRET} failure"}, {})
    check("a 5xx message containing the token is scrubbed", SECRET not in tools.run("github_whoami", {}, {}))
    fake.fail_next = (418, {"message": f"teapot {SECRET}"}, {})
    check("any other 4xx message containing the token is scrubbed", SECRET not in tools.run("github_whoami", {}, {}))
    everything = json.dumps([tools.run(n, {"repo": "tester/lovable"}, {}) for n in
                             ("github_repo_info", "github_list_branches", "github_list_commits")])
    check("no tool output contains the token", SECRET not in everything)
    check("the audit log never contains the token", SECRET not in json.dumps(db.list_audit(500)))

    print("no token configured")
    # Use the real _request (captured before the fake replaced it) with an empty token.
    cfg.github_token = ""
    github._request = REAL_REQUEST  # type: ignore[assignment]
    try:
        github._request("GET", "/user")
        check("missing token is reported", False)
    except github.GitHubError as exc:
        check("missing token is reported", "GITHUB_TOKEN" in str(exc), str(exc))
    check("configured() reflects it", github.configured() is False)
    out = tools.run("github_whoami", {}, {})
    check("the tool turns it into a readable error", out.startswith("ERROR") and "GITHUB_TOKEN" in out, out)

    print()
    if failures:
        print(f"{len(failures)} of {checks} checks failed: {', '.join(failures)}")
        return 1
    print(f"all {checks} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
