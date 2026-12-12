#!/usr/bin/env bash
# requires-backend-env
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT/backend"
uv run python -m unittest discover -s ../tests/scripts -p 'test_parse_snapshot.py' -k GateSnapshot