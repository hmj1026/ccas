"""Behavioral checks for the documentation lane and its aggregate gate."""

import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture_git_env():
    """Environment for fixture repositories, without the variables that bind git to a repository.

    A git hook run from a linked worktree inherits GIT_DIR; with it set, `git init`,
    `git config` and `git commit` in a temp dir act on the real repository.
    """
    bound = subprocess.check_output(["git", "rev-parse", "--local-env-vars"], text=True).split()
    return {name: value for name, value in os.environ.items() if name not in bound}


class FixtureGitEnvTests(unittest.TestCase):
    def test_fixture_commits_stay_out_of_the_repository_named_by_git_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            victim = Path(tmp) / "victim.git"
            subprocess.check_call(["git", "init", "-q", "--bare", str(victim)], env=fixture_git_env())
            with mock.patch.dict(os.environ, {"GIT_DIR": str(victim)}):
                fixture = PlanTests("test_only_documentation_uses_light_lane")
                fixture.setUp()
                fixture.doCleanups()
            refs = subprocess.check_output(
                ["git", "--git-dir", str(victim), "for-each-ref"], text=True, env=fixture_git_env())
            self.assertEqual(refs, "")


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.test")
        self.git("config", "user.name", "Test")
        (self.root / "README.md").write_text("initial\n")
        self.commit()
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.root, text=True, env=fixture_git_env())

    def commit(self):
        self.git("add", ".")
        self.git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "fixture")

    def plan(self):
        return load("ci_plan").classify(self.root, self.base, "HEAD")

    def test_only_documentation_uses_light_lane(self):
        with self.subTest("readme edit"):
            (self.root / "README.md").write_text("updated\n")
            self.commit()
            self.assertTrue(self.plan()["docs_only"])

        with self.subTest("changelog only"):
            self.git("reset", "--hard", self.base)
            (self.root / "CHANGELOG.md").write_text("# Changelog\n")
            self.commit()
            self.assertTrue(self.plan()["docs_only"])

        with self.subTest("rename between allowed docs"):
            self.git("reset", "--hard", self.base)
            (self.root / "docs").mkdir(exist_ok=True)
            self.git("mv", "README.md", "docs/README.md")
            self.commit()
            self.assertTrue(self.plan()["docs_only"])

    def test_code_config_unknown_and_symlink_fail_closed(self):
        for filename in ["app.py", ".github/workflows/ci.yaml", "unknown.md"]:
            with self.subTest(filename=filename):
                p = self.root / filename
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("change\n")
                self.commit()
                self.assertFalse(self.plan()["docs_only"])
        self.git("reset", "--hard", self.base)
        (self.root / "README.md").unlink()
        (self.root / "README.md").symlink_to("outside")
        self.commit()
        self.assertFalse(self.plan()["docs_only"])

    def test_rename_from_code_to_docs_is_full(self):
        (self.root / "app.py").write_text("code\n")
        self.commit()
        self.base = self.git("rev-parse", "HEAD").strip()
        self.git("mv", "app.py", "GLOSSARY.md")
        self.commit()
        self.assertFalse(self.plan()["docs_only"])

    def test_missing_base_and_empty_diff_are_full(self):
        self.assertFalse(self.plan()["docs_only"])
        self.base = "0" * 40
        self.assertFalse(self.plan()["docs_only"])

    def test_document_rename_detects_stale_links_in_unchanged_docs(self):
        (self.root / "GLOSSARY.md").write_text("terms\n")
        (self.root / "README.md").write_text("[terms](GLOSSARY.md)\n")
        self.commit()
        self.base = self.git("rev-parse", "HEAD").strip()
        self.git("mv", "GLOSSARY.md", "docs.md")
        self.commit()
        errors = load("check_docs").check(self.root)
        self.assertTrue(any("GLOSSARY.md" in error for error in errors))

    def test_valid_links_resolve_spaces_fragments_parens_and_ignore_examples(self):
        (self.root / "docs").mkdir()
        (self.root / "docs" / "with space.md").write_text("# Terms\n")
        (self.root / "terms(v2).md").write_text("# Terms\n")
        (self.root / "README.md").write_text(
            "[terms](<docs/with space.md#terms>)\n"
            "[external](https://example.test/missing)\n"
            "[parens](terms(v2).md)\n"
            r"[escaped](terms\(v2\).md)" + "\n"
            "Use `[example](missing.md)` as syntax.\n"
            "Use ``[example](also-missing.md)`` with double ticks.\n"
            "```md\n[example](not-real.md)\n```\n"
        )
        self.commit()
        self.assertEqual(load("check_docs").check(self.root), [])

    def test_symlinks_accept_tracked_in_repo_and_reject_unsafe_targets(self):
        with self.subTest("tracked in-repo symlink accepted"):
            (self.root / "AGENTS.md").write_text("[readme](README.md)\n")
            (self.root / "CLAUDE.md").symlink_to("AGENTS.md")
            self.commit()
            self.assertEqual(load("check_docs").check(self.root), [])

        with self.subTest("outside target rejected"):
            self.git("reset", "--hard", self.base)
            (self.root / "README.md").unlink()
            (self.root / "README.md").symlink_to("/etc/passwd")
            self.commit()
            self.assertTrue(any("symlink" in error for error in load("check_docs").check(self.root)))

        with self.subTest("missing, dir, and untracked targets rejected"):
            self.git("reset", "--hard", self.base)
            (self.root / "docs").mkdir()
            (self.root / "docs" / "guide.md").write_text("guide\n")
            (self.root / "missing.md").symlink_to("nowhere.md")
            (self.root / "dir.md").symlink_to("docs")
            self.commit()
            (self.root / "untracked-target.md").write_text("local\n")
            (self.root / "untracked.md").symlink_to("untracked-target.md")
            self.git("add", "untracked.md")
            self.git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "link")
            errors = load("check_docs").check(self.root)
            for name in ["missing.md", "dir.md", "untracked.md"]:
                with self.subTest(name=name):
                    self.assertTrue(any(error.startswith(f"{name}: symlink") for error in errors))

    def test_retired_opsx_command_rejected_in_live_docs_only(self):
        (self.root / "docs").mkdir()
        (self.root / "docs" / "guide.md").write_text("Run `/opsx:archive` when done.\n")
        (self.root / "CHANGELOG.md").write_text("Old note mentioning `/opsx:archive`.\n")
        archive = self.root / "openspec" / "changes" / "archive" / "old"
        archive.mkdir(parents=True)
        (archive / "tasks.md").write_text("Used `/opsx:apply`.\n")
        self.commit()
        errors = load("check_docs").check(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("docs/guide.md:1", errors[0])
        self.assertIn("/openspec-*", errors[0])

    def test_stale_repository_path_is_rejected_in_agent_docs_only(self):
        (self.root / ".gitignore").write_text("data/\n")
        (self.root / "scripts").mkdir()
        (self.root / "scripts" / "run.sh").write_text("true\n")
        (self.root / "AGENTS.md").write_text(
            "Run `./scripts/run.sh` in `scripts/`; it fills `backend/data/out`.\n"
            "Then run `./scripts/gone.sh --update` on `backend/{a,b}/x.py`.\n"
        )
        (self.root / "README.md").write_text("Create `config/banks.yaml`.\n")
        self.commit()
        errors = load("check_docs").check(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("AGENTS.md:2: path does not exist: scripts/gone.sh", errors[0])

    def test_claude_md_must_stay_a_symlink_to_agents_md(self):
        (self.root / "AGENTS.md").write_text("rules\n")
        (self.root / "CLAUDE.md").write_text("a second copy of the rules\n")
        self.commit()
        errors = load("check_docs").check(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("ln -sf AGENTS.md CLAUDE.md", errors[0])


class GateTests(unittest.TestCase):
    def test_gate_requires_all_expected_results(self):
        module = load("ci_plan")
        needs = {name: {"result": "success"} for name in module.CODE_JOBS}
        needs.update({"plan": {"result": "success", "outputs": {"docs_only": "false"}},
                      "docs-check": {"result": "success"},
                      "scripts-checks": {"result": "success"}})
        self.assertTrue(module.gate(needs))
        needs["backend-test"]["result"] = "skipped"
        self.assertFalse(module.gate(needs))
        needs["plan"]["outputs"]["docs_only"] = "true"
        for name in module.CODE_JOBS:
            needs[name]["result"] = "skipped"
        self.assertTrue(module.gate(needs))
        needs["docs-check"]["result"] = "failure"
        self.assertFalse(module.gate(needs))
        self.assertFalse(module.gate({}))


if __name__ == "__main__":
    unittest.main()
