#!/usr/bin/env bash
# Run pytest locally (developer workflow, no Docker required).
# Tests use in-memory SQLite — no tesseract or Redis needed.
# Usage: ./scripts/dev-test.sh [pytest args...]
#        ./scripts/dev-test.sh --ci [--suite unit|integration|e2e]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ "${1:-}" != "--ci" ]]; then
    cd "$SCRIPT_DIR/../backend"
    exec uv run pytest "$@"
fi

shift
suite="all"
if (($#)); then
    if [[ "$1" != "--suite" || $# -ne 2 ]]; then
        echo "Usage: ./scripts/dev-test.sh --ci [--suite unit|integration|e2e]" >&2
        exit 2
    fi
    suite="$2"
fi

run_suite() {
    local name="$1" status
    local -a pytest_args

    case "$name" in
        unit)
            pytest_args=(tests/unit/ -m "not live_fubon and not captcha_model" \
                --cov --cov-report=term-missing --cov-fail-under=80)
            ;;
        integration)
            pytest_args=(tests/integration/ --timeout=120 \
                --cov=src/ccas/api/routers --cov-report=term-missing --cov-fail-under=50)
            ;;
        e2e)
            pytest_args=(tests/e2e/ -v --timeout=120)
            ;;
        *)
            echo "Unknown CI suite: ${name}." >&2
            return 2
            ;;
    esac

    echo "=== Backend ${name} suite ==="
    if uv run pytest "${pytest_args[@]}"; then
        return 0
    else
        status=$?
        echo "ERROR: backend ${name} suite failed (exit code ${status})" >&2
        return "$status"
    fi
}

cd "$SCRIPT_DIR/../backend"
case "$suite" in
    all)
        for name in unit integration e2e; do
            run_suite "$name" || exit $?
        done
        ;;
    unit|integration|e2e)
        run_suite "$suite" || exit $?
        ;;
    *)
        echo "Unknown CI suite: ${suite}; choose unit, integration, or e2e." >&2
        exit 2
        ;;
esac
