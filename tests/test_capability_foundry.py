"""Tests for Capability Foundry's inert staging workflow."""
import json
from pathlib import Path


def test_capability_proposal_and_inert_staging(tmp_path, monkeypatch):
    from app import db, tools
    from app.config import cfg

    monkeypatch.setattr(cfg, "data_dir", tmp_path / "data")
    monkeypatch.setattr(cfg, "db_path", tmp_path / "data" / "agent.db")
    monkeypatch.setattr(cfg, "workspace", tmp_path / "workspace")
    db._conn = None
    db.init_db()

    proposal = json.loads(tools.run("capability_propose", {
        "name": "Local calculator", "problem": "Need reliable arithmetic",
        "behavior": "Expose a deterministic calculator tool",
        "acceptance_criteria": "Correctly handles basic arithmetic",
    }, {}))
    assert proposal["status"] == "proposed"

    staged = json.loads(tools.run("capability_stage", {
        "proposal_id": proposal["id"],
        "filename": "../unsafe-name.py",
        "module_code": "def calculate(a, b):\n    return a + b\n",
        "tests_code": "def test_add():\n    assert 2 + 3 == 5\n",
    }, {}))
    assert staged["status"] == "awaiting_owner_review"
    assert staged["activation"].startswith("not installed")
    assert staged["validation"].startswith("Python AST syntax parse passed")
    stage_dir = Path(staged["staging_path"])
    assert stage_dir.is_dir()
    assert (stage_dir / "_unsafe-name.py").is_file()
    assert (stage_dir / "test__unsafe-name.py").is_file()

    invalid = tools.run("capability_stage", {
        "proposal_id": proposal["id"], "module_code": "def broken(:\n pass",
    }, {})
    assert "syntax error" in invalid
    listed = json.loads(tools.run("capability_list", {"status": "awaiting_owner_review"}, {}))
    assert len(listed) == 1
    inspected = json.loads(tools.run("capability_inspect", {"proposal_id": proposal["id"]}, {}))
    assert inspected["staged_files"]["_unsafe-name.py"]["sha256"]
