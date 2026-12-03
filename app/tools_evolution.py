"""Self-Evolution Engine: turn observed friction into testable improvements.

This is a human-auditable improvement loop. It records observations, turns them
into bounded proposals, and captures outcomes. It never edits active code,
changes permissions, or installs capabilities.
"""
import json
from datetime import datetime, timezone

from . import db
from .tools import tool

OBSERVATION_KIND = "evolution_observation"
IMPROVEMENT_KIND = "evolution_improvement"
VALID_OBSERVATIONS = {"failure", "friction", "opportunity", "user_feedback"}
VALID_STATUSES = {"proposed", "testing", "successful", "unsuccessful", "deferred"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _rows(kind: str, limit: int = 100) -> list[dict]:
    return db.entity_list(kind, max(1, min(int(limit), 200)))


def _get(record_id: str, kind: str) -> dict | None:
    row = db.entity_get(record_id)
    return row if row and row.get("kind") == kind else None


@tool("evolution_record_observation",
      "Record a concrete failure, repeated friction, opportunity or user feedback for the Self-Evolution Engine. "
      "Include evidence and impact; distinguish observed facts from interpretation.",
      {"category": {"type": "string", "enum": sorted(VALID_OBSERVATIONS)},
       "summary": {"type": "string"}, "evidence": {"type": "string"},
       "impact": {"type": "string"}, "source": {"type": "string"}},
      ["category", "summary"], risk="medium", category="evolution")
def evolution_record_observation(category: str, summary: str, evidence: str = "",
                                 impact: str = "", source: str = "agent", ctx=None) -> str:
    if category not in VALID_OBSERVATIONS:
        return "ERROR: unsupported observation category"
    if not summary.strip():
        return "ERROR: summary is required"
    row = db.entity_create(OBSERVATION_KIND, {
        "category": category, "summary": summary.strip()[:3000],
        "evidence": evidence.strip()[:5000], "impact": impact.strip()[:2000],
        "source": source.strip()[:300], "status": "untriaged",
        "created_at": _now(),
    })
    db.audit("evolution.observation", f"{row['id']}: {category}")
    return json.dumps(row, indent=2)


@tool("evolution_propose_improvement",
      "Turn one or more recorded observations into a bounded, measurable improvement proposal. "
      "State the smallest change, expected benefit, risks, and a test that could disprove success.",
      {"title": {"type": "string"}, "observation_ids": {"type": "array", "items": {"type": "string"}},
       "change": {"type": "string"}, "expected_benefit": {"type": "string"},
       "risk": {"type": "string"}, "success_measure": {"type": "string"},
       "falsification_test": {"type": "string"}},
      ["title", "observation_ids", "change", "success_measure", "falsification_test"],
      risk="medium", category="evolution")
def evolution_propose_improvement(title: str, observation_ids: list[str], change: str,
                                  success_measure: str, falsification_test: str,
                                  expected_benefit: str = "", risk: str = "", ctx=None) -> str:
    if not title.strip() or not observation_ids or not change.strip():
        return "ERROR: title, observation_ids and change are required"
    observations = []
    for observation_id in observation_ids[:20]:
        row = _get(observation_id, OBSERVATION_KIND)
        if not row:
            return f"ERROR: unknown observation {observation_id}"
        observations.append(row)
    row = db.entity_create(IMPROVEMENT_KIND, {
        "title": title.strip()[:160], "observation_ids": [r["id"] for r in observations],
        "change": change.strip()[:5000], "expected_benefit": expected_benefit.strip()[:2000],
        "risk": risk.strip()[:2000], "success_measure": success_measure.strip()[:2000],
        "falsification_test": falsification_test.strip()[:3000],
        "status": "proposed", "created_at": _now(), "updated_at": _now(),
        "approval": "owner review required before changing active behavior",
    })
    for observation in observations:
        db.entity_update(observation["id"], {"status": "triaged", "improvement_id": row["id"]})
    db.audit("evolution.improvement_proposed", f"{row['id']}: {row['title']}")
    return json.dumps(row, indent=2)


@tool("evolution_record_outcome",
      "Record evidence from a real test of an improvement proposal. Do not mark an unrun test as successful.",
      {"improvement_id": {"type": "string"}, "outcome": {"type": "string",
       "enum": ["successful", "unsuccessful", "inconclusive"]},
       "method": {"type": "string"}, "observed_result": {"type": "string"},
       "evidence": {"type": "string"}, "lesson": {"type": "string"}},
      ["improvement_id", "outcome", "method", "observed_result"],
      risk="medium", category="evolution")
def evolution_record_outcome(improvement_id: str, outcome: str, method: str,
                             observed_result: str, evidence: str = "", lesson: str = "", ctx=None) -> str:
    proposal = _get(improvement_id, IMPROVEMENT_KIND)
    if not proposal:
        return f"ERROR: unknown improvement {improvement_id}"
    if outcome not in {"successful", "unsuccessful", "inconclusive"}:
        return "ERROR: invalid outcome"
    row = db.entity_create("evolution_test_result", {
        "improvement_id": improvement_id, "outcome": outcome,
        "method": method.strip()[:4000], "observed_result": observed_result.strip()[:5000],
        "evidence": evidence.strip()[:4000], "lesson": lesson.strip()[:3000],
        "created_at": _now(),
    })
    status = outcome if outcome != "inconclusive" else "testing"
    db.entity_update(improvement_id, {
        "status": status, "last_result_id": row["id"], "updated_at": _now(),
    })
    db.audit("evolution.outcome", f"{improvement_id}: {outcome}")
    return json.dumps(row, indent=2)


@tool("evolution_dashboard",
      "Show the Self-Evolution Engine backlog: observations, improvement proposals and recorded test outcomes.",
      {"status": {"type": "string"}, "limit": {"type": "integer"}},
      risk="low", category="evolution")
def evolution_dashboard(status: str = "", limit: int = 50, ctx=None) -> str:
    observations = _rows(OBSERVATION_KIND, limit)
    improvements = _rows(IMPROVEMENT_KIND, limit)
    results = _rows("evolution_test_result", limit)
    if status:
        improvements = [row for row in improvements if row.get("status") == status]
    return json.dumps({
        "observations": observations, "improvements": improvements, "test_results": results,
        "guardrails": [
            "No active code is modified by the evolution tools.",
            "No permissions or external side effects are changed.",
            "Owner review is required before implementing a proposal.",
            "Only recorded test evidence can mark an improvement successful.",
        ],
    }, indent=2)


@tool("evolution_update_status",
      "Defer or resume a proposed improvement. This changes only its tracking status, not active code.",
      {"improvement_id": {"type": "string"},
       "status": {"type": "string", "enum": ["proposed", "testing", "deferred"]}},
      ["improvement_id", "status"], risk="medium", category="evolution")
def evolution_update_status(improvement_id: str, status: str, ctx=None) -> str:
    proposal = _get(improvement_id, IMPROVEMENT_KIND)
    if not proposal:
        return f"ERROR: unknown improvement {improvement_id}"
    if status not in {"proposed", "testing", "deferred"}:
        return "ERROR: status must be proposed, testing or deferred"
    return json.dumps(db.entity_update(improvement_id, {
        "status": status, "updated_at": _now(),
    }), indent=2)
