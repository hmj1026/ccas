"""Shared fixtures for parser integration tests."""

from pathlib import Path

import pytest

_CJK_FONT_CANDIDATES = [
    Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
    Path("/System/Library/Fonts/STHeiti Medium.ttc"),
]


@pytest.fixture
def cjk_font_path() -> Path:
    """Resolve a CJK font path, skipping if none available."""
    for candidate in _CJK_FONT_CANDIDATES:
        if candidate.exists():
            return candidate
    pytest.skip("CJK font not available")


@pytest.fixture(autouse=True)
def staged_pdf_fixtures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give fake parser-job tests synthetic staged files for the read seam."""
    from ccas.config import get_settings
    from ccas.parser import intake

    staging_root = tmp_path / "staging"
    settings = get_settings()
    monkeypatch.setattr(settings, "staging_dir", str(staging_root))
    monkeypatch.setattr(intake, "get_settings", lambda: settings)

    names = {
        "bill",
        "cathay",
        "ctbc",
        "esun",
        "fubon",
        "sinopac",
        "taishin",
        "ubot",
        "unk",
        "unk-c",
        "unknown",
        *(f"u{number}" for number in range(25)),
    }
    for name in names:
        path = staging_root / "tmp" / f"{name}.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.7 synthetic parser fixture")

    test_path = staging_root / "test" / "bill.pdf"
    test_path.parent.mkdir(parents=True, exist_ok=True)
    test_path.write_bytes(b"%PDF-1.7 synthetic parser fixture")
