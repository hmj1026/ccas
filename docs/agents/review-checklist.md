# Review Checklist

Apply this checklist when reviewing a diff. It is a reviewer judgment call, not a lint: `scripts/check_docs.py` checks link destinations only.

## Stale descriptions

Trigger: the diff changes the behavior of a script, a hook, an endpoint path, or a setting.

Action: search all tracked docs and code comments for mentions of it. Check each mention against the new behavior. Report any that still describe the old behavior.

## Task briefs

When a brief lists docs to update, add "and any other doc that describes this behavior" to the list.
