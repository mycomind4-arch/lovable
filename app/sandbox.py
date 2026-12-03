"""Shell confinement.

`bwrap` (bubblewrap) gives a real filesystem boundary: the whole root is mounted
read-only and only the workspace is writable. When bwrap is not installed the
shell still runs, but `confined` is False and the agent is told so, instead of
the code pretending the workspace is a sandbox.
"""

import os
import shutil
import subprocess

from .config import cfg


def bwrap_path() -> str | None:
    return shutil.which("bwrap")


def status() -> dict:
    path = bwrap_path()
    return {
        "requested": cfg.sandbox,
        "available": bool(path),
        "confined": bool(path) and cfg.sandbox != "off",
        "mode": "bwrap" if (path and cfg.sandbox != "off") else "unconfined",
        "note": ("shell runs inside bubblewrap: read-only root, writable workspace"
                 if (path and cfg.sandbox != "off")
                 else "bubblewrap is not installed, so shell commands can read the whole machine"),
    }


def wrap(command: str, workdir: str, network: bool = True) -> tuple[list[str] | str, bool]:
    """Return (argv or command string, confined)."""
    path = bwrap_path()
    if not path or cfg.sandbox == "off":
        return command, False
    argv = [
        path,
        "--die-with-parent",
        "--unshare-pid",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--ro-bind", "/", "/",
        "--bind", str(workdir), str(workdir),
        "--chdir", str(workdir),
        "--setenv", "HOME", str(workdir),
        "--setenv", "TMPDIR", "/tmp",
    ]
    if not network:
        argv.insert(2, "--unshare-net")
    argv += ["/bin/sh", "-c", command]
    return argv, True


def run(command: str, workdir: str, timeout: int, network: bool = True,
        shell_fallback: bool = True) -> tuple[subprocess.CompletedProcess | None, bool, str]:
    """Run a command under confinement when possible. Returns (proc, confined, error)."""
    argv, confined = wrap(command, workdir, network=network)
    try:
        if confined:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)  # type: ignore[arg-type]
        else:
            proc = subprocess.run(command, shell=True, cwd=str(workdir), capture_output=True,
                                  text=True, timeout=timeout)
        return proc, confined, ""
    except subprocess.TimeoutExpired:
        return None, confined, f"ERROR: command timed out after {timeout}s"
    except FileNotFoundError:
        if not shell_fallback:
            return None, confined, "ERROR: the shell could not start"
        try:
            proc = subprocess.run(command, shell=True, cwd=str(workdir), capture_output=True,
                                  text=True, timeout=timeout)
            return proc, False, ""
        except Exception as exc:  # noqa: BLE001
            return None, False, f"ERROR: {exc}"
    except Exception as exc:  # noqa: BLE001
        return None, confined, f"ERROR: {exc}"


def popen(command: str, workdir: str, network: bool = True):
    """Start a background command, confined when possible. Returns (proc, confined)."""
    argv, confined = wrap(command, workdir, network=network)
    if confined:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,  # type: ignore[arg-type]
                                text=True, bufsize=1)
        return proc, True
    proc = subprocess.Popen(command, shell=True, cwd=str(workdir), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1)
    return proc, False


def describe_prefix(confined: bool) -> str:
    return "" if confined else "[unconfined] "


def env_note() -> str:
    return status()["note"]


__all__ = ["status", "wrap", "run", "popen", "describe_prefix", "env_note", "bwrap_path",
           "os"]
