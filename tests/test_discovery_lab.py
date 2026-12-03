"""Tests for the persistent Discovery Lab tools."""
import json


def test_discovery_mission_hypothesis_experiment_and_promotion(tmp_path, monkeypatch):
    from app import db, knowledge, tools
    from app.config import cfg

    monkeypatch.setattr(cfg, "data_dir", tmp_path / "data")
    monkeypatch.setattr(cfg, "db_path", tmp_path / "data" / "agent.db")
    monkeypatch.setattr(cfg, "workspace", tmp_path / "workspace")
    db._conn = None
    db.init_db()

    names = {item["name"] for item in tools.catalogue()}
    expected = {
        "discovery_create_mission", "discovery_list_missions",
        "discovery_record_hypothesis", "discovery_record_experiment",
        "discovery_board", "discovery_promote_finding", "discovery_update_mission",
    }
    assert expected <= names

    created = tools.run("discovery_create_mission", {
        "title": "Test mission", "question": "Can this hypothesis be tested?",
        "success_criteria": "A reproducible result",
    }, {})
    mission = json.loads(created)
    assert mission["kind"] == "discovery_mission"
    mission_id = mission["id"]

    hypothesis = json.loads(tools.run("discovery_record_hypothesis", {
        "mission_id": mission_id, "claim": "Claim A",
        "falsification_test": "Test that could disprove A",
        "confidence": 0.7,
    }, {}))
    assert hypothesis["status"] == "untested"

    experiment = json.loads(tools.run("discovery_record_experiment", {
        "hypothesis_id": hypothesis["id"], "method": "Run controlled comparison",
        "result": "Observed outcome", "outcome": "inconclusive",
        "evidence": "local test fixture",
    }, {}))
    assert experiment["outcome"] == "inconclusive"

    board = json.loads(tools.run("discovery_board", {"mission_id": mission_id}, {}))
    assert len(board["hypotheses"]) == 1
    assert len(board["experiments"]) == 1
    assert board["hypotheses"][0]["status"] == "tested"

    promoted = tools.run("discovery_promote_finding", {
        "title": "Test finding", "finding": "A carefully bounded finding",
        "evidence": "A reproducible fixture", "limitations": "Synthetic test only",
    }, {})
    assert "Promoted" in promoted
    assert any(doc["title"] == "Test finding" for doc in knowledge.documents())

    updated = json.loads(tools.run("discovery_update_mission", {
        "mission_id": mission_id, "status": "completed",
    }, {}))
    assert updated["status"] == "completed"
