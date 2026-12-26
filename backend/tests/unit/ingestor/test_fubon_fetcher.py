"""FubonFetcher unit tests (SPA migration edition).

FUBON 帳單下載系統已於某時點遷移為 Vue SPA + axios API 架構，
舊版 CAPTCHA flow 相關測試已移除。詳見
openspec/changes/fix-fubon-fetcher-spa-migration/。
"""

from __future__ import annotations

import pytest

from ccas.ingestor.fetcher.banks.fubon import FubonFetcher
from ccas.ingestor.fetcher.base import (
    BankFetcher,
    CredentialsNotConfiguredError,
    FetchCredentialError,
    FetchError,
)

# -- Test HTML fixtures --

_LEGACY_TEXT_ANCHOR_HTML = """
<html><body>
<a href="https://mybank.taipeifubon.com.tw/download?token=abc123">下載帳單明細</a>
</body></html>
"""

_SPA_IMG_ANCHOR_HTML = """
<html><body>
<a href="https://fbmbill.taipeifubon.com.tw/1e79254d8b8c42f1a5c15aa54a0c6616">
  <img border="0"
       src="https://fbmbill.taipeifubon.com.tw/client/img/btn1.png"
       alt="查看信用卡帳單" width="120">
</a>
<a href="https://fbmbill.taipeifubon.com.tw/client/pdf/1e79254d8b8c42f1a5c15aa54a0c6616">
  <img border="0"
       src="https://fbmbill.taipeifubon.com.tw/client/img/btn2.png"
       alt="下載本期帳單(PDF)" width="120">
</a>
</body></html>
"""

_NO_LINK_HTML = """
<html><body><p>No download link here</p></body></html>
"""

_NON_FUBON_DOMAIN_HTML = """
<html><body>
<a href="https://evil.example.com/steal">下載帳單明細</a>
<a href="https://www.google.com">搜尋</a>
</body></html>
"""


class TestCanFetch:
    """FubonFetcher.can_fetch() tests."""

    def test_can_fetch_recognizes_img_wrapped_anchor(self):
        """SPA 時代：錨點內為 <img>，仍應辨識為 FUBON 下載連結。"""
        fetcher = FubonFetcher()
        assert fetcher.can_fetch(_SPA_IMG_ANCHOR_HTML) is True

    def test_can_fetch_recognizes_legacy_text_anchor(self):
        """相容舊格式：純文字錨點仍應辨識為 FUBON 下載連結。"""
        fetcher = FubonFetcher()
        assert fetcher.can_fetch(_LEGACY_TEXT_ANCHOR_HTML) is True

    def test_can_fetch_rejects_non_fubon_domain(self):
        """錨點 href 指向非 FUBON 白名單網域時回傳 False。"""
        fetcher = FubonFetcher()
        assert fetcher.can_fetch(_NON_FUBON_DOMAIN_HTML) is False

    def test_can_fetch_rejects_no_link_html(self):
        fetcher = FubonFetcher()
        assert fetcher.can_fetch(_NO_LINK_HTML) is False

    def test_can_fetch_empty_body(self):
        fetcher = FubonFetcher()
        assert fetcher.can_fetch("") is False

    def test_can_fetch_whitespace_body(self):
        fetcher = FubonFetcher()
        assert fetcher.can_fetch("   ") is False

    def test_can_fetch_rejects_http_scheme(self):
        html = '<html><a href="http://fbmbill.taipeifubon.com.tw/serial">x</a></html>'
        assert FubonFetcher().can_fetch(html) is False

    def test_can_fetch_bank_code_returns_fubon(self):
        assert FubonFetcher().bank_code == "FUBON"


class TestFetchPdf:
    """FubonFetcher.fetch_pdf() delegates to flow.download()."""

    def test_missing_credentials_raises(self):
        fetcher = FubonFetcher()
        with pytest.raises(FetchError, match="credentials_missing") as exc_info:
            fetcher.fetch_pdf(
                _SPA_IMG_ANCHOR_HTML,
                {"national_id": "", "roc_birthday": ""},
            )
        assert isinstance(exc_info.value, CredentialsNotConfiguredError)

    @pytest.mark.parametrize(
        "credentials",
        [
            {"national_id": "present-id", "roc_birthday": ""},
            {"national_id": "", "roc_birthday": "0750101"},
        ],
    )
    def test_partially_configured_credentials_raise_credentials_wrong(
        self, credentials
    ):
        fetcher = FubonFetcher()
        with pytest.raises(FetchError, match="credentials_wrong"):
            fetcher.fetch_pdf(_SPA_IMG_ANCHOR_HTML, credentials)

    @pytest.mark.parametrize(
        "credentials",
        [
            {"national_id": "  ", "roc_birthday": "  "},
            {"national_id": "", "roc_birthday": "  "},
            {"national_id": "  ", "roc_birthday": ""},
        ],
    )
    def test_whitespace_credentials_are_misconfigured(self, credentials):
        fetcher = FubonFetcher()
        with pytest.raises(FetchError, match="credentials_wrong"):
            fetcher.fetch_pdf(_SPA_IMG_ANCHOR_HTML, credentials)

    def test_invalid_id_format_raises_credentials_wrong(self):
        fetcher = FubonFetcher()
        with pytest.raises(FetchError, match="credentials_wrong"):
            fetcher.fetch_pdf(
                _SPA_IMG_ANCHOR_HTML,
                {"national_id": "abc12345", "roc_birthday": "0750101"},
            )

    def test_invalid_birthday_format_raises_credentials_wrong(self):
        fetcher = FubonFetcher()
        with pytest.raises(FetchError, match="credentials_wrong"):
            fetcher.fetch_pdf(
                _SPA_IMG_ANCHOR_HTML,
                {"national_id": "A123456789", "roc_birthday": "1985-01-01"},
            )

    def test_fetch_pdf_delegates_to_flow_and_returns_pdf(self):
        from unittest.mock import AsyncMock, patch

        from ccas.ingestor.fetcher.banks.fubon import flow

        fetcher = FubonFetcher()
        with patch.object(
            flow, "download", AsyncMock(return_value=b"%PDF-1.4\nfake")
        ) as mock_flow:
            result = fetcher.fetch_pdf(
                _SPA_IMG_ANCHOR_HTML,
                {"national_id": "A123456789", "roc_birthday": "0750101"},
            )
        assert result == b"%PDF-1.4\nfake"
        mock_flow.assert_awaited_once()
        assert mock_flow.await_args is not None
        kwargs = mock_flow.await_args.kwargs
        assert kwargs["id_number"] == "A123456789"
        assert kwargs["birthday"] == "0750101"
        assert kwargs["email_html"] == _SPA_IMG_ANCHOR_HTML
        assert kwargs["max_retries"] >= 1

    def test_credential_error_does_not_fallback_to_manual_staging(self):
        """FetchCredentialError must re-raise directly."""
        from unittest.mock import AsyncMock, patch

        from ccas.ingestor.fetcher.banks.fubon import flow

        fetcher = FubonFetcher()
        with patch.object(
            flow,
            "download",
            AsyncMock(
                side_effect=FetchCredentialError(
                    "FUBON", "credentials_wrong: FUBON_NATIONAL_ID invalid"
                )
            ),
        ):
            with pytest.raises(FetchError, match="credentials_wrong"):
                fetcher.fetch_pdf(
                    _SPA_IMG_ANCHOR_HTML,
                    {"national_id": "A123456789", "roc_birthday": "0750101"},
                )

    def test_credentials_missing_does_not_fallback_to_manual_staging(self):
        from unittest.mock import AsyncMock, patch

        from ccas.ingestor.fetcher.banks.fubon import flow

        fetcher = FubonFetcher()
        with patch.object(
            flow,
            "download",
            AsyncMock(
                side_effect=CredentialsNotConfiguredError(
                    "FUBON", "credentials_missing: FUBON_NATIONAL_ID not set"
                )
            ),
        ):
            with pytest.raises(FetchError, match="credentials_missing"):
                fetcher.fetch_pdf(
                    _SPA_IMG_ANCHOR_HTML,
                    {"national_id": "A123456789", "roc_birthday": "0750101"},
                )

    def test_fetch_pdf_strips_whitespace_from_credentials(self):
        from unittest.mock import AsyncMock, patch

        from ccas.ingestor.fetcher.banks.fubon import flow

        fetcher = FubonFetcher()
        with patch.object(
            flow, "download", AsyncMock(return_value=b"%PDF-1.4\nfake")
        ) as mock_flow:
            fetcher.fetch_pdf(
                _SPA_IMG_ANCHOR_HTML,
                {"national_id": " A123456789 ", "roc_birthday": " 0750101 "},
            )
        assert mock_flow.await_args is not None
        kwargs = mock_flow.await_args.kwargs
        assert kwargs["id_number"] == "A123456789"
        assert kwargs["birthday"] == "0750101"

    def test_fetch_pdf_wraps_flow_error_with_fallback(self, tmp_path):
        """SPA failure falls through to manual-staging."""
        from unittest.mock import AsyncMock, patch

        from ccas.ingestor.fetcher.banks.fubon import flow

        manual_dir = tmp_path / "manual-staging" / "FUBON"
        manual_dir.mkdir(parents=True)

        fake_settings = type(
            "S",
            (),
            {
                "fubon_manual_staging_dir": str(manual_dir),
                "staging_dir": str(tmp_path / "staging"),
                "anthropic_api_key": type(
                    "Sec", (), {"get_secret_value": lambda self: ""}
                )(),
                "fubon_captcha_max_retries": 3,
                "fubon_captcha_fallback_llm": False,
            },
        )()

        fetcher = FubonFetcher()
        with (
            patch.object(
                flow,
                "download",
                AsyncMock(
                    side_effect=FetchError("FUBON", "captcha_retry_exhausted: 7")
                ),
            ),
            patch(
                "ccas.ingestor.fetcher.banks.fubon.get_settings",
                return_value=fake_settings,
            ),
        ):
            with pytest.raises(FetchError, match="manual_staging_empty"):
                fetcher.fetch_pdf(
                    _SPA_IMG_ANCHOR_HTML,
                    {"national_id": "A123456789", "roc_birthday": "0750101"},
                )


class TestRegistryRegistration:
    """Production registration test."""

    def test_fubon_registered(self):
        from ccas.ingestor.fetcher import build_fetcher_registry

        fetcher = build_fetcher_registry().get("FUBON")
        assert fetcher is not None
        assert isinstance(fetcher, BankFetcher)
        assert fetcher.bank_code == "FUBON"
