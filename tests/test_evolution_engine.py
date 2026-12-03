"""Tests for the Self-Evolution Engine's evidence-led improvement loop."""
import json


def test_evolution_observation_proposal_and_outcome(tmp_path, monkeypatch):
    from app import db, tools
    from app.config import cfg

    monkeypatch.setattr(cfg, "data_dir", tmp_path / "data")
    monkeypatch.setattr(cfg, "db_path", tmp_path / "data" / "agent.db")
    monkeypatch.setattr(cfg, "workspace", tmp_path / "workspace")
    db._conn = None
    db.init_db()

    observation = json.loads(tools.run("evolution_record_observation", {
        "category": "failure", "summary": "Repeated JSON parsing failure",
        "evidence": "Observed malformed response", "impact": "Blocks task completion",
    }, {}))
    assert observation["status"] == "untriaged"

    proposal = json.loads(tools.run("evolution_propose_improvement", {
        "title": "Harden response parsing", "observation_ids": [observation["id"]],
        "change": "Validate content type and parse errors explicitly",
        "success_measure": "Malformed responses return actionable errors",
        "falsification_test": "Feed malformed and valid payload fixtures",
    }, {}))
    assert proposal["status"] == "proposed"
    assert proposal["approval"].startswith("owner review")
    linked = db.entity_get(observation["id"])
    assert linked["status"] == "triaged"
    assert linked["improvement_id"] == proposal["id"]

    outcome = json.loads(tools.run("evolution_record_outcome", {
        "improvement_id": proposal["id"], "outcome": "successful",
        "method": "Unit test fixtures", "observed_result": "All fixtures behaved as expected",
        "evidence": "pytest: 4 passed", "lesson": "Validate content type before decoding",
    }, {}))
    assert outcome["outcome"] == "successful"
    board = json.loads(tools.run("evolution_dashboard", {"status": "successful"}, {}))
    assert board["improvements"][0]["id"] == proposal["id"]
    assert board["test_results"][0]["id"] == outcome["id"]
