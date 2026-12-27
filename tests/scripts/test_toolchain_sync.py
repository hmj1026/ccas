"""Behavioral checks for scripts/check_toolchain_sync.py (Python, Node, pnpm SSOT)."""

import importlib.util
from pathlib import Path
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
TRACKED = (
    "backend/pyproject.toml",
    "backend/.python-version",
    "backend/Dockerfile",
    "frontend/package.json",
    "frontend/Dockerfile",
    ".github/workflows/ci.yaml",
)


def load_checker():
    spec = importlib.util.spec_from_file_location(
        "check_toolchain_sync", ROOT / "scripts" / "check_toolchain_sync.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checker = load_checker()


class ToolchainSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for rel in TRACKED:
            dest = self.root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, dest)

    def test_live_repository_is_in_sync(self):
        self.assertEqual(checker.check(ROOT), [])

    def test_past_mistake_ci_pnpm_9_vs_package_manager_10_fails(self):
        # Real past drift fixed in PR #302: ci.yaml pinned pnpm version: 9 while
        # frontend/package.json declared packageManager pnpm@10.33.4.
        ci_path = self.root / ".github/workflows/ci.yaml"
        ci_path.write_text(
            ci_path.read_text(encoding="utf-8").replace('version: "10.33.4"', "version: 9", 1),
            encoding="utf-8",
        )
        errors = checker.check(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("pnpm/action-setup", errors[0])
        self.assertIn("frontend/package.json", errors[0])

    def test_past_mistake_dockerfile_pnpm_drift_fails(self):
        df = self.root / "frontend/Dockerfile"
        df.write_text(
            df.read_text(encoding="utf-8").replace("pnpm@10.33.4", "pnpm@10.30.0"),
            encoding="utf-8",
        )
        errors = checker.check(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("frontend/Dockerfile", errors[0])
        self.assertIn("pnpm@10.33.4", errors[0])

    def test_past_mistake_python_dockerfile_and_ci_drift_fails(self):
        df = self.root / "backend/Dockerfile"
        df.write_text(
            df.read_text(encoding="utf-8").replace("python:3.14-slim", "python:3.12-slim", 1),
            encoding="utf-8",
        )
        ci_path = self.root / ".github/workflows/ci.yaml"
        ci_path.write_text(
            ci_path.read_text(encoding="utf-8").replace('python-version: "3.14"', 'python-version: "3.12"', 1),
            encoding="utf-8",
        )
        errors = checker.check(self.root)
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("backend/Dockerfile" in e and "backend/pyproject.toml" in e for e in errors))
        self.assertTrue(any(".github/workflows/ci.yaml" in e and "backend/pyproject.toml" in e for e in errors))

    def test_ruff_and_pyright_python_target_drift_fails(self):
        pyproject = self.root / "backend/pyproject.toml"
        pyproject.write_text(
            pyproject.read_text(encoding="utf-8")
            .replace('target-version = "py314"', 'target-version = "py312"')
            .replace('pythonVersion = "3.14"', 'pythonVersion = "3.12"'),
            encoding="utf-8",
        )
        errors = checker.check(self.root)
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("target-version" in e for e in errors))
        self.assertTrue(any("pythonVersion" in e for e in errors))

    def test_past_mistake_node_ci_and_types_drift_fails(self):
        ci_path = self.root / ".github/workflows/ci.yaml"
        ci_path.write_text(
            ci_path.read_text(encoding="utf-8").replace('node-version: "26"', 'node-version: "22"', 1),
            encoding="utf-8",
        )
        pkg = self.root / "frontend/package.json"
        pkg.write_text(
            pkg.read_text(encoding="utf-8").replace('"@types/node": "^26.', '"@types/node": "^24.'),
            encoding="utf-8",
        )
        errors = checker.check(self.root)
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("node-version" in e and "frontend/Dockerfile" in e for e in errors))
        self.assertTrue(any("@types/node" in e and "frontend/Dockerfile" in e for e in errors))


    def test_past_mistake_missing_python_version_file_fails(self):
        # Real past mistake: fresh worktrees ran `uv run` / `uv sync` without
        # backend/.python-version and picked host Python 3.15, which lacks
        # onnxruntime==1.32.0 wheels.
        (self.root / "backend/.python-version").unlink()
        errors = checker.check(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("backend/.python-version", errors[0])
        self.assertIn("missing", errors[0])

    def test_python_version_file_drift_fails(self):
        (self.root / "backend/.python-version").write_text("3.15\n", encoding="utf-8")
        errors = checker.check(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("backend/.python-version", errors[0])
        self.assertIn("3.14", errors[0])

    def test_uv_ci_drift_and_missing_version_fail(self):
        ci_path = self.root / ".github/workflows/ci.yaml"
        original = ci_path.read_text(encoding="utf-8")

        ci_path.write_text(original.replace('version: "0.14"', 'version: "0.10"', 1), encoding="utf-8")
        errors = checker.check(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("astral-sh/setup-uv", errors[0])
        self.assertIn("uv:0.14", errors[0])

        ci_path.write_text(original.replace('          version: "0.14"\n', "", 1), encoding="utf-8")
        errors = checker.check(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("missing version", errors[0])


if __name__ == "__main__":
    unittest.main()
