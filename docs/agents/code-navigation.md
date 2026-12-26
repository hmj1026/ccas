# Code navigation

GitNexus indexes this project as **ccas**.

- Before modifying a function, class or method, run `gitnexus_impact` upstream on it and report direct callers, affected processes and risk. Markdown and config changes are exempt.
- HIGH or CRITICAL risk is a review gate: warn the user before proceeding.
- Before committing, run `gitnexus_detect_changes` and check that only expected symbols and flows changed.
- Treat UNKNOWN, partial or truncated results as unresolved, and say which fallback evidence you used.
- When the MCP server is unavailable, list callers with `cx references --name <symbol>` and report both checks as `NOT_RUN`.

## Stale index

The MCP server reads the index of the **main checkout**. A merge or fast-forward pull there refreshes it in the background (log: `.git/gitnexus-refresh.log`); `git pull --rebase` and branch switches do not. If a tool warns that the index is stale, run `npx gitnexus analyze --no-stats --skip-agents-md` in the main checkout. Running it in a linked worktree does not change what the MCP tools see.

## Independent phases

The pre-commit hook type-checks the whole backend, so unfinished tests of one phase block the commit of another. Use separate worktrees, or commit the current phase first.
