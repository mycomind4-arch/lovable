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


def test_discovery_review_panel_uses_read_only_agents(tmp_path, monkeypatch):
    from app import agent, db, tools
    from app.config import cfg

    monkeypatch.setattr(cfg, "data_dir", tmp_path / "data")
    monkeypatch.setattr(cfg, "db_path", tmp_path / "data" / "agent.db")
    monkeypatch.setattr(cfg, "workspace", tmp_path / "workspace")
    db._conn = None
    db.init_db()

    mission = db.entity_create("discovery_mission", {
        "title": "Review test", "question": "Does the claim hold?",
        "status": "active",
    })
    hypothesis = db.entity_create("discovery_hypothesis", {
        "mission_id": mission["id"], "claim": "Claim under review",
        "falsification_test": "A test that could disprove it",
        "status": "untested",
    })

    calls = []

    def fake_run_task(task, depth=1, allowed=None):
        calls.append({"task": task, "depth": depth, "allowed": allowed})
        return "Assessment: test report. Evidence needed: independent replication."

    monkeypatch.setattr(agent, "run_task", fake_run_task)
    result = json.loads(tools.run("discovery_convene_review", {
        "hypothesis_id": hypothesis["id"], "context": "Synthetic test context",
    }, {}))

    assert len(calls) == 3
    assert {row["role"] for row in result["reviews"]} == {
        "advocate", "skeptic", "experiment_designer",
    }
    assert all(call["depth"] == 1 for call in calls)
    assert all(call["allowed"] == tools.read_only_names() for call in calls)
    assert all(row["status"] == "completed" for row in result["reviews"])
    stored = json.loads(tools.run("discovery_list_reviews", {
        "hypothesis_id": hypothesis["id"],
    }, {}))
    assert len(stored) == 3
