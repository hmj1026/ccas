#!/usr/bin/env bash
# Exercise the pre-push ref filter in a disposable repository.
# Ref-only pushes (branch deletions, tags on already-pushed commits) skip the
# full check suite; anything that can carry new commits still runs it.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$ROOT/tests/scripts/lib/git_isolation.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
cp "$ROOT/scripts/pre-push.sh" "$TMP/hook.sh"
mkdir -p "$TMP/repo/scripts" "$TMP/repo/tests/scripts" "$TMP/repo/backend/.venv" "$TMP/bin"
ZERO=0000000000000000000000000000000000000000
SKIP_MSG='pre-push: ref-only push; skipping checks'

cd "$TMP"
git init -q --bare origin.git
git init -q repo
cd repo
git config user.name Test
git config user.email test@example.test
cat > tests/scripts/test_fixture.py <<'PY'
import unittest


class FixtureTest(unittest.TestCase):
    def test_setup(self):
        self.assertTrue(True)
PY
cat > scripts/check_docs.py <<'PY'
import sys
sys.exit(0)
PY
for script in check-env-sync.sh check-csp-sync.sh sync-docker-image-assets.sh; do
    printf '#!/usr/bin/env bash\nexit 0\n' > "scripts/$script"
    chmod +x "scripts/$script"
done
cat > "$TMP/bin/uv" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$HOOK_LOG"
SH
chmod +x "$TMP/bin/uv"
cat > scripts/dev-test.sh <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SUITE_LOG"
SH
chmod +x scripts/dev-test.sh
git commit -q --allow-empty -m pushed
git remote add origin "$TMP/origin.git"
git -c core.hooksPath=/dev/null push -q origin HEAD:refs/heads/master
git fetch -q origin
PUSHED="$(git rev-parse HEAD)"
git tag -a v1 -m v1
git commit -q --allow-empty -m local-only
LOCAL="$(git rev-parse HEAD)"
git tag -a v2 -m v2

run_hook() {
    printf '%s\n' "$@" | RUN_BACKEND="${RUN_BACKEND_TEST:-0}" RUN_FRONTEND=0 \
        HOOK_LOG="$TMP/hook.log" SUITE_LOG="$TMP/suites.log" PATH="$TMP/bin:$PATH" \
        bash "$TMP/hook.sh" > "$TMP/output" 2>&1
}

expect_skip() {
    local label="$1"; shift
    if ! run_hook "$@" || ! grep -Fxq "$SKIP_MSG" "$TMP/output"; then
        echo "FAIL: $label must skip checks" >&2; cat "$TMP/output" >&2; exit 1
    fi
}

expect_checks() {
    local label="$1"; shift
    : > "$TMP/suites.log"
    : > "$TMP/hook.log"
    run_hook "$@" || true
    if grep -Fxq "$SKIP_MSG" "$TMP/output"; then
        echo "FAIL: $label must run checks" >&2; exit 1
    fi
    if [ -s "$TMP/suites.log" ] || [ -s "$TMP/hook.log" ]; then
        echo "FAIL: $label must respect RUN_BACKEND=0" >&2; cat "$TMP/output" >&2; exit 1
    fi
}

expect_skip 'branch deletion' "(delete) $ZERO refs/heads/old $PUSHED"
expect_skip 'tag on pushed commit' "refs/tags/v1 $(git rev-parse v1) refs/tags/v1 $ZERO"
expect_skip 'deletion + pushed tag' \
    "(delete) $ZERO refs/heads/old $PUSHED" \
    "refs/tags/v1 $(git rev-parse v1) refs/tags/v1 $ZERO"
expect_checks 'branch push' "refs/heads/master $LOCAL refs/heads/master $PUSHED"
expect_checks 'tag on unpushed commit' "refs/tags/v2 $(git rev-parse v2) refs/tags/v2 $ZERO"
expect_checks 'deletion + branch push' \
    "(delete) $ZERO refs/heads/old $PUSHED" \
    "refs/heads/master $LOCAL refs/heads/master $PUSHED"
expect_checks 'empty ref list' ''

expect_suite_call() {
    local label="$1" expected="$2"; shift 2
    : > "$TMP/suites.log"
    if ! RUN_BACKEND_TEST=1 run_hook "$@" || ! grep -Fxq -- "$expected" "$TMP/suites.log"; then
        echo "FAIL: $label must call the expected backend suite selection" >&2
        cat "$TMP/output" "$TMP/suites.log" >&2
        exit 1
    fi
    if [ "$(wc -l < "$TMP/suites.log")" -ne 1 ]; then
        echo "FAIL: $label must invoke the backend test entry point once" >&2
        cat "$TMP/suites.log" >&2
        exit 1
    fi
}

mkdir -p backend
printf 'backend change\n' > backend/change.py
git add backend/change.py
git -c core.hooksPath=/dev/null commit -qm backend-change
BACKEND_LOCAL="$(git rev-parse HEAD)"

git checkout -q -b frontend-only "$PUSHED"
mkdir -p frontend
printf 'frontend change\n' > frontend/change.ts
git add frontend/change.ts
git -c core.hooksPath=/dev/null commit -qm frontend-change
FRONTEND_LOCAL="$(git rev-parse HEAD)"

git checkout -q -b docs-only "$PUSHED"
printf 'docs change\n' > README.md
git add README.md
git -c core.hooksPath=/dev/null commit -qm docs-change
DOCS_LOCAL="$(git rev-parse HEAD)"

expect_suite_call 'backend change' '--ci' \
    "refs/heads/master $BACKEND_LOCAL refs/heads/master $PUSHED"
expect_suite_call 'frontend-only change' '--ci --suite unit' \
    "refs/heads/frontend-only $FRONTEND_LOCAL refs/heads/frontend-only $PUSHED"
expect_suite_call 'docs-only change' '--ci --suite unit' \
    "refs/heads/docs-only $DOCS_LOCAL refs/heads/docs-only $PUSHED"
expect_suite_call 'new branch without upstream' '--ci' \
    "refs/heads/docs-only $DOCS_LOCAL refs/heads/new-feature $ZERO"
expect_suite_call 'undeterminable empty ref list' '--ci' ''

# git exports GIT_DIR to hooks run from a linked worktree. If the hook passes it
# on, the fixture repositories of the script tests (git init / config / commit
# in a temp dir) operate on the real repository instead.
mkdir -p scripts
printf '%s\n' \
    'import os, pathlib, sys' \
    'pathlib.Path(sys.argv[2], "child-git-dir").write_text(os.environ.get("GIT_DIR", ""))' \
    'sys.exit(1)' > scripts/check_docs.py
printf '%s\n' "refs/heads/master $LOCAL refs/heads/master $PUSHED" \
    | GIT_DIR="$TMP/repo/.git" RUN_BACKEND=0 RUN_FRONTEND=0 bash "$TMP/hook.sh" > "$TMP/output" 2>&1 || true
if [ ! -f child-git-dir ] || [ -s child-git-dir ]; then
    echo "FAIL: hook must not pass GIT_DIR on to its checks" >&2; cat "$TMP/output" >&2; exit 1
fi
echo 'PASS: pre-push selects backend suites from pushed changes and ref-only pushes skip checks'
