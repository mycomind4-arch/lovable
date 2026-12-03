# Triage a repository

Use when asked what a codebase does or whether it is sound.

1. `list_files`, then read the README and the entry point.
2. `grep` for the risky primitives: `shell=True`, `eval(`, `exec(`, `subprocess`,
   `pickle`, `os.system`, raw SQL strings, `verify=False`.
3. Count what exists instead of trusting the docs: `grep -c` tool registrations,
   routes, tests. Compare against the README's claims.
4. Run the tests. A suite that does not run is a finding, not a footnote.
5. Report in this order: what it is, what is verified, what is broken, what is
   missing. Cite file paths and line numbers for every claim.
