"""Bank login-credential management router (P3-7).

Thin HTTP adapter over ``ccas.storage.bank_credentials``, which owns the
Fernet storage, ``bank_login_credentials`` (DB) > env ``{BANK}_{KEY}`` > none
precedence, delete-with-fallback and import-from-env rules. Plaintext
**never** appears in any GET / PUT response (ADR-0001).

The credential universe is the explicit ``BANK_LOGIN_CREDENTIAL_KEYS``
registry — arbitrary ``{BANK}_{KEY}`` env vars are never scanned.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.schemas import (
    ApiResponse,
    BankLoginCredentialStatus,
    BankLoginCredentialWriteRequest,
    BankLoginCredentialWriteResult,
    LoginCredentialImportResult,
)
from ccas.config import Settings, get_settings
from ccas.storage import bank_credentials
from ccas.storage.database import get_db_session

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/setup/login-credentials", tags=["setup-login-credentials"]
)


@router.get("", response_model=ApiResponse[list[BankLoginCredentialStatus]])
async def list_login_credentials(
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ApiResponse[list[BankLoginCredentialStatus]]:
    """List source state for every known login credential (no plaintext)。"""
    statuses = await bank_credentials.list_login_credential_status(session, settings)
    return ApiResponse(
        data=[
            BankLoginCredentialStatus(
                bank_code=s.bank_code,
                credential_key=s.credential_key,
                has_db_value=s.has_db,
                has_env_value=s.has_env,
                effective_source=s.effective_source,
            )
            for s in statuses
        ]
    )


@router.put(
    "/{bank_code}/{credential_key}",
    response_model=ApiResponse[BankLoginCredentialWriteResult],
)
async def upsert_login_credential(
    bank_code: str,
    credential_key: str,
    payload: BankLoginCredentialWriteRequest,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ApiResponse[BankLoginCredentialWriteResult]:
    """Encrypt + UPSERT a single per-bank login credential."""
    try:
        bank, key = await bank_credentials.store_login_credential(
            session, settings, bank_code, credential_key, payload.value
        )
    except bank_credentials.InvalidLoginCredentialError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ApiResponse(
        data=BankLoginCredentialWriteResult(
            bank_code=bank, credential_key=key, effective_source="db"
        )
    )


@router.delete(
    "/{bank_code}/{credential_key}",
    response_model=ApiResponse[BankLoginCredentialWriteResult],
)
async def delete_login_credential(
    bank_code: str,
    credential_key: str,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ApiResponse[BankLoginCredentialWriteResult]:
    """Remove the DB-stored credential. Env fallback (if any) remains active."""
    bank, key, source = await bank_credentials.delete_login_credential(
        session, settings, bank_code, credential_key
    )
    return ApiResponse(
        data=BankLoginCredentialWriteResult(
            bank_code=bank, credential_key=key, effective_source=source
        )
    )


@router.post(
    "/import-from-env",
    response_model=ApiResponse[LoginCredentialImportResult],
)
async def import_from_env(
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ApiResponse[LoginCredentialImportResult]:
    """Bulk-encrypt every registry credential present only in env into DB rows.

    A registry credential set in neither DB nor env is counted in neither
    ``imported`` nor ``skipped_already_in_db``.
    """
    report = await bank_credentials.import_login_credentials_from_env(session, settings)
    logger.info(
        "login-credential import-from-env done",
        extra={
            "imported": len(report.imported),
            "skipped": report.skipped_already_in_db,
        },
    )
    return ApiResponse(
        data=LoginCredentialImportResult(
            imported=len(report.imported),
            skipped_already_in_db=report.skipped_already_in_db,
            credentials_imported=list(report.imported),
        )
    )
