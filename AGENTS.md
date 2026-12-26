# CCAS — Credit Card Automation System

Gmail PDF → decrypt → parse → classify → REST API / Telegram notification.

## On-Demand Skills

| Scenario | Skill |
|---|---|
| OpenSpec spec-driven workflow | `/openspec` and `/openspec-*` skills |
| Bug root-cause investigation | `dhpk:failure-diagnose` |
| Architecture decisions, module boundaries | `dhpk:architect` agent |
| Free-text task routing (feature/bug/maintenance) | `/dhpk:flow-guide` |
| Feature development workflow | `/dhpk:flow-drive` |

## Agent skills

### Issue tracker

Issues are tracked as GitHub Issues in this repo (`gh` CLI). See `docs/agents/issue-tracker.md`.

### Triage labels

Uses the five canonical labels as-is (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` + `docs/adr/` at repo root, created lazily). Read `GLOSSARY.md` before naming domain concepts, writing issue/test names, or changing business language; read relevant ADRs before changing a recorded decision. See `docs/agents/domain.md` for the routing rules.

### Review checklist

When reviewing a diff, follow [review checklist](docs/agents/review-checklist.md).

### Implementation docs

Read `docs/CODEMAPS/current-implementation.md` when a task touches pipeline flow, API/auth, storage, integrations, deployment, or frontend behavior; follow its linked detail map for that branch. Treat source/config/tests as the final source of truth when the document and repository disagree.

## Key Conventions

- Responses in **Traditional Chinese**
- Branch/change names use **kebab-case** (e.g., `add-user-auth`)
- **AGENTS.md is the single source** for project instructions; `CLAUDE.md` is a symlink to it — do not duplicate
- Resolve material ambiguity using the current runtime’s available clarification tools; preserve prior user decisions

## Enforced rules

Each rule is paired with what fails when it is broken. A rule with no enforcer does not belong here: enforce it first, and drop the row once the mistake cannot happen.

| Rule | Enforced by |
|---|---|
| A test is never skipped for a missing environment; it lives in the group whose environment it needs | `tests/scripts/run_python_tests.py` (pre-push, CI `scripts-checks` and `backend` shell group) fails on any skip |
| Tests add no new import of a private name from `ccas.parser.banks.*`; assert on `parse()` output | `backend/tests/unit/parser/test_private_bank_import_ratchet.py` (baseline may only shrink) |
| One parser's failure never stops later parsers in the rules gate, and each attempt keeps its log level | `backend/tests/unit/parser/test_rules_gate_isolation.py` |
| Gate, parser, and ingestor decisions read typed values, not exception message text | Types: `RulesAttempt.can_parse`, `ZeroBalance`, `QualityFinding.blocking`, `DueDateNotFoundError`, `FetchLinkExpiredError`, `FetchCredentialError`; `backend/tests/unit/parser/test_no_message_text_decisions.py` fails on `.message` reads or exception-string comparisons/prefix checks across `ccas.parser` and `ccas.ingestor` |
| A migration that rebuilds a table recreates its triggers; a new trigger is added to the pinned list | `backend/tests/unit/storage/test_restore_updated_at_migration.py` fails when the trigger names and tables at head differ from its list, or a trigger lacks the `updated_at` guard clause |
| Every new column on `Bill`/`Transaction` and every child table referencing `bills`/`transactions` is explicitly classified for force re-parse | `backend/tests/unit/parser/test_reparse_schema_contract.py` fails on any unclassified column or FK child table and names `ccas.parser.staging` |
| `ccas.shared` never imports higher packages, and `ccas.{services,classifier,api}` never import `ccas.parser` | `backend/tests/unit/shared/test_layering.py` scans every file in those packages and directs shared domain types to `ccas.shared` |
| Live docs never reference retired `/opsx:*` slash commands (use `/openspec-*`) | `scripts/check_docs.py` (pre-push and CI `docs-check`) rejects retired commands outside dated records |
| A push needs `backend/.venv` and `frontend/node_modules` | `scripts/pre-push.sh` refuses and names `scripts/bootstrap-worktree.sh` |

## Skills & External Deps

Skills come from installed Claude plugin manifests (dhpk, codex, …), and OpenSpec skills from the global install (`~/.agents/skills/openspec*`), surfaced at runtime — they are **not** vendored in this repo. Agent client directories such as `.claude/`, `.codex/`, `.cursor/`, `.gemini/`, `.agents/`, and `.agent/` are local-only and intentionally ignored.

Do not vendor or manually sync installed skills or their lock files. Project instructions belong in the root `AGENTS.md` and versioned `docs/`.

## Code navigation

When exploring code, assessing symbol changes, or preparing a commit, follow
[code navigation and phase isolation](docs/agents/code-navigation.md) for the
GitNexus impact/review gates, evidence reporting, and worktree guidance.

## Codex notes

- Codex has **skills only** (no slash commands directory).
- Codex skills are supplied by the runtime skill catalog and local installer; `.codex/skills/` is not a repository source directory. Do not infer skill availability from a path that is absent from the checkout.
- Do not vendor or manually sync ECC reference skills (`everything-claude-code`), `openspec`, `codex`, or `pyright-lsp`. Claude-only ECC/reference skills are not additional entries under the repository.
- Tool availability comes from the current runtime.
- For code exploration use `cx`. Reference: `~/.claude/CX.md` (global, all projects).
