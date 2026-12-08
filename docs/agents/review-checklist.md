# Review Checklist

Apply this checklist when reviewing a diff. It is a reviewer judgment call, not a lint: `scripts/check_docs.py` checks link destinations only.

## Stale descriptions

Trigger: the diff changes the behavior of a script, a hook, an endpoint path, or a setting.

Action: search all tracked docs and code comments for mentions of it. Check each mention against the new behavior. Report any that still describe the old behavior.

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

Action: read each commit message. Report any that has a subject line only, or whose body restates what changed without saying why the change was needed.

## Downstream checks

Trigger: the diff changes which rows or values a parser emits, for example it stores a row kind that was skipped before.

Action: find what consumes that output. Run the parse-quality assessment (`assess_parse_result` in `backend/src/ccas/parser/result.py`) on the result the new fixture produces, and report `needs_review` and its reasons before and after the diff. Report a diff that leaves or puts a correctly parsed statement in `needs_review`. A passing parser test does not show this: the assessment compares the sum of all Transactions with the statement total.

## Task briefs

When a brief lists docs to update, add "and any other doc that describes this behavior" to the list.

Before posting a brief, check each acceptance criterion against the current code:

- Run the input the criterion describes. A criterion that says a case "still parses" or "still passes" must be true today; if it is not, the brief is asking for new behavior and must say so.
- Read the criteria together. "X stays unchanged" and a criterion that needs X to change cannot both stand.
- Every factual claim about the input (which column a value is in, what a code means) must be shown by the evidence in the issue. Put a claim the evidence does not show to the maintainer as a question before dispatch, not into the brief as fact.
