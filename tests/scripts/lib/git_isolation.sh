# shellcheck shell=bash
# Keep fixture repositories independent of caller Git config and hook env.
# Resolve through the checkout root so even an invalid inherited GIT_DIR works.
_git_isolation_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd -P)" || {
    printf '%s\n' 'git isolation: cannot resolve the checkout root' >&2
    return 1
}
export GIT_CONFIG_GLOBAL=/dev/null
export GIT_CONFIG_NOSYSTEM=1

if ! _git_isolation_vars="$(git -C "$_git_isolation_root" rev-parse --local-env-vars 2>/dev/null)"; then
    printf 'git isolation: cannot list repository-local Git variables from %s\n' \
        "$_git_isolation_root" >&2
    return 1
fi
if [[ -z "$_git_isolation_vars" ]]; then
    printf 'git isolation: Git returned no repository-local variables for %s\n' \
        "$_git_isolation_root" >&2
    return 1
fi

while IFS= read -r _git_isolation_var; do
    if [[ -z "$_git_isolation_var" ]]; then
        continue
    fi
    if ! unset "$_git_isolation_var"; then
        printf 'git isolation: could not unset repository-local Git variable %s\n' \
            "$_git_isolation_var" >&2
        return 1
    fi
done <<< "$_git_isolation_vars"
unset _git_isolation_root _git_isolation_vars _git_isolation_var
