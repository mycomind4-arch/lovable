"""GitHub tools. Reads are low risk; writes go through the permission policy.

There is no tool to delete a repository or branch, force push, or change
repository settings. See `app/github.py`.
"""

import json

from . import github
from .tools import tool

REPO = {"type": "string", "description": "owner/name, or a github.com URL."}


def _run(fn, *args, **kwargs) -> str:
    try:
        result = fn(*args, **kwargs)
    except github.GitHubError as exc:
        return f"ERROR: {github._scrub(str(exc))}"
    except (TypeError, ValueError) as exc:
        return f"ERROR: bad input: {exc}"
    return result if isinstance(result, str) else json.dumps(result, indent=2, default=str)


# ------------------------------------------------------------------ reads

@tool("github_whoami", "Which GitHub account the configured token belongs to.", {},
      risk="low", category="github")
def github_whoami(ctx=None) -> str:
    return _run(github.whoami)


@tool("github_list_repos", "List repositories for the token's account, or for a named user or org.",
      {"owner": {"type": "string"}, "limit": {"type": "integer"}}, risk="low", category="github")
def github_list_repos(owner: str = "", limit: int = 30, ctx=None) -> str:
    return _run(github.list_repos, owner, limit)


@tool("github_repo_info", "Describe one repository: default branch, language, size, open issues.",
      {"repo": REPO}, ["repo"], risk="low", category="github")
def github_repo_info(repo: str, ctx=None) -> str:
    return _run(github.repo_info, repo)


@tool("github_list_files", "List the files in a repository directory.",
      {"repo": REPO, "path": {"type": "string"}, "ref": {"type": "string", "description": "Branch, tag or sha."}},
      ["repo"], risk="low", category="github")
def github_list_files(repo: str, path: str = "", ref: str = "", ctx=None) -> str:
    return _run(github.list_tree, repo, path, ref)


@tool("github_read_file", "Read one text file from a repository.",
      {"repo": REPO, "path": {"type": "string"}, "ref": {"type": "string"}},
      ["repo", "path"], risk="low", category="github")
def github_read_file(repo: str, path: str, ref: str = "", ctx=None) -> str:
    try:
        return github.read_file(repo, path, ref)["content"]
    except github.GitHubError as exc:
        return f"ERROR: {github._scrub(str(exc))}"


@tool("github_search_code", "Search code on GitHub, optionally within one repository.",
      {"query": {"type": "string"}, "repo": REPO, "limit": {"type": "integer"}},
      ["query"], risk="low", category="github")
def github_search_code(query: str, repo: str = "", limit: int = 10, ctx=None) -> str:
    return _run(github.search_code, query, repo, limit)


@tool("github_list_branches", "List the branches of a repository.",
      {"repo": REPO, "limit": {"type": "integer"}}, ["repo"], risk="low", category="github")
def github_list_branches(repo: str, limit: int = 30, ctx=None) -> str:
    return _run(github.list_branches, repo, limit)


@tool("github_list_commits", "Recent commits, optionally on one branch or touching one path.",
      {"repo": REPO, "branch": {"type": "string"}, "path": {"type": "string"}, "limit": {"type": "integer"}},
      ["repo"], risk="low", category="github")
def github_list_commits(repo: str, branch: str = "", path: str = "", limit: int = 15, ctx=None) -> str:
    return _run(github.list_commits, repo, branch, path, limit)


@tool("github_list_issues", "List issues (not pull requests) by state and label.",
      {"repo": REPO, "state": {"type": "string", "enum": ["open", "closed", "all"]},
       "labels": {"type": "string", "description": "Comma separated."}, "limit": {"type": "integer"}},
      ["repo"], risk="low", category="github")
def github_list_issues(repo: str, state: str = "open", labels: str = "", limit: int = 20, ctx=None) -> str:
    return _run(github.list_issues, repo, state, labels, limit)


@tool("github_get_issue", "Read one issue or pull request thread, with its first comments.",
      {"repo": REPO, "number": {"type": "integer"}}, ["repo", "number"], risk="low", category="github")
def github_get_issue(repo: str, number: int, ctx=None) -> str:
    return _run(github.get_issue, repo, number)


@tool("github_list_pulls", "List pull requests by state.",
      {"repo": REPO, "state": {"type": "string", "enum": ["open", "closed", "all"]}, "limit": {"type": "integer"}},
      ["repo"], risk="low", category="github")
def github_list_pulls(repo: str, state: str = "open", limit: int = 20, ctx=None) -> str:
    return _run(github.list_pulls, repo, state, limit)


@tool("github_get_pull", "Read a pull request: description, mergeability and changed files.",
      {"repo": REPO, "number": {"type": "integer"}}, ["repo", "number"], risk="low", category="github")
def github_get_pull(repo: str, number: int, ctx=None) -> str:
    return _run(github.get_pull, repo, number)


@tool("github_pull_diff", "The unified diff of a pull request (truncated).",
      {"repo": REPO, "number": {"type": "integer"}}, ["repo", "number"], risk="low", category="github")
def github_pull_diff(repo: str, number: int, ctx=None) -> str:
    return _run(github.pull_diff, repo, number)


@tool("github_ci_status", "Recent GitHub Actions runs for a branch, with pass/fail conclusions.",
      {"repo": REPO, "ref": {"type": "string"}}, ["repo"], risk="low", category="github")
def github_ci_status(repo: str, ref: str = "", ctx=None) -> str:
    return _run(github.ci_status, repo, ref)


# ----------------------------------------------------------------- writes

@tool("github_create_issue", "Open an issue.",
      {"repo": REPO, "title": {"type": "string"}, "body": {"type": "string"},
       "labels": {"type": "array", "items": {"type": "string"}}},
      ["repo", "title"], risk="medium", category="github")
def github_create_issue(repo: str, title: str, body: str = "", labels: list | None = None, ctx=None) -> str:
    return _run(github.create_issue, repo, title, body, labels)


@tool("github_comment", "Comment on an issue or pull request.",
      {"repo": REPO, "number": {"type": "integer"}, "body": {"type": "string"}},
      ["repo", "number", "body"], risk="medium", category="github")
def github_comment(repo: str, number: int, body: str, ctx=None) -> str:
    return _run(github.comment, repo, number, body)


@tool("github_set_issue_state", "Close or reopen an issue or pull request.",
      {"repo": REPO, "number": {"type": "integer"}, "state": {"type": "string", "enum": ["open", "closed"]}},
      ["repo", "number", "state"], risk="medium", category="github")
def github_set_issue_state(repo: str, number: int, state: str, ctx=None) -> str:
    return _run(github.set_issue_state, repo, number, state)


@tool("github_create_branch", "Create a branch from another branch (default: the default branch).",
      {"repo": REPO, "branch": {"type": "string"}, "from_ref": {"type": "string"}},
      ["repo", "branch"], risk="medium", category="github")
def github_create_branch(repo: str, branch: str, from_ref: str = "", ctx=None) -> str:
    return _run(github.create_branch, repo, branch, from_ref)


@tool("github_commit_file",
      "Create or update one file with a commit on a branch. Refuses the default and protected branches: "
      "commit to a feature branch and open a pull request.",
      {"repo": REPO, "path": {"type": "string"}, "content": {"type": "string"},
       "message": {"type": "string"}, "branch": {"type": "string"}},
      ["repo", "path", "content", "message", "branch"], risk="medium", category="github")
def github_commit_file(repo: str, path: str, content: str, message: str, branch: str, ctx=None) -> str:
    return _run(github.put_file, repo, path, content, message, branch)


@tool("github_create_pull", "Open a pull request from a branch.",
      {"repo": REPO, "title": {"type": "string"}, "head": {"type": "string"}, "base": {"type": "string"},
       "body": {"type": "string"}, "draft": {"type": "boolean"}},
      ["repo", "title", "head"], risk="medium", category="github")
def github_create_pull(repo: str, title: str, head: str, base: str = "", body: str = "",
                       draft: bool = False, ctx=None) -> str:
    return _run(github.create_pull, repo, title, head, base, body, draft)


@tool("github_merge_pull",
      "Merge a pull request into its base branch. High risk: it changes the default branch, so it asks "
      "for approval unless a permission rule allows it.",
      {"repo": REPO, "number": {"type": "integer"}, "method": {"type": "string", "enum": ["merge", "squash", "rebase"]}},
      ["repo", "number"], risk="high", category="github")
def github_merge_pull(repo: str, number: int, method: str = "squash", ctx=None) -> str:
    return _run(github.merge_pull, repo, number, method)
