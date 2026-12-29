"""In-memory PDF handling and the decrypt-pdf masking boundary."""

import logging
from collections.abc import Sequence
from dataclasses import fields
from io import BytesIO
from pathlib import Path
from typing import Any

import pikepdf
import pytest
from fpdf import FPDF

from ccas.decryptor import external


def _pdf(
    text: str = "Broker statement",
    password: str | None = None,
    *,
    pages: Sequence[str] | None = None,
) -> bytes:
    pdf = FPDF()
    pdf.set_font("Helvetica", size=12)
    for page_text in pages if pages is not None else (text,):
        pdf.add_page()
        pdf.cell(0, 10, text=page_text)
    data = bytes(pdf.output())
    if password is None:
        return data
    buffer = BytesIO()
    with pikepdf.open(BytesIO(data)) as doc:
        doc.save(
            buffer, encryption=pikepdf.Encryption(user=password, owner=password, R=6)
        )
    return buffer.getvalue()


def test_unlock_unencrypted_without_candidates() -> None:
    result = external.unlock_pdf_bytes(_pdf(), [])
    assert result is not None
    assert result.page_count == 1
    with pikepdf.open(BytesIO(result.pdf_bytes)) as doc:
        assert len(doc.pages) == 1


def test_unlock_second_candidate_without_exposing_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    candidates = ["wrong-candidate", "broker-secret"]
    data = _pdf(password=candidates[1])
    with caplog.at_level(logging.DEBUG):
        result = external.unlock_pdf_bytes(data, candidates)

    assert result is not None
    assert {f.name for f in fields(result)} == {"pdf_bytes", "page_count"}
    assert "pdf_bytes" not in repr(result)
    for password in candidates:
        assert password not in repr(result)
        assert password not in caplog.text
    with pikepdf.open(BytesIO(result.pdf_bytes)) as doc:
        assert not doc.is_encrypted
        assert len(doc.pages) == result.page_count == 1


@pytest.mark.parametrize("candidates", [[], ["incorrect", "also-wrong"]])
def test_unlock_no_matching_password(candidates: list[str]) -> None:
    assert external.unlock_pdf_bytes(_pdf(password="broker-secret"), candidates) is None


def test_unlock_attempt_order(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _pdf(password="broker-secret")
    real_open = pikepdf.open
    passwords: list[object] = []

    def spy_open(*args: Any, **kwargs: Any) -> pikepdf.Pdf:
        passwords.append(kwargs.get("password"))
        return real_open(*args, **kwargs)

    monkeypatch.setattr(pikepdf, "open", spy_open)

    assert external.unlock_pdf_bytes(data, ["a", "b"]) is None
    assert passwords == ["", "a", "b"]


def test_unlock_corrupt_pdf_raises() -> None:
    with pytest.raises(pikepdf.PdfError):
        external.unlock_pdf_bytes(b"not a PDF", ["wrong"])


def test_extract_pdf_text_joins_pages_with_newline() -> None:
    data = _pdf(pages=("Page one", "Page two"))
    assert external.extract_pdf_text(data, "statement.pdf") == "Page one\nPage two"


def test_raw_text_preserved_and_external_output_masked(tmp_path: Path) -> None:
    national_id = "A123456789"
    card = "4111-1111-1111-1111"
    data = _pdf(f"ID {national_id} Card {card}")
    path = tmp_path / "statement.pdf"
    raw = external.extract_pdf_text(data, path.name)
    assert national_id in raw
    assert card in raw

    path.write_bytes(data)
    result = external.decrypt_external_pdf(path, [], extract_text=True)
    assert result.text is not None
    assert card not in result.text
    assert "[REDACTED_PAN]" in result.text
