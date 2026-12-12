#!/usr/bin/env bash
# requires-backend-env
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT/backend"
uv run python ../tests/scripts/run_python_tests.py backend