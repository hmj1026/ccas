"""PDF secrets management router (oauth-onboarding-ui §5).

Thin HTTP adapter over ``ccas.storage.bank_credentials``, which owns the
Fernet storage, ``bank_secrets`` (primary DB) > ``bank_secret_candidates``
(extra DB candidates, ``id ASC``) > env ``PDF_PASSWORD_<CODE>`` > none
precedence, delete-with-fallback and import-from-env rules. Plaintext
**never** appears in any GET / PUT / POST response (ADR-0001).

The bank-code path param is attacker-controllable by any valid-token holder;
invalid codes are rejected with HTTP 422 before anything is written.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.schemas import (
    ApiResponse,
    BankSecretCandidateCreateRequest,
    BankSecretCandidateDeleteResult,
    BankSecretCandidateInfo,
    BankSecretStatus,
    BankSecretWriteRequest,
    BankSecretWriteResult,
    ImportFromEnvResult,
)
from ccas.config import Settings, get_settings
from ccas.investments.config import BrokersConfigError, load_brokers_config
from ccas.storage import bank_credentials
from ccas.storage.database import get_db_session
from ccas.storage.models import BankConfig
from ccas.storage.paths import normalize_bank_code

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/setup/secrets", tags=["setup-secrets"])


async def _load_broker_secret_metadata(
    session: AsyncSession, settings: Settings
) -> dict[str, tuple[str, str | None]]:
    """Map non-conflicting broker ``password_ref`` values to ``(name, hint)``."""
    try:
        config = load_brokers_config(settings)
    except BrokersConfigError as exc:
        logger.warning("Ignoring invalid brokers.yaml for setup secrets: %s", exc)
        return {}
    if not config.sources:
        return {}

    all_refs = list({source.password_ref for source in config.sources})
    conflicting = set(
        (
            await session.scalars(
                select(BankConfig.bank_code).where(BankConfig.bank_code.in_(all_refs))
            )
        ).all()
    )
    for ref in sorted(conflicting):
        logger.warning(
            "Broker password_ref conflicts with bank_config and stays a bank row: %s",
            ref,
        )

    names: dict[str, list[str]] = {}
    hints: dict[str, list[str]] = {}
    for source in config.sources:
        ref = source.password_ref
        if ref in conflicting:
            continue
        name_list = names.setdefault(ref, [])
        if source.broker_name and source.broker_name not in name_list:
            name_list.append(source.broker_name)
        hint_list = hints.setdefault(ref, [])
        if source.password_rule_hint and source.password_rule_hint not in hint_list:
            hint_list.append(source.password_rule_hint)

    return {
        ref: ("、".join(name_list), "；".join(hints[ref]) or None)
        for ref, name_list in names.items()
    }


@router.get("", response_model=ApiResponse[list[BankSecretStatus]])
async def list_secret_status(
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ApiResponse[list[BankSecretStatus]]:
    """List secret-source state for banks and configured broker password refs."""
    broker_meta = await _load_broker_secret_metadata(session, settings)
    statuses = await bank_credentials.list_pdf_password_status(
        session, settings, extra_codes=broker_meta.keys()
    )
    return ApiResponse(
        data=[
            BankSecretStatus(
                bank_code=s.bank_code,
                has_db_secret=s.has_db,
                has_env_secret=s.has_env,
                effective_source=s.effective_source,
                extra_candidates=[
                    BankSecretCandidateInfo(
                        id=c.id,
                        label=c.label,
                        created_at=c.created_at,
                    )
                    for c in s.extra_candidates
                ],
                display_name=broker_meta[s.bank_code][0]
                if s.bank_code in broker_meta
                else None,
                password_rule_hint=broker_meta[s.bank_code][1]
                if s.bank_code in broker_meta
                else None,
            )
            for s in statuses
        ]
    )


@router.post(
    "/{code}/candidates",
    response_model=ApiResponse[BankSecretCandidateInfo],
)
async def add_secret_candidate(
    code: str,
    payload: BankSecretCandidateCreateRequest,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ApiResponse[BankSecretCandidateInfo]:
    """Encrypt and store an extra PDF password candidate for a bank."""
    try:
        info = await bank_credentials.add_pdf_password_candidate(
            session, settings, code, payload.password, label=payload.label
        )
    except bank_credentials.InvalidBankCodeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ApiResponse(
        data=BankSecretCandidateInfo(
            id=info.id,
            label=info.label,
            created_at=info.created_at,
        )
    )


@router.delete(
    "/{code}/candidates/{candidate_id}",
    response_model=ApiResponse[BankSecretCandidateDeleteResult],
)
async def delete_secret_candidate(
    code: str,
    candidate_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[BankSecretCandidateDeleteResult]:
    """Delete one extra PDF password candidate scoped to the given bank."""
    try:
        deleted = await bank_credentials.delete_pdf_password_candidate(
            session, code, candidate_id
        )
    except bank_credentials.InvalidBankCodeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="找不到指定的備用密碼")
    return ApiResponse(
        data=BankSecretCandidateDeleteResult(
            bank_code=normalize_bank_code(code),
            deleted_id=candidate_id,
        )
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
