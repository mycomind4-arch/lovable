"""App builder: scaffold a project, run it, build it, preview it, publish it.

This is the Lovable/Bolt slice: describe an app, get a real project on disk, a
dev server, a build, a preview URL and a git repository. It shells out to npm
when the project needs it and says so plainly when node is missing.
"""

import json
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

import requests

from . import sandbox
from .config import cfg
from .tools import _safe_path

TEMPLATES = ("vite-react", "next", "fastapi", "static")

PACKAGE_JSON = {
    "name": "app",
    "private": True,
    "version": "0.1.0",
    "type": "module",
    "scripts": {"dev": "vite", "build": "vite build", "preview": "vite preview --host 0.0.0.0"},
    "dependencies": {"react": "^18.3.1", "react-dom": "^18.3.1"},
    "devDependencies": {"vite": "^5.4.0", "@vitejs/plugin-react": "^4.3.1"},
}

VITE_CONFIG = """import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: { host: '0.0.0.0', port: Number(process.env.PORT) || 5173 },
})
"""

APP_JSX = """import { useState } from 'react'
import './styles.css'

export default function App() {
  const [count, setCount] = useState(0)
  return (
    <main className="app">
      <h1>__TITLE__</h1>
      <p>Built by your local agent. Edit <code>src/App.jsx</code> to change it.</p>
      <button onClick={() => setCount(count + 1)}>Clicked {count} times</button>
    </main>
  )
}
"""

STYLES = """:root { color-scheme: light dark; }
* { box-sizing: border-box; }
body { margin: 0; font: 16px/1.6 system-ui, -apple-system, sans-serif; }
.app { max-width: 720px; margin: 12vh auto; padding: 0 24px; }
button { font: inherit; padding: 8px 16px; border-radius: 8px; border: 1px solid #888;
         background: transparent; cursor: pointer; }
code { background: rgba(127,127,127,.15); padding: 2px 5px; border-radius: 4px; }
"""

INDEX_HTML = """<!doctype html>
<html lang="en">
  <head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>__TITLE__</title></head>
  <body><div id="root"></div><script type="module" src="/src/main.jsx"></script></body>
</html>
"""

MAIN_JSX = """import React from 'react'
import { createRoot } from 'react-dom/client'
import App from './App.jsx'

createRoot(document.getElementById('root')).render(<React.StrictMode><App /></React.StrictMode>)
"""

NEXT_PAGE = """export default function Page() {
  return (
    <main style={{ maxWidth: 720, margin: '12vh auto', padding: '0 24px', fontFamily: 'system-ui' }}>
      <h1>__TITLE__</h1>
      <p>Edit <code>app/page.jsx</code> to change this page.</p>
    </main>
  )
}
"""

FASTAPI_MAIN = '''"""Minimal FastAPI app scaffolded by the agent."""

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI(title="__TITLE__")


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return "<h1>__TITLE__</h1><p>Edit main.py to change this page.</p>"


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}
'''


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def scaffold(name: str, template: str = "vite-react", title: str = "") -> str:
    template = (template or "vite-react").lower()
    if template not in TEMPLATES:
        return f"ERROR: unknown template '{template}'. Use one of {', '.join(TEMPLATES)}."
    safe = "".join(ch for ch in (name or "app").lower() if ch.isalnum() or ch in "-_") or "app"
    root = _safe_path(safe)
    if root.exists() and any(root.iterdir()):
        return f"ERROR: {safe} already exists and is not empty"
    heading = title or safe.replace("-", " ").title()

    if template in ("vite-react", "next"):
        package = dict(PACKAGE_JSON)
        package["name"] = safe
        if template == "next":
            package.update({
                "scripts": {"dev": "next dev", "build": "next build", "start": "next start"},
                "dependencies": {"next": "^14.2.5", "react": "^18.3.1", "react-dom": "^18.3.1"},
                "devDependencies": {},
            })
            _write(root / "app" / "layout.jsx",
                   "export const metadata = { title: '" + heading + "' }\n\n"
                   "export default function RootLayout({ children }) {\n"
                   "  return (<html lang='en'><body>{children}</body></html>)\n}\n")
            _write(root / "app" / "page.jsx", NEXT_PAGE.replace("__TITLE__", heading))
        else:
            _write(root / "index.html", INDEX_HTML.replace("__TITLE__", heading))
            _write(root / "src" / "main.jsx", MAIN_JSX)
            _write(root / "src" / "App.jsx", APP_JSX.replace("__TITLE__", heading))
            _write(root / "src" / "styles.css", STYLES)
            _write(root / "vite.config.js", VITE_CONFIG)
        _write(root / "package.json", json.dumps(package, indent=2) + "\n")
        _write(root / "README.md", f"# {heading}\n\nScaffolded with the `{template}` template.\n\n"
                                   "```bash\nnpm install\nnpm run dev\n```\n")
        return (f"scaffolded {safe}/ from {template}. Next: dev_server(project='{safe}') to run it, "
                f"or build_app(project='{safe}') to produce a static build.")

    if template == "fastapi":
        _write(root / "main.py", FASTAPI_MAIN.replace("__TITLE__", heading))
        _write(root / "requirements.txt", "fastapi>=0.110\nuvicorn[standard]>=0.27\n")
        _write(root / "README.md", f"# {heading}\n\n```bash\npip install -r requirements.txt\n"
                                   "uvicorn main:app --reload\n```\n")
        return f"scaffolded {safe}/ from fastapi. Run it with dev_server(project='{safe}')."

    _write(root / "index.html", INDEX_HTML.replace("__TITLE__", heading).replace(
        '<script type="module" src="/src/main.jsx"></script>', ""))
    _write(root / "styles.css", STYLES)
    _write(root / "README.md", f"# {heading}\n\nStatic site.\n")
    return f"scaffolded {safe}/ as a static site. publish_site(path='{safe}', slug='{safe}') serves it."


def _project(path: str) -> Path:
    root = _safe_path(path)
    if not root.is_dir():
        raise ValueError(f"no such project directory: {path}")
    return root


def _has(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def dev(project: str, port: int = 5173, install: bool = True) -> str:
    root = _project(project)
    if not (root / "package.json").is_file() and not (root / "main.py").is_file():
        return f"ERROR: {project} does not look like a project (no package.json or main.py)"
    if not _has("npm"):
        return ("ERROR: npm is not installed on this machine, so a dev server cannot start. "
                "Install Node.js, or publish a static build with publish_site instead.")
    if install and (root / "package.json").is_file() and not (root / "node_modules").is_dir():
        proc, confined, error = sandbox.run("npm install --no-audit --no-fund", str(root), 600)
        if proc is None or proc.returncode != 0:
            detail = error or (proc.stdout or "")[-800:] or (proc.stderr or "")[-800:]
            return f"ERROR: npm install failed: {detail}"

    if (root / "main.py").is_file() and not (root / "package.json").is_file():
        command = f"python3 -m uvicorn main:app --host 0.0.0.0 --port {port}"
    else:
        command = f"PORT={port} npm run dev -- --port {port} --host 0.0.0.0"
    from .tools_kimi import _register_task
    task_id = _register_task(command, root, f"dev server on :{port}")
    time.sleep(1.5)
    return (f"started dev server for {project} as task {task_id} on http://127.0.0.1:{port}/ . "
            f"Poll it with shell_output(task_id='{task_id}').")


def build(project: str) -> str:
    root = _project(project)
    if not _has("npm"):
        return "ERROR: npm is not installed, so there is nothing to build. Static sites need no build."
    if not (root / "package.json").is_file():
        return f"ERROR: {project} has no package.json"
    if not (root / "node_modules").is_dir():
        install, _, error = sandbox.run("npm install --no-audit --no-fund", str(root), 600)
        if install is None or install.returncode != 0:
            return f"ERROR: npm install failed: {error or (install.stdout or '')[-600:]}"
    proc, confined, error = sandbox.run("npm run build", str(root), 900)
    if proc is None:
        return error
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    dist = root / "dist"
    if not dist.is_dir():
        dist = root / ".next"
    if proc.returncode != 0:
        return f"ERROR: build failed (exit {proc.returncode}):\n{out[-2000:]}"
    size = sum(f.stat().st_size for f in dist.rglob("*") if f.is_file()) if dist.is_dir() else 0
    return f"built {project} into {dist.name}/ ({size} bytes)\n{out[-800:]}"


def preview(project: str, slug: str = "", build_first: bool = True) -> str:
    root = _project(project)
    dist = root / "dist"
    if build_first and (root / "package.json").is_file() and not dist.is_dir():
        built = build(project)
        if built.startswith("ERROR"):
            return built
    source = dist if dist.is_dir() else root
    name = "".join(ch for ch in (slug or root.name).lower() if ch.isalnum() or ch in "-_") or "app"
    destination = cfg.public_dir / name
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination)
    files = sum(1 for f in destination.rglob("*") if f.is_file())
    return f"preview ready: http://{cfg.host}:{cfg.port}/p/{name}/ ({files} files from {source.name}/)"


def _git(args: list[str], cwd: Path) -> tuple[int, str]:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def git_publish(project: str, repo: str, private: bool = True, message: str = "Initial commit") -> str:
    root = _project(project)
    token = cfg.github_token
    if not token:
        return ("ERROR: set GITHUB_TOKEN to create a repository. Until then, `git init` and push "
                "manually, or run build_app and publish_site to get a URL without GitHub.")
    name = "".join(ch for ch in (repo or root.name).lower() if ch.isalnum() or ch in "-_.") or root.name
    if not (root / ".git").is_dir():
        _git(["init", "-b", "main"], root)
    _git(["add", "-A"], root)
    _git(["-c", "user.email=agent@localhost", "-c", "user.name=Superagent", "commit", "-m", message], root)

    owner = None
    try:
        who = requests.get("https://api.github.com/user", timeout=30,
                           headers={"Authorization": f"Bearer {token}"})
        owner = (who.json() or {}).get("login")
    except requests.RequestException as exc:
        return f"ERROR: could not reach GitHub: {exc}"
    if not owner:
        return "ERROR: the GitHub token was rejected"

    created = requests.post("https://api.github.com/user/repos", timeout=30,
                            headers={"Authorization": f"Bearer {token}"},
                            json={"name": name, "private": bool(private), "auto_init": False})
    if created.status_code not in (200, 201):
        detail = created.text[:300]
        if created.status_code != 422:  # 422 means it already exists
            return f"ERROR: could not create the repository: {detail}"
    remote = f"https://x-access-token:{token}@github.com/{owner}/{name}.git"
    _git(["remote", "remove", "origin"], root)
    _git(["remote", "add", "origin", remote], root)
    code, out = _git(["push", "-u", "origin", "main", "--force"], root)
    _git(["remote", "set-url", "origin", f"https://github.com/{owner}/{name}.git"], root)
    if code != 0:
        return f"ERROR: push failed: {out[-600:]}"
    db_note = "private" if private else "public"
    return f"pushed {project} to https://github.com/{owner}/{name} ({db_note})"


def _zip_dir(root: Path) -> bytes:
    import io
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in root.rglob("*"):
            if path.is_file() and "node_modules" not in path.parts:
                archive.write(path, path.relative_to(root))
    return buffer.getvalue()


def deploy(project: str, target: str = "netlify", site: str = "") -> str:
    root = _project(project)
    dist = root / "dist"
    source = dist if dist.is_dir() else root
    target = (target or "netlify").lower()

    if target == "netlify":
        if not cfg.netlify_token:
            return "ERROR: set NETLIFY_TOKEN to deploy to Netlify."
        headers = {"Authorization": f"Bearer {cfg.netlify_token}"}
        try:
            if site:
                sites = requests.get("https://api.netlify.com/api/v1/sites?per_page=100",
                                     headers=headers, timeout=60).json()
                match = next((s for s in sites if s.get("name") == site or s.get("id") == site), None)
                if not match:
                    return f"ERROR: no Netlify site named {site}"
                site_id = match["id"]
                site_name = match.get("name")
            else:
                made = requests.post("https://api.netlify.com/api/v1/sites", headers=headers,
                                     json={"name": f"superagent-{int(time.time())}"}, timeout=60)
                if made.status_code >= 400:
                    return f"ERROR: could not create a Netlify site: {made.text[:300]}"
                site_id, site_name = made.json()["id"], made.json().get("name")
            payload = _zip_dir(source)
            deployed = requests.post(
                f"https://api.netlify.com/api/v1/sites/{site_id}/deploys",
                headers={**headers, "Content-Type": "application/zip"}, data=payload, timeout=300,
            )
            if deployed.status_code >= 400:
                return f"ERROR: deploy failed: {deployed.text[:300]}"
            return f"deployed to https://{site_name}.netlify.app ({len(payload)} bytes)"
        except requests.RequestException as exc:
            return f"ERROR: Netlify deploy failed: {exc}"

    if target == "vercel":
        if not cfg.vercel_token:
            return "ERROR: set VERCEL_TOKEN to deploy to Vercel."
        if not _has("vercel"):
            return ("ERROR: the Vercel CLI is not installed. Run `npm i -g vercel` once, "
                    "then deploy again.")
        proc, _, error = sandbox.run(
            f"vercel deploy --prod --yes --token {cfg.vercel_token}", str(source), 900)
        if proc is None:
            return error
        out = ((proc.stdout or "") + (proc.stderr or "")).strip()
        if proc.returncode != 0:
            return f"ERROR: vercel deploy failed:\n{out[-800:]}"
        return f"deployed to Vercel:\n{out[-400:]}"

    return f"ERROR: unknown deploy target '{target}'. Use netlify or vercel."
