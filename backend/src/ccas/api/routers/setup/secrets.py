"""PDF secrets management router (oauth-onboarding-ui §5).

Thin HTTP adapter over ``ccas.storage.bank_credentials``, which owns the
Fernet storage, ``bank_secrets`` (DB) > env ``PDF_PASSWORD_<CODE>`` > none
precedence, delete-with-fallback and import-from-env rules. Plaintext
**never** appears in any GET / PUT response (ADR-0001).

The bank-code path param is attacker-controllable by any valid-token holder;
invalid codes are rejected with HTTP 422 before anything is written.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.schemas import (
    ApiResponse,
    BankSecretStatus,
    BankSecretWriteRequest,
    BankSecretWriteResult,
    ImportFromEnvResult,
)
from ccas.config import Settings, get_settings
from ccas.storage import bank_credentials
from ccas.storage.database import get_db_session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/setup/secrets", tags=["setup-secrets"])


@router.get("", response_model=ApiResponse[list[BankSecretStatus]])
async def list_secret_status(
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ApiResponse[list[BankSecretStatus]]:
    """List secret-source state for every bank (configs ∪ DB rows ∪ env)."""
    statuses = await bank_credentials.list_pdf_password_status(session, settings)
    return ApiResponse(
        data=[
            BankSecretStatus(
                bank_code=s.bank_code,
                has_db_secret=s.has_db,
                has_env_secret=s.has_env,
                effective_source=s.effective_source,
            )
            for s in statuses
        ]
    )


@router.put("/{code}", response_model=ApiResponse[BankSecretWriteResult])
async def upsert_secret(
    code: str,
    payload: BankSecretWriteRequest,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ApiResponse[BankSecretWriteResult]:
    """Encrypt + UPSERT a per-bank PDF password."""
    try:
        normalized = await bank_credentials.store_pdf_password(
            session, settings, code, payload.password
        )
    except bank_credentials.InvalidBankCodeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ApiResponse(
        data=BankSecretWriteResult(bank_code=normalized, effective_source="db")
    )


@router.delete("/{code}", response_model=ApiResponse[BankSecretWriteResult])
async def delete_secret(
    code: str,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ApiResponse[BankSecretWriteResult]:
    """Remove the DB-stored secret. Env fallback (if any) remains active."""
    try:
        normalized, source = await bank_credentials.delete_pdf_password(
            session, settings, code
        )
    except bank_credentials.InvalidBankCodeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ApiResponse(
        data=BankSecretWriteResult(bank_code=normalized, effective_source=source)
    )


@router.post("/import-from-env", response_model=ApiResponse[ImportFromEnvResult])
async def import_from_env(
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ApiResponse[ImportFromEnvResult]:
    """Bulk-encrypt all env-only ``PDF_PASSWORD_<CODE>`` entries into DB rows."""
    report = await bank_credentials.import_pdf_passwords_from_env(session, settings)
    logger.info(
        "import-from-env done",
        extra={
            "imported": len(report.imported),
            "skipped": report.skipped_already_in_db,
        },
    )
    return ApiResponse(
        data=ImportFromEnvResult(
            imported=len(report.imported),
            skipped_already_in_db=report.skipped_already_in_db,
            bank_codes_imported=list(report.imported),
        )
    )
