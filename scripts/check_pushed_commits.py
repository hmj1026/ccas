#!/usr/bin/env python3
"""Check the branch and the new commits of a push.

Usage: python3 scripts/check_pushed_commits.py <refs-file>

<refs-file> holds git's pre-push stdin lines:
<local ref> <local sha> <remote ref> <remote sha>. Checked, per pushed branch:

  - a new branch name is kebab-case;
  - the branch carries no commit that is on origin/master but not on
    origin/develop. `master` is one merge commit ahead after every release, so
    a worktree started from the default branch would add those to the PR;
  - each commit that is on no remote yet has a Conventional Commits subject and
    a body. Merge commits and git's own revert commits are exempt.
"""

from pathlib import Path
import re
import subprocess
import sys

TYPES = ("feat", "fix", "refactor", "docs", "test", "chore", "perf", "ci")
SUBJECT_RE = re.compile(rf"^(?:{'|'.join(TYPES)})(?:\([^)]+\))?!?: \S")
_KEBAB = r"[a-z0-9]+(?:[-.][a-z0-9]+)*"
BRANCH_RE = re.compile(rf"^{_KEBAB}(?:/{_KEBAB})*$")
TRAILER_RE = re.compile(r"^[A-Za-z-]+-[Bb]y: ")
LONG_LIVED = frozenset({"develop", "master"})
HEADS = "refs/heads/"


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


def ref_exists(root, ref):
    return subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=root, capture_output=True,
    ).returncode == 0


def has_body(body):
    return any(
        line.strip() and not TRAILER_RE.match(line) for line in body.splitlines()
    )


def branch_errors(root, branch, sha, is_new):
    if branch in LONG_LIVED:
        return
    if is_new and not BRANCH_RE.match(branch):
        yield (f"branch '{branch}' is not kebab-case; rename it, for example:"
               " git branch -m add-user-auth")
    if not all(ref_exists(root, f"origin/{name}") for name in LONG_LIVED):
        return
    master_only = set(git(root, "rev-list", "origin/master", "^origin/develop").split())
    if master_only & set(git(root, "rev-list", sha, "^origin/develop").split()):
        yield (f"branch '{branch}' was started from master, but pull requests"
               " target develop. Fix: git rebase --onto origin/develop"
               f" origin/master {branch}")


def commit_errors(root, sha):
    for commit in git(root, "rev-list", "--no-merges", sha, "--not", "--remotes").split():
        subject, _, body = git(root, "show", "-s", "--format=%B", commit).partition("\n")
        if subject.startswith('Revert "'):
            continue
        if not SUBJECT_RE.match(subject):
            yield (f"{commit[:9]} '{subject}': subject must be '<type>: <description>'"
                   f" with type one of {', '.join(TYPES)}")
        if not has_body(body):
            yield (f"{commit[:9]} '{subject}': no body. Say why the change was"
                   " needed: git commit --amend, or git rebase -i with 'reword'")


def check(root, refs):
    errors = []
    for line in refs.splitlines():
        if not line.strip():
            continue
        _local_ref, local_sha, remote_ref, remote_sha = line.split()
        if not local_sha.strip("0"):
            continue  # deletion
        if remote_ref.startswith(HEADS):
            branch = remote_ref[len(HEADS):]
            errors += branch_errors(root, branch, local_sha, not remote_sha.strip("0"))
        errors += commit_errors(root, local_sha)
    return list(dict.fromkeys(errors))


def main(argv):
    if len(argv) != 2:
        print("ERROR: usage: check_pushed_commits.py <refs-file>", file=sys.stderr)
        return 2
    errors = check(Path.cwd(), Path(argv[1]).read_text(encoding="utf-8"))
    for error in errors:
        print(f"ERROR: {error}", file=sys.stderr)
    print(f"Pushed commits: {'FAIL' if errors else 'PASS'}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
