"""A persistent Python runner: variables survive between calls.

The child process reads one JSON request per line and answers with one JSON
line, capturing stdout and the traceback separately.
"""

import json
import queue
import subprocess
import sys
import threading

from .config import cfg

RUNNER = r'''
import contextlib, io, json, sys, traceback
ns = {"__name__": "__main__"}
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        req = json.loads(line)
    except ValueError:
        continue
    buf = io.StringIO()
    err = ""
    with contextlib.redirect_stdout(buf):
        try:
            exec(req.get("code", ""), ns)
        except Exception:
            err = traceback.format_exc(limit=4)
    sys.stdout.write(json.dumps({"out": buf.getvalue(), "err": err}) + "\n")
    sys.stdout.flush()
'''


class PythonSession:
    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-u", "-c", RUNNER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, cwd=str(cfg.workspace),
        )
        self.lock = threading.Lock()
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True, name="python-session").start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.put(line)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def run(self, code: str, timeout: int = 120) -> str:
        if not self.alive():
            raise RuntimeError("the python session exited, restarting")
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps({"code": code}) + "\n")
        self.proc.stdin.flush()
        try:
            raw = self.lines.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError(f"python did not finish within {timeout}s") from None
        try:
            payload = json.loads(raw)
        except ValueError:
            return raw.strip()
        out = payload.get("out") or ""
        err = payload.get("err") or ""
        if err:
            return (out + "\n" + err).strip()
        return out.strip() or "(no output, use print() to see values)"

    def close(self) -> None:
        try:
            self.proc.terminate()
        except Exception:  # noqa: BLE001
            pass


_session: PythonSession | None = None
_guard = threading.Lock()


def run(code: str, timeout: int = 120) -> str:
    global _session
    with _guard:
        if _session is None or not _session.alive():
            _session = PythonSession()
        session = _session
    # One request in flight at a time: two concurrent turns share this process,
    # so without the lock one turn can read the other turn's output.
    with session.lock:
        return session.run(code, timeout)


def reset() -> None:
    global _session
    with _guard:
        if _session is not None:
            _session.close()
        _session = None
