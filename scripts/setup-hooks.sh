#!/usr/bin/env bash
set -euo pipefail

HOOKS_DIR="$(git rev-parse --git-path hooks)"
mkdir -p "$HOOKS_DIR"

install_hook() {
    local hook="$1"
    local hook_path="$HOOKS_DIR/$hook"

    rm -f "$hook_path"
    cat > "$hook_path" <<EOF
#!/usr/bin/env bash
set -euo pipefail

HOOK_ROOT="\$(git rev-parse --show-toplevel)"
HOOK_SCRIPT="\$HOOK_ROOT/scripts/$hook.sh"
if [[ ! -f "\$HOOK_SCRIPT" ]]; then
    echo "$hook: hook script not found: \$HOOK_SCRIPT" >&2
    exit 1
fi
exec "\$HOOK_SCRIPT" "\$@"
EOF
    chmod +x "$hook_path"
    echo "$hook hook installed"
}

install_hook pre-commit
install_hook pre-push

if ! command -v gitleaks >/dev/null 2>&1; then
    echo ""
    echo "[WARN] gitleaks not found in PATH."
    echo "       The pre-commit hook will SKIP secret scanning until installed."
    echo "       Install with: brew install gitleaks"
fi
