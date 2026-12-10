from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import create_engine, insert
from sqlalchemy.exc import IntegrityError

from ccas.storage.models import Base, Bill, Transaction


def test_transaction_kind_is_non_null_and_rejects_unknown_values() -> None:
    kind_column = Transaction.__table__.c.kind
    assert kind_column.nullable is False
    assert str(kind_column.server_default.arg).strip("'\"") == "spending"

    engine = create_engine("sqlite:///:memory:")
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            bill_id = connection.execute(
                insert(Bill)
                .values(
                    bank_code="CATHAY",
                    billing_month="2026-03",
                    total_amount=100,
                    due_date=date(2026, 4, 1),
                )
                .returning(Bill.id)
            ).scalar_one()

            with pytest.raises(IntegrityError):
                connection.execute(
                    insert(Transaction).values(
                        bill_id=bill_id,
                        trans_date=date(2026, 3, 1),
                        merchant="Invalid kind",
                        amount=1,
                        kind="other",
                    )
                )
    finally:
        engine.dispose()
