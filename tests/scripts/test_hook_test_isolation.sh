#!/usr/bin/env bash
# Verify hook regression tests ignore hostile Git config and repository env.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
# Deliberately duplicate the helper preamble; this check must not depend on it.
export GIT_CONFIG_GLOBAL=/dev/null
export GIT_CONFIG_NOSYSTEM=1

if ! LOCAL_ENV_VARS="$(git -C "$ROOT" rev-parse --local-env-vars 2>/dev/null)"; then
    echo 'FAIL: cannot list repository-local Git environment variables' >&2
    exit 1
fi
while IFS= read -r var; do
    unset "$var"
done <<< "$LOCAL_ENV_VARS"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
TESTS=(test_pre_push.sh test_pre_commit.sh test_setup_hooks.sh test_post_merge.sh)
FAILURES=0

make_target_repo() {
    local repo="$1"
    mkdir -p "$repo"
    git init -q "$repo"
    git -C "$repo" config user.name 'Isolation Target'
    git -C "$repo" config user.email isolation-target@example.test
    printf 'baseline\n' > "$repo/target.txt"
    git -C "$repo" add target.txt
    git -C "$repo" -c core.hooksPath=/dev/null -c commit.gpgsign=false \
        commit -qm baseline
}

# Snapshot commands run in this clean parent shell, outside the env wrappers below.
snapshot_target() {
    local repo="$1" destination="$2"
    mkdir -p "$destination"
    cp -R "$repo/.git/refs" "$destination/refs"
    cp "$repo/.git/HEAD" "$destination/HEAD"
    if [[ -f "$repo/.git/packed-refs" ]]; then
        cp "$repo/.git/packed-refs" "$destination/packed-refs"
    else
        printf 'absent\n' > "$destination/packed-refs"
    fi
    cp "$repo/.git/index" "$destination/index"
    cp -R "$repo/.git/hooks" "$destination/hooks"
    cp "$repo/.git/config" "$destination/config"
    find "$repo/.git/objects" -type f -print | LC_ALL=C sort \
        > "$destination/object-files"
    git -C "$repo" log --all --format='%H%x00%P%x00%an%x00%ae%x00%s' \
        > "$destination/commit-log"
    GIT_OPTIONAL_LOCKS=0 git -C "$repo" status --porcelain \
        > "$destination/status"
}

compare_target() {
    local before="$1" after="$2" label="$3"
    local changed=0
    if ! diff -r "$before/refs" "$after/refs" >/dev/null || \
        ! cmp -s "$before/HEAD" "$after/HEAD" || \
        ! cmp -s "$before/packed-refs" "$after/packed-refs" || \
        ! cmp -s "$before/index" "$after/index" || \
        ! diff -r "$before/hooks" "$after/hooks" >/dev/null || \
        ! cmp -s "$before/config" "$after/config" || \
        ! cmp -s "$before/object-files" "$after/object-files" || \
        ! cmp -s "$before/commit-log" "$after/commit-log" || \
        ! cmp -s "$before/status" "$after/status"; then
        changed=1
    fi
    if (( changed )); then
        echo "FAIL: $label changed throwaway repository refs, index, hooks, objects, status, commit log, or config" >&2
        diff -ru "$before" "$after" >&2 || true
        FAILURES=$((FAILURES + 1))
        return 1
    fi
    return 0
}

for test_name in "${TESTS[@]}"; do
    hooks_dir="$TMP/hooks-${test_name%.sh}"
    config="$TMP/global-${test_name%.sh}.config"
    mkdir -p "$hooks_dir"
    git config -f "$config" core.hooksPath "$hooks_dir"
    git config -f "$config" commit.gpgsign true

    output="$TMP/${test_name%.sh}.global.output"
    status=0
    env GIT_CONFIG_GLOBAL="$config" GIT_CONFIG_NOSYSTEM=1 \
        bash "$ROOT/tests/scripts/$test_name" > "$output" 2>&1 || status=$?
    global_ok=1
    if (( status != 0 )); then
        echo "FAIL: $test_name under hostile global Git config (exit $status)" >&2
        cat "$output" >&2
        FAILURES=$((FAILURES + 1))
        global_ok=0
    fi
    if [[ -n "$(find "$hooks_dir" -mindepth 1 -print -quit)" ]]; then
        echo "FAIL: $test_name wrote to the hostile hooks directory" >&2
        find "$hooks_dir" -mindepth 1 -print >&2
        FAILURES=$((FAILURES + 1))
        global_ok=0
    fi
    if (( global_ok )); then
        echo "PASS: $test_name under hostile global Git config; hooks directory stayed empty"
    fi

    target="$TMP/target-${test_name%.sh}"
    make_target_repo "$target"
    before="$TMP/${test_name%.sh}.before"
    after="$TMP/${test_name%.sh}.after"
    snapshot_target "$target" "$before"

    output="$TMP/${test_name%.sh}.git-dir.output"
    status=0
    env GIT_DIR="$target/.git" GIT_WORK_TREE="$target" \
        GIT_INDEX_FILE="$target/.git/index" \
        GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
        bash "$ROOT/tests/scripts/$test_name" > "$output" 2>&1 || status=$?
    if (( status != 0 )); then
        echo "FAIL: $test_name under hostile repository Git variables (exit $status)" >&2
        cat "$output" >&2
        FAILURES=$((FAILURES + 1))
    fi
    snapshot_target "$target" "$after"
    target_unchanged=0
    if compare_target "$before" "$after" \
        "$test_name under hostile repository Git variables"; then
        target_unchanged=1
    fi
    if (( status == 0 && target_unchanged )); then
        echo "PASS: $test_name under hostile repository Git variables; throwaway repository stayed unchanged"
    fi

    invalid_git_dir="$TMP/does-not-exist/git-dir"
    if [[ -e "$invalid_git_dir" ]]; then
        echo "FAIL: invalid GIT_DIR unexpectedly exists: $invalid_git_dir" >&2
        FAILURES=$((FAILURES + 1))
        continue
    fi
    output="$TMP/${test_name%.sh}.invalid-git-dir.output"
    status=0
    env GIT_DIR="$invalid_git_dir" GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
        bash "$ROOT/tests/scripts/$test_name" > "$output" 2>&1 || status=$?
    if (( status != 0 )); then
        echo "FAIL: $test_name under invalid GIT_DIR (exit $status)" >&2
        cat "$output" >&2
        FAILURES=$((FAILURES + 1))
    else
        echo "PASS: $test_name under invalid GIT_DIR"
    fi
done

if (( FAILURES > 0 )); then
    echo "FAIL: hook test isolation check found $FAILURES failure(s)"
    exit 1
fi
echo 'PASS: all hook regression tests are isolated from global config and repository Git variables'
