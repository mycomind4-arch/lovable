"""GitHub client: inspect and maintain repositories through the REST API.

Everything goes through `_request`, the single place that touches the network
and the token, which is what makes this testable against a fake and keeps the
token out of every message the model can see.

Deliberately absent: deleting repositories or branches, force pushes, changing
repository visibility or settings, and managing collaborators or secrets. Those
are not "gated", they do not exist, so no prompt or policy mistake can reach
them.
"""

import base64
import re

import requests

from .config import cfg

API = "https://api.github.com"
TIMEOUT = 30
MAX_FILE_BYTES = 200_000
_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


class GitHubError(Exception):
    pass


def configured() -> bool:
    return bool(cfg.github_token)


def _scrub(text: str) -> str:
    """Never let the token reach a model, a log or the audit trail."""
    token = cfg.github_token
    if token and token in text:
        text = text.replace(token, "***")
    return re.sub(r"(ghp_|gho_|ghu_|ghs_|ghr_|github_pat_)[A-Za-z0-9_]{10,}", "***", text)


def _request(method: str, path: str, params: dict | None = None, body: dict | None = None,
             accept: str = "application/vnd.github+json") -> tuple[int, object, dict]:
    """The only function that talks to GitHub. Returns (status, parsed body, headers)."""
    if not cfg.github_token:
        raise GitHubError("GITHUB_TOKEN is not set, so GitHub tools are unavailable")
    headers = {"Authorization": f"Bearer {cfg.github_token}", "Accept": accept,
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "local-superagent"}
    try:
        resp = requests.request(method, API + path, headers=headers, params=params, json=body, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise GitHubError(_scrub(f"could not reach GitHub: {exc}")) from exc
    try:
        data = resp.json() if resp.content else {}
    except ValueError:
        data = resp.text
    return resp.status_code, data, dict(resp.headers)


def call(method: str, path: str, params: dict | None = None, body: dict | None = None,
         accept: str = "application/vnd.github+json") -> object:
    status, data, headers = _request(method, path, params, body, accept)
    if status == 401:
        raise GitHubError("GitHub rejected the token (401). It may be expired or revoked.")
    if status == 403 and headers.get("x-ratelimit-remaining") == "0":
        raise GitHubError("GitHub rate limit reached; try again after " + str(headers.get("x-ratelimit-reset", "a while")))
    if status == 403:
        raise GitHubError("GitHub refused this (403). The token lacks permission for it.")
    if status == 404:
        raise GitHubError("not found (404). Check the name, and that the token can see a private repository.")
    if status == 422:
        message = data.get("message", "") if isinstance(data, dict) else ""
        errors = data.get("errors") if isinstance(data, dict) else ""
        raise GitHubError(_scrub(f"GitHub could not process that (422): {message} {errors or ''}".strip()))
    if status >= 400:
        message = data.get("message") if isinstance(data, dict) else str(data)[:200]
        raise GitHubError(_scrub(f"GitHub error {status}: {message}"))
    return data


def parse_repo(repo: str) -> tuple[str, str]:
    """Accept 'owner/name' or a github.com URL; reject anything else."""
    text = (repo or "").strip()
    text = re.sub(r"^https?://github\.com/", "", text).strip("/")
    text = re.sub(r"\.git$", "", text).strip("/")
    parts = text.split("/")
    # "." and ".." match the character class but would rewrite the API path, so they are refused.
    valid = len(parts) >= 2 and all(_NAME.match(p) and p not in (".", "..") for p in parts[:2])
    if not valid:
        raise GitHubError(f"'{repo}' is not a repository. Use owner/name, for example octocat/hello-world")
    return parts[0], parts[1]


def _repo_path(repo: str) -> str:
    owner, name = parse_repo(repo)
    return f"/repos/{owner}/{name}"


def _clean_path(path: str) -> str:
    cleaned = (path or "").strip().lstrip("/")
    if ".." in cleaned.split("/"):
        raise GitHubError("a path may not contain '..'")
    return cleaned


# ------------------------------------------------------------------- reads

def whoami() -> dict:
    data = call("GET", "/user")
    return {"login": data.get("login"), "name": data.get("name"), "type": data.get("type")}  # type: ignore[union-attr]


def list_repos(owner: str = "", limit: int = 30) -> list[dict]:
    path = f"/users/{owner}/repos" if owner else "/user/repos"
    data = call("GET", path, {"per_page": min(max(limit, 1), 100), "sort": "pushed"})
    return [{"name": r["full_name"], "private": r["private"], "description": r.get("description") or "",
             "language": r.get("language"), "pushed_at": r.get("pushed_at"), "default_branch": r.get("default_branch"),
             "open_issues": r.get("open_issues_count"), "fork": r.get("fork")} for r in data]  # type: ignore[union-attr]


def repo_info(repo: str) -> dict:
    r = call("GET", _repo_path(repo))
    return {"name": r["full_name"], "private": r["private"], "description": r.get("description") or "",  # type: ignore[index]
            "default_branch": r["default_branch"], "language": r.get("language"), "size_kb": r.get("size"),
            "stars": r.get("stargazers_count"), "open_issues": r.get("open_issues_count"),
            "pushed_at": r.get("pushed_at"), "archived": r.get("archived"), "url": r.get("html_url"),
            "topics": r.get("topics", [])}


def list_tree(repo: str, path: str = "", ref: str = "") -> list[dict]:
    data = call("GET", f"{_repo_path(repo)}/contents/{_clean_path(path)}", {"ref": ref} if ref else None)
    if isinstance(data, dict):
        return [{"name": data["name"], "type": data["type"], "size": data.get("size")}]
    return [{"name": e["name"], "type": e["type"], "size": e.get("size")} for e in data]  # type: ignore[union-attr]


def read_file(repo: str, path: str, ref: str = "") -> dict:
    data = call("GET", f"{_repo_path(repo)}/contents/{_clean_path(path)}", {"ref": ref} if ref else None)
    if isinstance(data, list):
        raise GitHubError(f"{path} is a directory; use github_list_files")
    if data.get("encoding") != "base64":  # type: ignore[union-attr]
        raise GitHubError(f"{path} is too large or not a regular file")
    size = data.get("size", 0)  # type: ignore[union-attr]
    if size > MAX_FILE_BYTES:
        raise GitHubError(f"{path} is {size} bytes, over the {MAX_FILE_BYTES} byte limit")
    raw = base64.b64decode(data["content"])  # type: ignore[index]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GitHubError(f"{path} is a binary file") from exc
    return {"path": path, "sha": data["sha"], "size": size, "content": text}  # type: ignore[index]


def search_code(query: str, repo: str = "", limit: int = 10) -> list[dict]:
    q = query + (f" repo:{'/'.join(parse_repo(repo))}" if repo else "")
    data = call("GET", "/search/code", {"q": q, "per_page": min(max(limit, 1), 30)})
    return [{"repo": i["repository"]["full_name"], "path": i["path"], "url": i["html_url"]}
            for i in data.get("items", [])]  # type: ignore[union-attr]


def list_branches(repo: str, limit: int = 30) -> list[dict]:
    data = call("GET", f"{_repo_path(repo)}/branches", {"per_page": min(max(limit, 1), 100)})
    return [{"name": b["name"], "protected": b.get("protected"), "sha": b["commit"]["sha"][:10]} for b in data]  # type: ignore[union-attr]


def list_commits(repo: str, branch: str = "", path: str = "", limit: int = 15) -> list[dict]:
    params = {"per_page": min(max(limit, 1), 100)}
    if branch:
        params["sha"] = branch
    if path:
        params["path"] = _clean_path(path)
    data = call("GET", f"{_repo_path(repo)}/commits", params)
    return [{"sha": c["sha"][:10], "message": c["commit"]["message"].splitlines()[0][:120],
             "author": (c["commit"]["author"] or {}).get("name"), "date": (c["commit"]["author"] or {}).get("date")}
            for c in data]  # type: ignore[union-attr]


def list_issues(repo: str, state: str = "open", labels: str = "", limit: int = 20) -> list[dict]:
    params = {"state": state if state in ("open", "closed", "all") else "open",
              "per_page": min(max(limit, 1), 100)}
    if labels:
        params["labels"] = labels
    data = call("GET", f"{_repo_path(repo)}/issues", params)
    # The issues endpoint also returns pull requests; keep them apart.
    return [{"number": i["number"], "title": i["title"], "state": i["state"], "author": i["user"]["login"],
             "labels": [lb["name"] for lb in i.get("labels", [])], "comments": i.get("comments"),
             "updated_at": i.get("updated_at")} for i in data if "pull_request" not in i]  # type: ignore[union-attr]


def get_issue(repo: str, number: int) -> dict:
    i = call("GET", f"{_repo_path(repo)}/issues/{int(number)}")
    comments = call("GET", f"{_repo_path(repo)}/issues/{int(number)}/comments", {"per_page": 10})
    return {"number": i["number"], "title": i["title"], "state": i["state"], "author": i["user"]["login"],  # type: ignore[index]
            "labels": [lb["name"] for lb in i.get("labels", [])], "body": (i.get("body") or "")[:4000],
            "is_pull_request": "pull_request" in i,
            "comments": [{"author": c["user"]["login"], "body": (c.get("body") or "")[:800]} for c in comments]}  # type: ignore[union-attr]


def list_pulls(repo: str, state: str = "open", limit: int = 20) -> list[dict]:
    data = call("GET", f"{_repo_path(repo)}/pulls",
                {"state": state if state in ("open", "closed", "all") else "open", "per_page": min(max(limit, 1), 100)})
    return [{"number": p["number"], "title": p["title"], "state": p["state"], "author": p["user"]["login"],
             "head": p["head"]["ref"], "base": p["base"]["ref"], "draft": p.get("draft"),
             "updated_at": p.get("updated_at")} for p in data]  # type: ignore[union-attr]


def get_pull(repo: str, number: int) -> dict:
    p = call("GET", f"{_repo_path(repo)}/pulls/{int(number)}")
    files = call("GET", f"{_repo_path(repo)}/pulls/{int(number)}/files", {"per_page": 50})
    return {"number": p["number"], "title": p["title"], "state": p["state"], "merged": p.get("merged"),  # type: ignore[index]
            "mergeable": p.get("mergeable"), "author": p["user"]["login"], "head": p["head"]["ref"],
            "base": p["base"]["ref"], "body": (p.get("body") or "")[:3000], "additions": p.get("additions"),
            "deletions": p.get("deletions"), "changed_files": p.get("changed_files"),
            "files": [{"path": f["filename"], "status": f["status"], "changes": f["changes"]} for f in files]}  # type: ignore[union-attr]


def pull_diff(repo: str, number: int, max_chars: int = 12000) -> str:
    status, data, _ = _request("GET", f"{_repo_path(repo)}/pulls/{int(number)}",
                               accept="application/vnd.github.v3.diff")
    if status >= 400:
        raise GitHubError(f"could not fetch the diff (HTTP {status})")
    text = data if isinstance(data, str) else str(data)
    if len(text) <= max_chars:
        return text
    # tools.run() clips every result at 12000 characters, which would swallow a trailing
    # notice. Put the notice first so the model always knows it is looking at a partial diff.
    return f"(diff truncated: showing the first {max_chars} of {len(text)} characters)\n" + text[:max_chars - 100]


def ci_status(repo: str, ref: str = "") -> dict:
    ref = ref or repo_info(repo)["default_branch"]
    runs = call("GET", f"{_repo_path(repo)}/actions/runs", {"branch": ref, "per_page": 5})
    out = [{"name": r["name"], "status": r["status"], "conclusion": r.get("conclusion"),
            "sha": r["head_sha"][:10], "url": r["html_url"]} for r in runs.get("workflow_runs", [])]  # type: ignore[union-attr]
    return {"ref": ref, "runs": out}


# ------------------------------------------------------------------ writes

def create_issue(repo: str, title: str, body: str = "", labels: list[str] | None = None) -> dict:
    if not (title or "").strip():
        raise GitHubError("an issue needs a title")
    payload = {"title": title.strip()[:256], "body": body[:60000]}
    if labels:
        payload["labels"] = labels[:10]
    i = call("POST", f"{_repo_path(repo)}/issues", body=payload)
    return {"number": i["number"], "url": i["html_url"]}  # type: ignore[index]


def comment(repo: str, number: int, body: str) -> dict:
    if not (body or "").strip():
        raise GitHubError("a comment cannot be empty")
    c = call("POST", f"{_repo_path(repo)}/issues/{int(number)}/comments", body={"body": body[:60000]})
    return {"url": c["html_url"]}  # type: ignore[index]


def set_issue_state(repo: str, number: int, state: str) -> dict:
    if state not in ("open", "closed"):
        raise GitHubError("state must be open or closed")
    i = call("PATCH", f"{_repo_path(repo)}/issues/{int(number)}", body={"state": state})
    return {"number": i["number"], "state": i["state"]}  # type: ignore[index]


def create_branch(repo: str, branch: str, from_ref: str = "") -> dict:
    if not re.match(r"^[A-Za-z0-9._/-]+$", branch or "") or ".." in branch or branch.endswith("/"):
        raise GitHubError(f"'{branch}' is not a valid branch name")
    base = from_ref or repo_info(repo)["default_branch"]
    head = call("GET", f"{_repo_path(repo)}/git/ref/heads/{base}")
    sha = head["object"]["sha"]  # type: ignore[index]
    call("POST", f"{_repo_path(repo)}/git/refs", body={"ref": f"refs/heads/{branch}", "sha": sha})
    return {"branch": branch, "from": base, "sha": sha[:10]}


def protected_branches(repo: str) -> set[str]:
    """The default branch always counts as protected, plus any GitHub reports as protected."""
    info = repo_info(repo)
    names = {info["default_branch"], "main", "master"}
    try:
        names |= {b["name"] for b in list_branches(repo, 100) if b.get("protected")}
    except GitHubError:
        pass
    return names


def put_file(repo: str, path: str, content: str, message: str, branch: str,
             allow_protected: bool = False) -> dict:
    """Create or update one file with a commit. Refuses protected branches unless told otherwise."""
    if not (message or "").strip():
        raise GitHubError("a commit needs a message")
    if not (branch or "").strip():
        raise GitHubError("name a branch to commit to")
    if not allow_protected and branch in protected_branches(repo):
        raise GitHubError(f"'{branch}' is protected here. Commit to a new branch with github_create_branch "
                          "and open a pull request instead.")
    clean = _clean_path(path)
    sha = None
    try:
        existing = call("GET", f"{_repo_path(repo)}/contents/{clean}", {"ref": branch})
        if isinstance(existing, dict):
            sha = existing.get("sha")
    except GitHubError as exc:
        if "404" not in str(exc):
            raise
    payload = {"message": message[:500], "content": base64.b64encode(content.encode()).decode(), "branch": branch}
    if sha:
        payload["sha"] = sha
    r = call("PUT", f"{_repo_path(repo)}/contents/{clean}", body=payload)
    return {"path": path, "branch": branch, "commit": r["commit"]["sha"][:10],  # type: ignore[index]
            "action": "updated" if sha else "created"}


def create_pull(repo: str, title: str, head: str, base: str = "", body: str = "", draft: bool = False) -> dict:
    if not (title or "").strip():
        raise GitHubError("a pull request needs a title")
    base = base or repo_info(repo)["default_branch"]
    if head == base:
        raise GitHubError("head and base are the same branch")
    p = call("POST", f"{_repo_path(repo)}/pulls",
             body={"title": title[:256], "head": head, "base": base, "body": body[:60000], "draft": bool(draft)})
    return {"number": p["number"], "url": p["html_url"]}  # type: ignore[index]


def merge_pull(repo: str, number: int, method: str = "squash") -> dict:
    if method not in ("merge", "squash", "rebase"):
        raise GitHubError("method must be merge, squash or rebase")
    r = call("PUT", f"{_repo_path(repo)}/pulls/{int(number)}/merge", body={"merge_method": method})
    return {"merged": r.get("merged"), "message": r.get("message")}  # type: ignore[union-attr]
