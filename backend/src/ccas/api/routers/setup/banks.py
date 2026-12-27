"""Bank-management router (oauth-onboarding-ui §4).

Surfaces ``bank_configs`` metadata + ``bank_settings`` user preferences in a
single list, plus an UPSERT endpoint for the enabled toggle / display name.

Bank Directory resolves names and activation for both Setup and ingestion.
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.schemas import (
    ApiResponse,
    BankSettingsUpdateRequest,
    SetupBankItem,
)
from ccas.storage import bank_directory
from ccas.storage.database import get_db_session
from ccas.storage.models import StagedAttachment
from ccas.storage.paths import normalize_bank_code

router = APIRouter(prefix="/api/setup/banks", tags=["setup-banks"])


def _ensure_aware(value: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; force UTC for serialization."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


@router.get("", response_model=ApiResponse[list[SetupBankItem]])
async def list_setup_banks(
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[list[SetupBankItem]]:
    """Return per-bank setup state (metadata + user toggle + ingest stats)."""
    banks = await bank_directory.list_banks(session)
    stats_rows = (
        await session.execute(
            select(
                StagedAttachment.bank_code,
                func.count(StagedAttachment.id),
                func.max(StagedAttachment.message_date),
            ).group_by(StagedAttachment.bank_code)
        )
    ).all()

    stats = {code: (count, last_at) for code, count, last_at in stats_rows}
    return ApiResponse(
        data=[_item(bank, *stats.get(bank.code, (0, None))) for bank in banks]
    )


def _item(
    bank: bank_directory.Bank, total: int, last_at: datetime | None
) -> SetupBankItem:
    return SetupBankItem(
        code=bank.code,
        display_name=bank.display_name,
        enabled=bank.enabled,
        has_settings_row=bank.has_settings_row,
        metadata_missing=bank.config is None,
        total_pdfs=total,
        last_ingest_at=_ensure_aware(last_at),
    )


@router.put("/{code}", response_model=ApiResponse[SetupBankItem])
async def update_setup_bank(
    code: str,
    payload: BankSettingsUpdateRequest,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[SetupBankItem]:
    """Upsert a ``bank_settings`` row; returns the merged view of that bank."""
    try:
        normalized = normalize_bank_code(code)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="bank code 格式無效，僅允許 A-Z、0-9、_、-"
        ) from exc

    bank = await bank_directory.update_settings(
        session,
        normalized,
        enabled=payload.enabled,
        display_name=payload.display_name,
        notes=payload.notes,
    )
    await session.commit()

    stats_result = await session.execute(
        select(
            func.count(StagedAttachment.id),
            func.max(StagedAttachment.message_date),
        ).where(StagedAttachment.bank_code == normalized)
    )
    total, last_at = stats_result.one()

    return ApiResponse(data=_item(bank, total, last_at))
