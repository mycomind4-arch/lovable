"""Wide research: fan out searches in parallel, read the best pages, then
synthesise one cited answer.

The fan-out runs in threads, not sub-agents, so it stays cheap and returns a
single result the main agent can reason about.
"""

import json
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import llm, tools
from .config import cfg


def _search(query: str, per_query: int) -> list[dict]:
    out = tools.run("web_search", {"query": query, "max_results": per_query}, {})
    results = []
    for block in (out or "").split("\n\n"):
        lines = [line for line in block.splitlines() if line.strip()]
        if len(lines) >= 2 and lines[1].startswith("http"):
            results.append({"title": lines[0][:200], "url": lines[1].strip(),
                            "snippet": " ".join(lines[2:])[:400], "query": query})
    return results


def _read(url: str) -> str:
    text = tools.run("fetch_url", {"url": url, "max_chars": 6000}, {})
    if text.startswith("ERROR"):
        return ""
    return text


def wide(question: str, queries: list[str] | None = None, per_query: int = 3,
         max_pages: int = 6, synthesize: bool = True) -> str:
    queries = [q for q in (queries or []) if q.strip()][:8]
    if not queries:
        queries = [question]

    found: list[dict] = []
    with ThreadPoolExecutor(max_workers=min(8, len(queries))) as pool:
        futures = {pool.submit(_search, query, per_query): query for query in queries}
        for future in as_completed(futures):
            try:
                found.extend(future.result())
            except Exception:  # noqa: BLE001 - one bad query must not kill the run
                continue

    seen = set()
    unique = []
    for item in found:
        if item["url"] in seen:
            continue
        seen.add(item["url"])
        unique.append(item)

    pages: list[dict] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(_read, item["url"]): item for item in unique[:max_pages]}
        for future in as_completed(futures):
            item = futures[future]
            try:
                text = future.result()
            except Exception:  # noqa: BLE001
                text = ""
            if text:
                pages.append({**item, "text": text[:6000]})

    if not pages and not unique:
        return "ERROR: no search results. Set TAVILY_API_KEY or BRAVE_API_KEY for reliable search."

    notes = "\n\n".join(
        f"[{index + 1}] {page['title']}\n{page['url']}\n{page['text'][:2500]}"
        for index, page in enumerate(pages)
    ) or "\n\n".join(f"[{i + 1}] {item['title']}\n{item['url']}\n{item['snippet']}"
                     for i, item in enumerate(unique[:max_pages]))

    if not synthesize or cfg.mock:
        return f"Findings for: {question}\n\n{notes}"

    prompt = (
        "Answer the question using only the sources below. Cite them as [1], [2] and so on. "
        "Be concrete, flag disagreements between sources, and say plainly when the sources do "
        "not answer something.\n\n"
        f"Question: {question}\n\nSources:\n{notes}"
    )
    try:
        answer, _, _ = llm.complete(
            [{"role": "system", "content": "You are a careful research analyst."},
             {"role": "user", "content": prompt}],
            [], model=None,
        )
    except llm.LLMError as exc:
        return f"ERROR: synthesis failed ({exc}). Raw findings:\n\n{notes}"

    sources = "\n".join(f"[{i + 1}] {page['title']} - {page['url']}" for i, page in enumerate(pages))
    return f"{answer.strip()}\n\nSources:\n{sources}"


def to_json(question: str, queries: list[str] | None = None) -> str:
    return json.dumps({"question": question, "queries": queries or [question]})
