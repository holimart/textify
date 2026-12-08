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

<!-- langywrap-docs-vs-code:begin 2026-11-16 -->
**Docs versus code.** When a repository's documentation and its existing code disagree, follow the conventions used in the existing code, and in your final reply point out each inconsistency you found between the documentation and the code.
<!-- langywrap-docs-vs-code:end -->

<!-- operator-words-masterplan:v1 (seeded from langywrap; same text in every registered project) -->
## The operator's words and the masterplan (operator, 2026-12-08)

Operator, 2026-12-08: "keepig what i say is a claude.md and golde idea addition too, make claude.md always know a
masterplan and always add what I say to it in a meaningfull way".

1. **This file always knows the masterplan.** Find it: `git ls-files | grep -i masterplan`. If that prints nothing,
   the first goal the operator states creates `docs/MASTERPLAN.md`. If it prints several, a line under this list
   names which plan governs what. Work that no masterplan goal covers is named as such before it starts.
2. **What the operator types is kept in the same turn.** A goal, correction, definition or standing rule he types
   goes into the masterplan before the turn ends: his words quoted and dated, placed in the section they change, the
   text they replace marked as replaced. A dated log line alone does not count; the plan must read differently
   afterwards. Words relayed by another agent are marked as relayed, and are not his until he types them.
3. **Reread, do not recall.** The masterplan is opened from disk at session start, at every tick or cycle, and
   first thing after a context summary. Where a summary and the file disagree, the file wins. An ask he had to
   repeat is a finding: write which ask and why it did not hold.
4. **Each goal names its finish and its stop** (hub recommendation, 2026-12-08, not an operator word): what counts
   as done, as a statement or result someone else can check, and the date or condition at which the line is
   dropped. Reports are not a finish.

Why: a context summary keeps what can be reread from disk and drops what was only typed. In one twelve-week steward
session his corrections were absent from the summaries that followed them and he repeated the same asks up to
sixteen times (hub investigation of 2026-12-08; pattern and antidote in langywrap `docs/GOLD-IDEAS.md`, "The
operator's words are state").
