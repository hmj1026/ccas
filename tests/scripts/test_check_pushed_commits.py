"""Behavioral checks for the branch and commit rules of a push."""

import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
ZERO = "0" * 40


def load():
    path = ROOT / "scripts" / "check_pushed_commits.py"
    spec = importlib.util.spec_from_file_location("check_pushed_commits", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture_git_env():
    """Environment without the variables that bind git to a repository (GIT_DIR)."""
    bound = subprocess.check_output(["git", "rev-parse", "--local-env-vars"], text=True).split()
    return {name: value for name, value in os.environ.items() if name not in bound}


class PushedCommitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q", "-b", "develop")
        self.git("config", "user.email", "test@example.test")
        self.git("config", "user.name", "Test")
        self.commit("chore: start\n\nFixture base.")
        self.git("update-ref", "refs/remotes/origin/develop", "HEAD")
        # A release leaves master one merge commit ahead of develop.
        self.git("switch", "-q", "-c", "master")
        self.commit("Merge pull request #1 from develop")
        self.git("update-ref", "refs/remotes/origin/master", "HEAD")
        self.git("switch", "-q", "develop")

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.root, text=True, env=fixture_git_env())

    def commit(self, message):
        self.git("-c", "core.hooksPath=/dev/null", "commit", "-q", "--allow-empty", "-m", message)

    def push(self, branch, remote_sha=ZERO):
        sha = self.git("rev-parse", "HEAD").strip()
        ref = f"refs/heads/{branch}"
        return load().check(self.root, f"{ref} {sha} {ref} {remote_sha}\n")

    def test_conventional_commit_with_a_reason_on_a_develop_branch_passes(self):
        self.commit("fix(parser): read the date\n\nThe label is a bitmap.")
        self.assertEqual(self.push("fix/read-the-date"), [])

    def test_subject_only_commit_is_rejected(self):
        self.commit("fix: read the date")
        errors = self.push("read-the-date")
        self.assertEqual(len(errors), 1)
        self.assertIn("no body", errors[0])

    def test_attribution_trailer_does_not_count_as_a_body(self):
        self.commit("fix: read the date\n\nCo-Authored-By: Someone <a@example.test>")
        self.assertIn("no body", self.push("read-the-date")[0])

    def test_free_form_subject_is_rejected(self):
        self.commit("Read the date\n\nThe label is a bitmap.")
        self.assertIn("subject must be", self.push("read-the-date")[0])

    def test_revert_commit_is_exempt(self):
        self.commit('Revert "fix: read the date"')
        self.assertEqual(self.push("revert-read-the-date"), [])

    def test_commits_already_on_a_remote_are_not_checked_again(self):
        self.commit("old subject-only commit")
        self.git("update-ref", "refs/remotes/origin/develop", "HEAD")
        self.commit("fix: read the date\n\nThe label is a bitmap.")
        self.assertEqual(self.push("read-the-date"), [])

    def test_branch_started_from_master_is_rejected_with_the_rebase_command(self):
        self.git("switch", "-q", "-c", "from-master", "master")
        self.commit("fix: read the date\n\nThe label is a bitmap.")
        errors = self.push("from-master")
        self.assertEqual(len(errors), 1)
        command = "git rebase --onto origin/develop origin/master from-master"
        self.assertIn(command, errors[0])
        self.git(*command.split()[1:])
        self.assertEqual(self.push("from-master"), [])

    def test_only_new_branches_need_a_kebab_case_name(self):
        self.commit("fix: read the date\n\nThe label is a bitmap.")
        self.assertIn("kebab-case", self.push("Read_The_Date")[0])
        self.assertEqual(self.push("Read_The_Date", remote_sha="1" * 40), [])

    def test_deletion_is_not_checked(self):
        line = f"(delete) {ZERO} refs/heads/Old_Name {'1' * 40}\n"
        self.assertEqual(load().check(self.root, line), [])


if __name__ == "__main__":
    unittest.main()
