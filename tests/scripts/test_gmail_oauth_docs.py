"""檢查設定與疑難排解文件是否涵蓋 Gmail OAuth Testing／In production 說明。"""

from pathlib import Path
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
DOC_URL = "https://developers.google.com/identity/protocols/oauth2#expiration"


class TestGmailOAuthDocs(unittest.TestCase):
    def test_setup_and_troubleshooting_docs_explain_testing_and_production(self) -> None:
        all_docs = [
            "docs/gmail-setup.md",
            "docs/ai-setup-guide.md",
            "docs/RUNBOOK.md",
            "docs/install-quickstart.md",
        ]
        detailed_docs = set(all_docs[:3])

        for rel_path in all_docs:
            text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
            with self.subTest(doc=rel_path):
                for term in ("Testing", "In production", "7 天"):
                    self.assertIn(term, text, f"{rel_path} 缺少 {term!r}")
                if rel_path in detailed_docs:
                    self.assertIn(DOC_URL, text, f"{rel_path} 缺少官方說明連結")
                    self.assertIn(
                        "GMAIL_OAUTH_TESTING_MODE",
                        text,
                        f"{rel_path} 缺少 GMAIL_OAUTH_TESTING_MODE",
                    )


if __name__ == "__main__":
    unittest.main()
