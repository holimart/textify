<!-- langywrap:doc-rules begin (seeded by langywrap scripts/seed_doc_rules.py) -->
## Documentation rules (operator, 2026-12-06)

These two hold together.

1. **Say how to get a fact, not the fact.** Counts, versions, pins, paths, statuses and "what
   runs now" go stale. Write the command, query, file and field, or generated block that yields
   the value. When you find stale documentation, repair it in this manner: replace the stale
   fact with the way to obtain it (a value kept for the reader carries the date it was read); do
   not only overwrite it with today's value.
2. **Next to code, write only what the code cannot tell you.** Docstrings, comments and READMEs
   beside source state what is unknowable from the source file: why it is this way, what was
   tried and failed, the incident or measurement behind a rule or constant, the invariant other
   files rely on, what must change together. Do not restate what the file already says.
<!-- langywrap:doc-rules end -->
