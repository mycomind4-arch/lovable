"""Workspace checkpoints: snapshot the workspace, then rewind to it.

This is the safety net that makes an autonomous agent usable. The agent takes a
snapshot before its first mutating action in a turn, and the user (or the agent)
can roll back to any earlier checkpoint.
"""

import os
import shutil
import zipfile

from . import db
from .config import cfg

SNAPSHOT_DIR = None


def _dir():
    global SNAPSHOT_DIR
    if SNAPSHOT_DIR is None:
        SNAPSHOT_DIR = cfg.data_dir / "snapshots"
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    return SNAPSHOT_DIR


SKIP = {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build", ".mypy_cache"}


def _walk(root):
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP]
        for name in files:
            path = os.path.join(current, name)
            try:
                if os.path.getsize(path) > 20_000_000:
                    continue
            except OSError:
                continue
            yield path


def create(label: str = "checkpoint", conversation_id: str | None = None) -> dict:
    """Zip the workspace and record it. Returns the snapshot row."""
    if not cfg.snapshots_enabled:
        raise RuntimeError("snapshots are disabled (SNAPSHOTS_ENABLED=false)")
    sid = db.uid()
    target = _dir() / f"{sid}.zip"
    count = 0
    total = 0
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in _walk(cfg.workspace):
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if total + size > cfg.snapshot_max_bytes:
                break
            archive.write(path, os.path.relpath(path, cfg.workspace))
            count += 1
            total += size
    row = db.add_snapshot(sid, conversation_id, label, count, total)
    db.prune_snapshots(cfg.snapshot_keep)
    _prune_files()
    return row


def _prune_files() -> None:
    keep = {row["id"] for row in db.list_snapshots(limit=10_000)}
    for name in os.listdir(_dir()):
        if name.endswith(".zip") and name[:-4] not in keep:
            try:
                os.remove(_dir() / name)
            except OSError:
                continue


def restore(snapshot_id: str) -> dict:
    """Wipe the workspace and extract the snapshot back into it."""
    row = db.get_snapshot(snapshot_id)
    if not row:
        raise ValueError(f"no snapshot {snapshot_id}")
    archive_path = _dir() / f"{snapshot_id}.zip"
    if not archive_path.is_file():
        raise ValueError(f"snapshot file is missing: {snapshot_id}")
    for name in os.listdir(cfg.workspace):
        path = cfg.workspace / name
        if name == ".gitkeep":
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                path.unlink()
            except OSError:
                continue
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(cfg.workspace)
    db.audit("snapshot.restore", snapshot_id)
    return row


def list_snapshots(limit: int = 50, conversation_id: str | None = None) -> list[dict]:
    rows = db.list_snapshots(limit=limit, conversation_id=conversation_id)
    for row in rows:
        row["exists"] = (_dir() / f"{row['id']}.zip").is_file()
    return rows


def files_in(snapshot_id: str) -> list[str]:
    archive_path = _dir() / f"{snapshot_id}.zip"
    if not archive_path.is_file():
        return []
    with zipfile.ZipFile(archive_path) as archive:
        return archive.namelist()


def diff(snapshot_id: str) -> dict:
    """Which paths changed since a snapshot: added, removed, same count."""
    row = db.get_snapshot(snapshot_id)
    if not row:
        raise ValueError(f"no snapshot {snapshot_id}")
    before = set(files_in(snapshot_id))
    after = {os.path.relpath(path, cfg.workspace) for path in _walk(cfg.workspace)}
    return {
        "snapshot": snapshot_id,
        "added": sorted(after - before)[:200],
        "removed": sorted(before - after)[:200],
        "added_count": len(after - before),
        "removed_count": len(before - after),
    }
