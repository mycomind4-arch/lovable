"""Structured memory: upsert, recall, supersede, episodes, migration of an old database.

    python tests/memory_test.py
"""

import os
import pathlib
import sqlite3
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
failures: list[str] = []
checks = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global checks
    checks += 1
    print(("  ok   " if condition else "  FAIL ") + label + ("" if condition else f" {detail[:300]}"))
    if not condition:
        failures.append(label)


def main() -> int:
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="mem-test-"))
    data = workdir / "data"
    data.mkdir()
    # An install from before this feature: the original four-column table, with rows in it.
    legacy = sqlite3.connect(str(data / "agent.db"))
    legacy.executescript("""
      CREATE TABLE memories (id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'fact',
                             content TEXT NOT NULL, created_at TEXT NOT NULL);
      INSERT INTO memories VALUES ('old1','preference','The user prefers dark mode in every editor','2025-01-01T00:00:00Z');
      INSERT INTO memories VALUES ('old2','fact','The production database is PostgreSQL 15','2025-01-02T00:00:00Z');
    """)
    legacy.commit()
    legacy.close()

    os.environ.update({
        "MOCK_LLM": "1", "GITHUB_TOKEN": "",
        "WORKSPACE": str(workdir / "workspace"), "DATA_DIR": str(data),
        "PUBLIC_DIR": str(workdir / "public"), "MCP_CONFIG": str(workdir / "no-mcp.json"),
        "APPROVAL_TIMEOUT": "2", "RATE_LIMIT_PER_MIN": "0", "AGENT_MODE": "auto",
    })
    sys.path.insert(0, str(ROOT))

    from app import agent, db, memory, tools

    db.init_db()

    print("migration of an existing database")
    legacy_rows = memory.list_all()
    check("old rows survive the migration", {r["id"] for r in legacy_rows} >= {"old1", "old2"}, str(legacy_rows))
    old = memory.get("old1")
    check("old rows get sensible defaults", old["importance"] == 3 and old["pinned"] == 0 and old["category"] == "", str(old))
    memory.ensure()
    check("migrating twice is harmless", len(memory.list_all()) == 2)
    check("old db.list_memories still works", len(db.list_memories(10)) == 2)

    print("saving")
    first = memory.remember("The user's name is Shane and he lives in Eureka, California", "fact",
                            category="profile", importance=5)
    check("new memory is created", first["action"] == "created")
    again = memory.remember("The user's name is Shane and he lives in Eureka, California.", "fact")
    check("an identical memory updates instead of duplicating",
          again["action"] == "updated" and again["memory"]["id"] == first["memory"]["id"], str(again))
    richer = memory.remember("The user's name is Shane and he lives in Eureka, California, near the coast", "fact")
    check("a richer restatement keeps the fuller wording",
          "near the coast" in richer["memory"]["content"] and richer["action"] == "updated")
    check("update never lowers importance", richer["memory"]["importance"] == 5)
    distinct = memory.remember("Deploys happen on Tuesdays after the standup", "fact")
    check("a different fact is stored separately", distinct["action"] == "created")
    other_kind = memory.remember("The user prefers dark mode in every editor window", "instruction")
    check("same words under another kind are not merged", other_kind["action"] == "created")
    try:
        memory.remember("   ")
        check("empty content rejected", False)
    except ValueError:
        check("empty content rejected", True)
    check("unknown kind falls back to fact", memory.remember("zzz unusual qqq content", "bogus")["memory"]["kind"] == "fact")
    check("importance is clamped", memory.remember("clamp test aaa bbb", importance=99)["memory"]["importance"] == 5)
    check("content is length limited", len(memory.remember("x" * 5000)["memory"]["content"]) <= memory.MAX_CONTENT)

    print("correcting a memory")
    stale = memory.remember("The staging server is at 10.0.0.5", "fact")["memory"]
    fixed = memory.remember("The staging server moved to 10.0.0.9", "fact", replaces=stale["id"])
    check("replace reports replaced", fixed["action"] == "replaced")
    check("the outdated memory is gone", memory.get(stale["id"]) is None)
    check("the correction is present", "10.0.0.9" in memory.get(fixed["memory"]["id"])["content"])

    print("recall by relevance")
    memory.remember("The billing service is written in Go and deployed with Kubernetes", "fact", category="infra")
    memory.remember("Quarterly taxes are due on the fifteenth and the accountant is Dana", "fact", category="finance")
    memory.remember("The user likes short answers without bullet points", "preference", category="style")
    hits = memory.recall("who is the accountant for taxes?")
    check("relevant memory ranks first", bool(hits) and "accountant" in hits[0]["content"], str(hits[:2]))
    check("irrelevant memories are not returned for a specific query",
          all("Kubernetes" not in h["content"] for h in hits))
    check("no overlap and nothing pinned returns nothing", memory.recall("zebra xylophone quokka") == [])
    check("kind filter applies", all(h["kind"] == "preference" for h in memory.recall("short answers bullet", kinds=["preference"])))
    pin = memory.remember("Never commit directly to the main branch", "instruction", importance=5, pinned=True)["memory"]
    check("a pinned memory is recalled even with no shared words",
          any(h["id"] == pin["id"] for h in memory.recall("zebra xylophone quokka")))

    print("what goes into the prompt")
    block = agent._memory_block("billing service kubernetes deploy")
    check("prompt memory carries the relevant fact", "Kubernetes" in block, block)
    check("prompt memory always carries the pinned rule", "Never commit directly" in block, block)
    check("prompt memory shows ids so the agent can correct them", f"id {pin['id']}" in block)
    for i in range(40):
        memory.remember(f"filler memory number {i} about unrelated gardening topic{i}", "fact", importance=1)
    block = agent._memory_block("billing service kubernetes")
    check("prompt memory stays bounded", block.count("\n") + 1 <= 14, str(block.count("\n") + 1))
    check("relevant memory survives 40 newer irrelevant ones", "Kubernetes" in block)
    check("the prompt itself includes the memory block",
          "Kubernetes" in agent.build_system_prompt(topic="billing service kubernetes"))

    print("tools")
    saved = tools.run("save_memory", {"content": "The CI runs on GitHub Actions", "category": "infra"}, {})
    check("save_memory tool reports the action", saved.startswith("Created memory"), saved)
    saved2 = tools.run("save_memory", {"content": "The CI runs on GitHub Actions"}, {})
    check("saving it again reports an update", saved2.startswith("Updated memory"), saved2)
    found = tools.run("search_memory", {"query": "GitHub Actions CI"}, {})
    check("search_memory finds it with an id", "GitHub Actions" in found and found.split()[0], found)
    mid = found.split()[0]
    check("update_memory edits it", "updated" in tools.run("update_memory", {"id": mid, "importance": 5, "pinned": True}, {}))
    check("update took effect", memory.get(mid)["pinned"] == 1 and memory.get(mid)["importance"] == 5)
    check("forget_memory removes it", tools.run("forget_memory", {"id": mid}, {}).startswith("forgot"))
    check("forgetting a missing id is an error, not silence", tools.run("forget_memory", {"id": mid}, {}).startswith("ERROR"))
    check("update_memory on a missing id is an error", tools.run("update_memory", {"id": "nope"}, {}).startswith("ERROR"))
    check("save_memory tool rejects empty content", tools.run("save_memory", {"content": " "}, {}).startswith("ERROR"))

    print("memory across conversations")
    first_chat = db.create_conversation("Fix the invoice export")
    agent.run_agent(first_chat["id"], "please write a file called invoice.txt", interactive=False)
    agent.run_agent(first_chat["id"], "now show me the current time", interactive=False)
    episode = db.query_one("SELECT * FROM memories WHERE kind = 'episode' AND conversation_id = ?", (first_chat["id"],))
    check("a finished multi-turn chat leaves an episode", episode is not None)
    check("the episode names what was asked", episode and "invoice" in episode["content"].lower(), str(episode))
    check("the episode names the tools used", episode and "Tools used" in episode["content"], str(episode))
    count = db.query_one("SELECT COUNT(*) AS n FROM memories WHERE kind = 'episode'")["n"]
    agent.run_agent(first_chat["id"], "thanks", interactive=False)
    check("a further turn refreshes the episode instead of adding another",
          db.query_one("SELECT COUNT(*) AS n FROM memories WHERE kind = 'episode'")["n"] == count)
    second_chat = db.create_conversation("later")
    recalled = tools.run("search_memory", {"query": "invoice export file"}, {})
    check("a brand new conversation can recall the earlier one", "invoice" in recalled.lower(), recalled)
    one_turn = db.create_conversation("one liner")
    agent.run_agent(one_turn["id"], "what time is it", interactive=False)
    check("a single-turn chat is not worth an episode",
          db.query_one("SELECT id FROM memories WHERE kind = 'episode' AND conversation_id = ?", (one_turn["id"],)) is None)
    check("the system prompt in the new chat can carry the episode",
          "invoice" in agent.build_system_prompt(second_chat["id"], topic="invoice export file").lower())

    print("pruning")
    for i in range(70):
        memory.remember_episode(f"[old {i}] Asked: something number {i}", f"conv-{i}")
    removed = memory.prune_episodes(keep=20)
    check("old episodes are pruned", removed >= 50, str(removed))
    check("episodes are capped", db.query_one("SELECT COUNT(*) AS n FROM memories WHERE kind = 'episode'")["n"] <= 20)
    check("durable memories are never pruned", memory.get(pin["id"]) is not None and memory.get("old2") is not None)

    print("stats")
    stats = memory.stats()
    check("stats count everything", stats["total"] > 10 and stats["pinned"] >= 1, str(stats))

    print()
    if failures:
        print(f"{len(failures)} of {checks} checks failed: {', '.join(failures)}")
        return 1
    print(f"all {checks} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
