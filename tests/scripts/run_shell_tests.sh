#!/usr/bin/env bash
# Run every tests/scripts/test_*.sh in one group, so a new test file is picked
# up by CI without editing the workflow.
#
# Usage: bash tests/scripts/run_shell_tests.sh <standalone|backend>
#
#   backend     files containing the marker line "# requires-backend-env":
#               they call `uv run` against the backend project and need its
#               dependencies installed.
#   standalone  every other test_*.sh; needs only bash, git and python3.
#
# The standalone group runs in a throwaway copy of the checkout (tracked and new
# files, no ignored ones), so a test that writes to its root cannot reach the
# real .env or data. The backend group needs backend/.venv and runs in place.
#
# Every test_*.sh belongs to exactly one group. All tests in the group run;
# the script exits 1 and names the failing files if any of them fails.
set -euo pipefail

GROUP="${1:-}"
case "$GROUP" in
    standalone | backend) ;;
    *)
        echo "ERROR: usage: run_shell_tests.sh <standalone|backend> (got '${GROUP}')" >&2
        exit 2
        ;;
esac

TESTS_DIR="${SHELL_TESTS_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
if [ -z "${SHELL_TESTS_DIR:-}" ] && [ "$GROUP" = standalone ]; then
    CHECKOUT="$(cd "$TESTS_DIR/../.." && pwd)"
    COPY="$(mktemp -d)"
    trap 'rm -rf "$COPY"' EXIT
    git -C "$CHECKOUT" ls-files -z --cached --others --exclude-standard \
        | python3 "$TESTS_DIR/lib/copy_files.py" "$CHECKOUT" "$COPY"
    TESTS_DIR="$COPY/tests/scripts"
fi
MARKER='^# requires-backend-env$'

selected=()
for test_file in "$TESTS_DIR"/test_*.sh; do
    [ -f "$test_file" ] || continue
    if grep -Eq "$MARKER" "$test_file"; then
        file_group=backend
    else
        file_group=standalone
    fi
    if [ "$file_group" = "$GROUP" ]; then
        selected+=("$test_file")
    fi
done

if [ "${#selected[@]}" -eq 0 ]; then
    echo "ERROR: no test_*.sh in group '$GROUP' under $TESTS_DIR" >&2
    exit 1
fi

failed=()
for test_file in "${selected[@]}"; do
    name="$(basename "$test_file")"
    echo "=== $name ==="
    if ! bash "$test_file"; then
        failed+=("$name")
    fi
done

if [ "${#failed[@]}" -gt 0 ]; then
    echo "ERROR: ${#failed[@]} of ${#selected[@]} shell tests failed in group '$GROUP': ${failed[*]}" >&2
    exit 1
fi

echo "All ${#selected[@]} shell tests passed in group '$GROUP'."
