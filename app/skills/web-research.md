# Web research

Use this skill when the task needs current information from outside the machine.

1. Restate the question as two or three specific search queries. Prefer distinctive terms over
   full sentences.
2. Run `web_search` for each query. Keep the best two or three results per query.
3. Open the most promising result with `fetch_url` before trusting a snippet. Snippets are often
   stale or misleading.
4. Cross-check any number, date or quote against a second independent source.
5. If a page cannot be fetched, say so and use the next source instead of guessing.

Return a short synthesis, not a link dump:

- The direct answer in the first sentence.
- Two to five supporting facts, each with the URL it came from.
- Anything you could not confirm, named explicitly.

Never present a search snippet as if you had read the page. Never invent a URL.
