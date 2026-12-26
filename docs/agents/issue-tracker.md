# Issue tracker: GitHub

Issues and specs live as GitHub issues; use the `gh` CLI. Triage uses the five canonical labels as-is:
`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`.

PRs merge into `develop`, and GitHub applies `Closes #<n>` only when the commit reaches `master` at the next
release. After a fix PR merges, close its issue by hand with a comment naming the PR.

## Verify whether an issue still needs a fix

Before proposing changes, identify the affected component and its owner. For
an external dependency or installer, search that upstream repository's open
and closed issues/PRs using the exact error message, then inspect linked fixes,
release versions, and retired features. Compare those with the consumer's
installed version and the source snapshot under review.

Trace the current trigger and call path after checking that history. An
unchanged protective check does not establish that a bug remains: the fix may
prevent an invalid input earlier in the flow. Distinguish an exact symptom
reproduction from adjacent regression-suite evidence. Report remaining gaps.

Return a recommendation with source/commit evidence. Issue comments, labels,
and closure require user authorization; a read-only investigation does not
publish its findings automatically.

## Pull requests as a triage surface

**PRs as a request surface: no.** `/triage` reads this flag.

## Wayfinding operations

Used by `/wayfinder`. The **map** is a single issue with **child** issues as tickets.

- **Map**: a single issue labelled `wayfinder:map`, holding the Notes / Decisions-so-far / Fog body. `gh issue create --label wayfinder:map`.
- **Child ticket**: an issue linked to the map as a GitHub sub-issue (`gh api` on the sub-issues endpoint). Where sub-issues aren't enabled, add the child to a task list in the map body and put `Part of #<map>` at the top of the child body. Labels: `wayfinder:<type>` (`research`/`prototype`/`grilling`/`task`). Once claimed, the ticket is assigned to the driving dev.
- **Blocking**: GitHub's **native issue dependencies**, the canonical, UI-visible representation. Add an edge with `gh api --method POST repos/<owner>/<repo>/issues/<child>/dependencies/blocked_by -F issue_id=<blocker-db-id>`, where `<blocker-db-id>` is the blocker's numeric **database id** (`gh api repos/<owner>/<repo>/issues/<n> --jq .id`, _not_ the `#number` or `node_id`). GitHub reports `issue_dependencies_summary.blocked_by` (open blockers only, the live gate). Where dependencies aren't available, fall back to a `Blocked by: #<n>, #<n>` line at the top of the child body. A ticket is unblocked when every blocker is closed.
- **Frontier query**: list the map's open children (`gh issue list --state open`, scoped to the map's sub-issues / task list), drop any with an open blocker (`issue_dependencies_summary.blocked_by > 0`, or an open issue in the `Blocked by` line) or an assignee; first in map order wins.
- **Claim**: `gh issue edit <n> --add-assignee @me`, the session's first write.
- **Resolve** (when issue resolution is authorized): `gh issue comment <n> --body "<answer>"`, then `gh issue close <n>`, then append a context pointer (gist + link) to the map's Decisions-so-far.
