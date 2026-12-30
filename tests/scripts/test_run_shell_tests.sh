#!/usr/bin/env bash
# Tests for tests/scripts/run_shell_tests.sh: every test_*.sh in the directory
# lands in exactly one group, a failing test fails the run by name, and a
# group that selects nothing is an error.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
RUNNER="$ROOT/tests/scripts/run_shell_tests.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

mkdir -p "$TMP/tests" "$TMP/empty"
cat > "$TMP/tests/test_plain.sh" <<'SH'
#!/usr/bin/env bash
echo plain >> "$RUN_LOG"
SH
# Written with printf so this file does not itself carry the marker line.
printf '#!/usr/bin/env bash\n# %s\necho backend >> "$RUN_LOG"\n' 'requires-backend-env' \
    > "$TMP/tests/test_needs_backend.sh"
cat > "$TMP/tests/helper.sh" <<'SH'
#!/usr/bin/env bash
echo helper >> "$RUN_LOG"
SH

run_group() {
    : > "$TMP/run.log"
    SHELL_TESTS_DIR="$1" RUN_LOG="$TMP/run.log" bash "$RUNNER" "$2" > "$TMP/output" 2>&1
}

expect_log() {
    local label="$1" expected="$2"
    if [ "$(cat "$TMP/run.log")" != "$expected" ]; then
        echo "FAIL: $label" >&2
        cat "$TMP/output" "$TMP/run.log" >&2
        exit 1
    fi
}

if ! run_group "$TMP/tests" standalone; then
    echo 'FAIL: standalone group must pass' >&2; cat "$TMP/output" >&2; exit 1
fi
expect_log 'standalone group runs only unmarked test_*.sh files' 'plain'

if ! run_group "$TMP/tests" backend; then
    echo 'FAIL: backend group must pass' >&2; cat "$TMP/output" >&2; exit 1
fi
expect_log 'backend group runs only marked test_*.sh files' 'backend'

cat > "$TMP/tests/test_broken.sh" <<'SH'
#!/usr/bin/env bash
echo broken >> "$RUN_LOG"
exit 3
SH
cat > "$TMP/tests/test_zz_after_broken.sh" <<'SH'
#!/usr/bin/env bash
echo after >> "$RUN_LOG"
SH
if run_group "$TMP/tests" standalone; then
    echo 'FAIL: a failing test must fail the run' >&2; cat "$TMP/output" >&2; exit 1
fi
if ! grep -Fq 'test_broken.sh' "$TMP/output"; then
    echo 'FAIL: the failure summary must name the failing test' >&2
    cat "$TMP/output" >&2; exit 1
fi
expect_log 'the remaining tests still run after a failure' "$(printf 'broken\nplain\nafter')"

if run_group "$TMP/empty" standalone; then
    echo 'FAIL: a group with no tests must fail' >&2; cat "$TMP/output" >&2; exit 1
fi

if run_group "$TMP/tests" nonsense; then
    echo 'FAIL: an unknown group must fail' >&2; cat "$TMP/output" >&2; exit 1
fi

# Without SHELL_TESTS_DIR the group runs in a copy: a test that writes to its
# root, as test_host_services.sh once did, must leave the checkout's file alone.
FIXTURE="$TMP/checkout"
mkdir -p "$FIXTURE/tests/scripts/lib"
cp "$RUNNER" "$FIXTURE/tests/scripts/"
cp "$ROOT/tests/scripts/lib/copy_files.py" "$FIXTURE/tests/scripts/lib/"
git init -q "$FIXTURE"
echo 'settings.local' > "$FIXTURE/.gitignore"
echo real > "$FIXTURE/settings.local"
echo new > "$FIXTURE/uncommitted.txt"
cat > "$FIXTURE/tests/scripts/test_writes_to_root.sh" <<'SH'
#!/usr/bin/env bash
set -e
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cat "$root/uncommitted.txt" >> "$RUN_LOG"
[ ! -e "$root/settings.local" ]
echo overwritten > "$root/settings.local"
SH
: > "$TMP/run.log"
if ! RUN_LOG="$TMP/run.log" bash "$FIXTURE/tests/scripts/run_shell_tests.sh" standalone \
    > "$TMP/output" 2>&1; then
    echo 'FAIL: the standalone group must pass in its copy' >&2; cat "$TMP/output" >&2; exit 1
fi
expect_log 'the copy holds uncommitted files' 'new'
if [ "$(cat "$FIXTURE/settings.local")" != real ]; then
    echo 'FAIL: a standalone test changed a file of the real checkout' >&2; exit 1
fi

echo 'PASS: shell test runner groups by marker, names failures, rejects empty or unknown groups, and protects the checkout'
