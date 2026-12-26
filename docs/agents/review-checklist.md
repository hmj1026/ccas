# Review Checklist

Judgment calls for reviewing a diff. What a check already rejects is not listed.

## Stale descriptions

Trigger: the diff changes the behavior of a script, a hook, an endpoint path, or a setting.

Action: search all tracked docs and code comments for mentions of it. Check each mention against the new behavior. Report any that still describe the old behavior.

Dated records are not stale descriptions. A release note for a past version, a findings log, or an archived change describes what was true or observed then. Report a diff that rewrites one to match current behavior.

## Scope of doc and spec edits

Trigger: the diff edits `GLOSSARY.md`, `openspec/specs/`, or a doc the task did not name.

Action: check each such edit against the task. Report an edit that renames an existing glossary term, that changes a spec statement the task did not need to change, or that writes current behavior into a spec where the maintainer has not decided that the behavior is intended. A spec that is wrong for a reason outside the task is reported as a follow-up, not corrected in passing.

## Match lists

Trigger: the diff adds strings that production code compares input against, such as labels, keywords, or header names.

Action: check each added entry on two points. Report any entry that fails either.

- It is wording a real input can contain. A name or phrase that exists only in a synthetic test fixture does not belong in production code.
- Its match mode fits it. An entry matched as a substring also rejects every longer line containing it, so a short or generic entry (a bank name, a document title) must match the whole line instead.

## Silent fallbacks

Trigger: the diff adds or changes a branch that returns an empty or default value instead of a result, for example an empty merchant when no image matches a row.

Action: check that each such branch logs what was skipped, or that the diff states why no log is needed. Check that the log line carries counts and positions only, never transaction or personal data. Report branches that degrade without either.

## Commit messages

Trigger: the diff arrives as commits to be merged.

Action: read each commit message. Report any whose body restates what changed without saying why the change was needed.

## Downstream checks

Trigger: the diff changes which rows or values a parser emits, for example it stores a row kind that was skipped before.

Action: find what consumes that output and check each consumer against the new rows. The consumers today are the spending sums (`backend/src/ccas/storage/queries.py`, `backend/src/ccas/services/category_spending.py`, `backend/src/ccas/api/routers/analytics_v2.py`), which add up Transaction amounts, and the parse-quality assessment (`assess_parse_result` in `backend/src/ccas/parser/result.py`). Candidates with a statement balance run a statement balance check, excluding payment rows and counting every other row; OCR/LLM candidates without a statement balance compare the Transaction total with the amount due. Report any consumer whose result changes because of the new rows unless the diff handles it. A row that is neither spending nor a refund, such as a payment of the previous statement, belongs in `backend/src/ccas/shared/payment_rows.py`.

## Parser output on real statements

Trigger: the diff changes a bank parser (`backend/src/ccas/parser/banks/`), the shared row or summary parsing, or the parse-quality assessment (`backend/src/ccas/parser/result.py`).

Action: check that the change reports a before-and-after comparison from `scripts/parse_snapshot.py` over the local statements, and that every line of the comparison is a change the task intended. If the report is missing, run it: `run` on the base commit, `run` on the change, then `diff`. Synthetic fixtures passing does not replace this; a pattern that fits the fixture can still drop or misread rows in real statements. Snapshots hold statement contents: keep them outside the repository and out of the review text.

If the change touches `min_payment` or `closing_date`, check it against [the evidence per bank](bank-summary-fields.md), which records the unlabelled positions a maintainer confirmed on the rendered statement.

## Delete routes

Trigger: the diff adds or changes a route that deletes a row.

Action: SQLite runs with `foreign_keys=ON`, so a row with children fails to delete. Check that the route handles every child table, by cascading or by returning 409, and that a test deletes a row that has children.

## Task briefs

When a brief lists docs to update, add "and any other doc that describes this behavior as current" to the list, and say that dated records (past release notes, findings logs) and specs outside the task stay untouched.

Before posting a brief, check each acceptance criterion against the current code:

- Run the input the criterion describes. A criterion that says a case "still parses" or "still passes" must be true today; if it is not, the brief is asking for new behavior and must say so.
- Read the criteria together. "X stays unchanged" and a criterion that needs X to change cannot both stand.
- Every factual claim about the input (which column a value is in, what a code means) must be shown by the evidence in the issue. Put a claim the evidence does not show to the maintainer as a question before dispatch, not into the brief as fact.
- A total given in the brief must equal the sum of the per-item figures given beside it. Add them up before posting.
- When the brief asks for a value to be read from text by a pattern, say what the code does when the pattern matches nothing, matches more than once with different values, or matches a line that lacks the value, and ask for a test of each case. "Return nothing and log" has to be asked for; the shortest implementation takes the first match.
