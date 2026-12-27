"""Bills router 單元測試。"""

import asyncio
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from ccas.api.routers.bills import _bill_read_to_bill_item, _resolve_bill_pdf_path
from ccas.services.bills import BillRead
from ccas.storage.secrets import MasterKeyManager, MasterKeyMismatchError
from ccas.storage.statement_pdfs import InvalidStatementPdfError


@pytest.mark.parametrize(
    ("min_payment", "closing_date"),
    [(None, None), (1250, date(2026, 3, 25))],
)
def test_bill_response_includes_optional_summary_metadata(
    min_payment: int | None, closing_date: date | None
) -> None:
    bill = BillRead(
        id=1,
        bank_code="CTBC",
        bank_name="中國信託",
        billing_month="2026-03",
        total_amount=12345,
        due_date=date(2026, 4, 15),
        is_paid=False,
        created_at=datetime(2026, 4, 1),
        has_pdf=False,
        min_payment=min_payment,
        closing_date=closing_date,
    )

    item = _bill_read_to_bill_item(bill)

    assert item.min_payment == min_payment
    assert item.closing_date == closing_date
    payload = item.model_dump(mode="json")
    assert payload["min_payment"] == min_payment
    assert payload["closing_date"] == (
        closing_date.isoformat() if closing_date is not None else None
    )


class TestResolveBillPdfPath:
    def test_allows_file_within_staging_root(self, tmp_path: Path):
        allowed_root = tmp_path / "staging"
        bill_dir = allowed_root / "CTBC"
        bill_dir.mkdir(parents=True)
        pdf_path = bill_dir / "bill.pdf"
        pdf_path.write_bytes(b"%PDF-1.4 test")

        result = _resolve_bill_pdf_path(str(pdf_path), str(allowed_root))

        assert result == pdf_path.resolve()

    def test_file_outside_staging_root_rebases_to_404(self, tmp_path: Path):
        """路徑不在 staging root 下時，rebase 後檔案不存在應回傳 404。"""
        allowed_root = tmp_path / "staging"
        allowed_root.mkdir()
        outside_pdf = tmp_path / "outside.pdf"
        outside_pdf.write_bytes(b"%PDF-1.4 test")

        with pytest.raises(HTTPException) as exc_info:
            _resolve_bill_pdf_path(str(outside_pdf), str(allowed_root))
        assert exc_info.value.status_code == 404

    def test_rebases_path_from_different_environment(self, tmp_path: Path):
        """Docker 環境下，以本機路徑儲存的 file_path 應自動 rebase。"""
        docker_staging = tmp_path / "data" / "staging"
        bill_dir = docker_staging / "CTBC"
        bill_dir.mkdir(parents=True)
        pdf = bill_dir / "abc123_bill.pdf"
        pdf.write_bytes(b"%PDF-1.4 test")

        local_path = "/home/dev/ccas/backend/data/staging/CTBC/abc123_bill.pdf"

        result = _resolve_bill_pdf_path(local_path, str(docker_staging))

        assert result == pdf.resolve()

    def test_rebase_rejects_when_rebased_file_missing(self, tmp_path: Path):
        """Rebase 後檔案不存在時應回傳 404。"""
        docker_staging = tmp_path / "data" / "staging"
        docker_staging.mkdir(parents=True)

        local_path = "/home/dev/ccas/backend/data/staging/CTBC/missing.pdf"

        with pytest.raises(HTTPException) as exc_info:
            _resolve_bill_pdf_path(local_path, str(docker_staging))
        assert exc_info.value.status_code == 404

    def test_relative_path_resolves_against_staging_root_and_blocks_traversal(
        self, tmp_path: Path
    ):
        """P1-4: Relative paths resolve under staging_dir; traversal/bad bank -> 403."""
        staging = tmp_path / "staging"
        pdf = staging / "CTBC" / "bill.pdf"
        pdf.parent.mkdir(parents=True)
        pdf.write_bytes(b"%PDF-1.4")

        assert _resolve_bill_pdf_path("CTBC/bill.pdf", str(staging)) == pdf.resolve()

        for bad in ("../../etc/passwd", "/other/bad!bank/bill.pdf"):
            with pytest.raises(HTTPException) as exc_info:
                _resolve_bill_pdf_path(bad, str(staging))
            assert exc_info.value.status_code == 403


@pytest.mark.parametrize("encrypted", [False, True])
async def test_download_returns_decrypted_pdf_bytes(
    encrypted: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ccas.api.routers import bills

    staging_root = tmp_path / "staging"
    bank_dir = staging_root / "CTBC"
    bank_dir.mkdir(parents=True)
    pdf_path = bank_dir / "bill.pdf"
    plaintext = b"%PDF-1.7\nsynthetic statement\n"
    manager = MasterKeyManager(tmp_path / "master.key")
    pdf_path.write_bytes(manager.encrypt_bytes(plaintext) if encrypted else plaintext)

    monkeypatch.setattr(
        bills,
        "get_settings",
        lambda: SimpleNamespace(
            staging_dir=str(staging_root), master_key_manager=manager
        ),
    )
    monkeypatch.setattr(
        bills,
        "_get_bill_or_404",
        AsyncMock(return_value=SimpleNamespace(file_path=str(pdf_path))),
    )

    response = await bills.download_bill_pdf(42, AsyncMock())

    assert response.body == plaintext
    assert response.media_type == "application/pdf"


async def test_download_wrong_master_key_returns_explicit_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ccas.api.routers import bills

    staging_root = tmp_path / "staging"
    bank_dir = staging_root / "CTBC"
    bank_dir.mkdir(parents=True)
    pdf_path = bank_dir / "bill.pdf"
    writer = MasterKeyManager(tmp_path / "writer.key")
    reader = MasterKeyManager(tmp_path / "reader.key")
    reader.get_fernet()
    pdf_path.write_bytes(writer.encrypt_bytes(b"%PDF-1.7\nsynthetic statement\n"))

    monkeypatch.setattr(
        bills,
        "get_settings",
        lambda: SimpleNamespace(
            staging_dir=str(staging_root), master_key_manager=reader
        ),
    )
    monkeypatch.setattr(
        bills,
        "_get_bill_or_404",
        AsyncMock(return_value=SimpleNamespace(file_path=str(pdf_path))),
    )

    with pytest.raises(HTTPException) as exc_info:
        await bills.download_bill_pdf(42, AsyncMock())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Stored statement PDF is unavailable."
    assert "reader.key" not in exc_info.value.detail


async def test_download_reads_and_decrypts_in_worker_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ccas.api.routers import bills

    staging_root = tmp_path / "staging"
    bill_dir = staging_root / "CTBC"
    bill_dir.mkdir(parents=True)
    pdf_path = bill_dir / "bill.pdf"
    pdf_path.write_bytes(b"%PDF-1.7\nsynthetic statement\n")
    manager = MasterKeyManager(tmp_path / "master.key")
    monkeypatch.setattr(
        bills,
        "get_settings",
        lambda: SimpleNamespace(
            staging_dir=str(staging_root), master_key_manager=manager
        ),
    )
    monkeypatch.setattr(
        bills,
        "_get_bill_or_404",
        AsyncMock(return_value=SimpleNamespace(file_path=str(pdf_path))),
    )
    calls: list[object] = []

    async def run_in_thread(function, *args, **kwargs):
        calls.append(function)
        return function(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", run_in_thread)

    response = await bills.download_bill_pdf(42, AsyncMock())

    assert response.body == pdf_path.read_bytes()
    assert calls == [bills.read_statement_pdf]


@pytest.mark.parametrize(
    ("failure", "status", "detail"),
    [
        (
            MasterKeyMismatchError("wrong key path is secret"),
            503,
            "Stored statement PDF is unavailable.",
        ),
        (
            InvalidStatementPdfError("HTML body is secret"),
            422,
            "Stored statement PDF is invalid.",
        ),
        (
            FileNotFoundError("/secret/staging/missing.pdf"),
            404,
            "Stored statement PDF is unavailable.",
        ),
        (
            OSError("/secret/staging/permission denied"),
            503,
            "Stored statement PDF could not be read.",
        ),
    ],
)
async def test_download_handles_stored_file_errors_without_leaking_details(
    failure: Exception,
    status: int,
    detail: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from ccas.api.routers import bills

    staging_root = tmp_path / "staging"
    bill_dir = staging_root / "CTBC"
    bill_dir.mkdir(parents=True)
    pdf_path = bill_dir / "bill.pdf"
    pdf_path.write_bytes(b"placeholder")
    monkeypatch.setattr(
        bills,
        "get_settings",
        lambda: SimpleNamespace(
            staging_dir=str(staging_root), master_key_manager=object()
        ),
    )
    monkeypatch.setattr(
        bills,
        "_get_bill_or_404",
        AsyncMock(return_value=SimpleNamespace(file_path=str(pdf_path))),
    )
    monkeypatch.setattr(
        bills, "read_statement_pdf", lambda *_: (_ for _ in ()).throw(failure)
    )

    with pytest.raises(HTTPException) as exc_info:
        await bills.download_bill_pdf(42, AsyncMock())

    assert exc_info.value.status_code == status
    assert exc_info.value.detail == detail
    assert "/secret" not in exc_info.value.detail
    assert "wrong key path" not in exc_info.value.detail
    assert caplog.records
