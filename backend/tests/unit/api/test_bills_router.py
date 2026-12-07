"""Bills router 單元測試。"""

from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi import HTTPException

from ccas.api.routers.bills import _bill_read_to_bill_item, _resolve_bill_pdf_path
from ccas.services.bills import BillRead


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
        """Docker 環境下，以本機路徑儲存的 file_path
        應自動 rebase 到目前 staging_dir。
        """
        docker_staging = tmp_path / "data" / "staging"
        bill_dir = docker_staging / "CTBC"
        bill_dir.mkdir(parents=True)
        pdf = bill_dir / "abc123_bill.pdf"
        pdf.write_bytes(b"%PDF-1.4 test")

        # Simulate a path stored when running locally under a different root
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
