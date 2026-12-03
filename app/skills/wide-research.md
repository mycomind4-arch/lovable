# Wide research

Use for questions that need more than one search.

1. Break the question into 3 to 6 concrete searches.
2. Call `research(question=..., queries=[...])`. It fans the searches out in
   parallel, reads the top pages and returns one cited answer.
3. Check the citations yourself with `fetch_url` when a claim matters.
4. Write the answer with the sources inline as [1], [2]. Say plainly what the
   sources did not answer.
5. Save anything worth keeping with `kb_add` so it can be searched later.
