"""Encrypted bank credentials at rest: PDF passwords and web-banking logins.

This module is the single owner of the two per-bank secret families stored
with the master.key Fernet (``MasterKeyManager``):

* ``BankSecret`` -- the PDF decrypt password for a bank (oauth-onboarding-ui §5).
* ``BankLoginCredential`` -- a web-banking login value such as FUBON's
  ``NATIONAL_ID`` / ``ROC_BIRTHDAY`` (P3-7).

Both follow the same rules, kept here once:

* Source precedence is DB row (Fernet) > env > none. PDF passwords also carry
  the env-only legacy chain ``PDF_PASSWORD_{CODE}_LEGACY_{n}``.
* A DB row the current master.key cannot decrypt fails loud with "master.key
  與密文不匹配" instead of being mistaken for a wrong password / credential.
* Writes are a race-safe SQLite ``ON CONFLICT DO UPDATE`` upsert.
* Delete only removes the DB row and reports the source still in effect, so
  operators can move from env to DB gradually.
* ``import_*_from_env`` copies env-only values into DB rows and is idempotent.

No function here returns ciphertext, and only the ``resolve_*`` functions
return plaintext (ADR-0001): status listings carry source flags only.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy import CursorResult, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.errors import DecryptError, IngestError
from ccas.storage.models import (
    BankConfig,
    BankLoginCredential,
    BankSecret,
    BankSecretCandidate,
)
from ccas.storage.paths import normalize_bank_code
from ccas.storage.secrets import MasterKeyMismatchError

if TYPE_CHECKING:
    from ccas.config import Settings

SecretSource = Literal["db", "env", "none"]

_CANDIDATE_LABEL_MAX_LENGTH = 64  # BankSecretCandidate.label is String(64)
_KEY_MISMATCH_REASON = "master.key 與密文不匹配，請確認資料目錄完整還原"

# 已知的銀行登入憑證鍵名（bank_code → 該行所需的 credential_key 集合）。
# 這是「哪些 ``{BANK}_{KEY}`` env 屬於登入憑證」的唯一真實來源：不做任意
# 前綴掃描（否則會誤把 ``REDIS_URL`` 等無關 env 視為憑證）。
# 新增需要網銀登入的 parser 時，於此登錄其憑證鍵名。
BANK_LOGIN_CREDENTIAL_KEYS: dict[str, tuple[str, ...]] = {
    "FUBON": ("NATIONAL_ID", "ROC_BIRTHDAY"),
}


class InvalidBankCodeError(ValueError):
    """A bank code outside the ``A-Z0-9_-`` whitelist or column width."""


class InvalidLoginCredentialError(ValueError):
    """A login credential key pair that is empty or not in the registry."""


@dataclass(frozen=True)
class PdfPasswordCandidateInfo:
    """Metadata for one extra stored PDF password; never holds the value."""

    id: int
    bank_code: str
    label: str
    created_at: datetime


@dataclass(frozen=True)
class PdfPasswordStatus:
    """Where a bank's PDF password comes from; never holds the value."""

    bank_code: str
    has_db: bool
    has_env: bool
    effective_source: SecretSource
    extra_candidates: tuple[PdfPasswordCandidateInfo, ...] = ()


@dataclass(frozen=True)
class LoginCredentialStatus:
    """Where one login credential comes from; never holds the value."""

    bank_code: str
    credential_key: str
    has_db: bool
    has_env: bool
    effective_source: SecretSource


@dataclass(frozen=True)
class EnvImportReport:
    """Outcome of an import-from-env run.

    ``imported`` names what was written; an entry set in neither DB nor env is
    counted in neither field.
    """

    imported: tuple[str, ...]
    skipped_already_in_db: int


def known_credentials() -> list[tuple[str, str]]:
    """列舉所有已知的 ``(bank_code, credential_key)`` 組合（皆大寫）。"""
    return [
        (bank_code, key)
        for bank_code, keys in BANK_LOGIN_CREDENTIAL_KEYS.items()
        for key in keys
    ]


# --- Shared primitives -----------------------------------------------------


def _source(*, has_db: bool, has_env: bool) -> SecretSource:
    if has_db:
        return "db"
    return "env" if has_env else "none"


def _decrypt(
    settings: Settings,
    ciphertext: str,
    *,
    error: type[DecryptError] | type[IngestError],
    message: str,
    bank_code: str,
) -> str:
    """Decrypt a stored value, turning a key mismatch into *error*."""
    try:
        return settings.master_key_manager.decrypt(ciphertext)
    except MasterKeyMismatchError as exc:
        raise error(message, _KEY_MISMATCH_REASON, bank_code=bank_code) from exc


async def _upsert_encrypted(
    session: AsyncSession,
    model: type[BankSecret] | type[BankLoginCredential],
    keys: dict[str, str],
    column: str,
    ciphertext: str,
) -> None:
    """Race-safe insert-or-replace of one encrypted column, then commit."""
    stmt = sqlite_insert(model).values(**keys, **{column: ciphertext})
    stmt = stmt.on_conflict_do_update(
        index_elements=[getattr(model, name) for name in keys],
        set_={column: ciphertext},
    )
    await session.execute(stmt)
    await session.commit()


async def _insert_if_absent(
    session: AsyncSession,
    model: type[BankSecret] | type[BankLoginCredential],
    **values: str,
) -> bool:
    """Insert unless the entry exists, so a value the user stored meanwhile stays."""
    result = cast(
        "CursorResult[Any]",
        await session.execute(
            sqlite_insert(model).values(**values).on_conflict_do_nothing()
        ),
    )
    return bool(result.rowcount)


async def _delete_row(session: AsyncSession, model: type[Any], key: Any) -> None:
    row = await session.get(model, key)
    if row is not None:
        await session.delete(row)
        await session.commit()


# --- PDF passwords ---------------------------------------------------------


def _normalize_pdf_bank_code(bank_code: str) -> str:
    try:
        return normalize_bank_code(bank_code)
    except ValueError as exc:
        raise InvalidBankCodeError("bank code 格式無效，僅允許 A-Z、0-9、_、-") from exc


async def _pdf_password_db_codes(session: AsyncSession) -> set[str]:
    return {c for (c,) in (await session.execute(select(BankSecret.bank_code))).all()}


def _append_unique(candidates: list[str], value: str | None) -> None:
    if value and value not in candidates:
        candidates.append(value)


async def resolve_pdf_password(
    session: AsyncSession, settings: Settings, bank_code: str
) -> str | None:
    """取得指定銀行的主 PDF 解密密碼（DB > env > ``None``）。

    Raises:
        DecryptError: DB row 存在但 master.key 無法解密該密文。
    """
    code = bank_code.upper()
    row = await session.get(BankSecret, code)
    if row is not None:
        return _decrypt(
            settings,
            row.encrypted_password,
            error=DecryptError,
            message=f"PDF 密碼解密失敗（{code}）",
            bank_code=code,
        )
    return settings.get_pdf_password(code)


def _assemble_pdf_passwords(
    settings: Settings,
    code: str,
    primary_row: BankSecret | None,
    extra_rows: Sequence[BankSecretCandidate],
) -> tuple[str, ...]:
    """Decrypt and deduplicate DB primary, DB extra, and env PDF passwords."""
    candidates: list[str] = []
    if primary_row is not None:
        _append_unique(
            candidates,
            _decrypt(
                settings,
                primary_row.encrypted_password,
                error=DecryptError,
                message=f"PDF 密碼解密失敗（{code}）",
                bank_code=code,
            ),
        )
    for extra in extra_rows:
        _append_unique(
            candidates,
            _decrypt(
                settings,
                extra.encrypted_password,
                error=DecryptError,
                message=f"PDF 密碼解密失敗（{code}）",
                bank_code=code,
            ),
        )
    for value in settings.get_pdf_passwords(code):
        _append_unique(candidates, value)
    return tuple(candidates)


async def resolve_pdf_passwords(
    session: AsyncSession, settings: Settings, bank_code: str
) -> tuple[str, ...]:
    """取得所有候選 PDF 密碼。

    順序：主 DB 密碼 → 備用 DB 候選密碼（``id ASC``）→ env 主密碼與 legacy。
    重複值只保留第一次出現。

    Raises:
        DecryptError: 任一 DB row 存在但 master.key 無法解密。
    """
    code = bank_code.strip().upper()
    primary_row = await session.get(BankSecret, code)
    extra_rows = (
        await session.scalars(
            select(BankSecretCandidate)
            .where(BankSecretCandidate.bank_code == code)
            .order_by(BankSecretCandidate.id.asc())
        )
    ).all()
    return _assemble_pdf_passwords(settings, code, primary_row, extra_rows)


async def resolve_all_pdf_passwords(
    session: AsyncSession, settings: Settings
) -> list[tuple[str, tuple[str, ...]]]:
    """取得所有有儲存密碼（DB 主密碼、DB 備用密碼或 env）的銀行候選密碼。

    以兩次批次查詢載入所有 DB 主密碼與備用密碼，避免對每家銀行做 N+1 查詢。
    依 ``bank_code`` 排序回傳，略過最終候選密碼為空的銀行。
    """
    primary_by_code = {
        row.bank_code: row for row in (await session.scalars(select(BankSecret))).all()
    }
    extras_by_code: dict[str, list[BankSecretCandidate]] = {}
    for extra in (
        await session.scalars(
            select(BankSecretCandidate).order_by(
                BankSecretCandidate.bank_code.asc(),
                BankSecretCandidate.id.asc(),
            )
        )
    ).all():
        extras_by_code.setdefault(extra.bank_code, []).append(extra)

    env_codes = settings.pdf_password_env_bank_codes()
    results: list[tuple[str, tuple[str, ...]]] = []
    for code in sorted(set(primary_by_code) | set(extras_by_code) | env_codes):
        candidates = _assemble_pdf_passwords(
            settings,
            code,
            primary_by_code.get(code),
            extras_by_code.get(code, ()),
        )
        if candidates:
            results.append((code, candidates))
    return results


async def add_pdf_password_candidate(
    session: AsyncSession,
    settings: Settings,
    bank_code: str,
    password: str,
    label: str = "",
) -> PdfPasswordCandidateInfo:
    """Encrypt and persist an extra PDF password candidate for *bank_code*.

    Raises:
        InvalidBankCodeError: *bank_code* fails the bank-code whitelist.
    """
    code = _normalize_pdf_bank_code(bank_code)
    trimmed_label = label.strip()[:_CANDIDATE_LABEL_MAX_LENGTH]
    row = BankSecretCandidate(
        bank_code=code,
        label=trimmed_label,
        encrypted_password=settings.master_key_manager.encrypt(password),
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return PdfPasswordCandidateInfo(
        id=row.id,
        bank_code=row.bank_code,
        label=row.label,
        created_at=row.created_at,
    )


async def delete_pdf_password_candidate(
    session: AsyncSession, bank_code: str, candidate_id: int
) -> bool:
    """Delete one extra PDF password candidate scoped to *bank_code*.

    Returns:
        True when a matching ``(id, bank_code)`` row was deleted, else False.

    Raises:
        InvalidBankCodeError: *bank_code* fails the bank-code whitelist.
    """
    code = _normalize_pdf_bank_code(bank_code)
    row = await session.scalar(
        select(BankSecretCandidate).where(
            BankSecretCandidate.id == candidate_id,
            BankSecretCandidate.bank_code == code,
        )
    )
    if row is None:
        return False
    await session.delete(row)
    await session.commit()
    return True


async def list_pdf_password_status(
    session: AsyncSession,
    settings: Settings,
    *,
    extra_codes: Iterable[str] = (),
) -> list[PdfPasswordStatus]:
    """Source state for known codes: configs ∪ DB rows ∪ extras ∪ env ∪ extra_codes."""
    extra_code_set = {_normalize_pdf_bank_code(code) for code in extra_codes}
    config_codes = {
        c for (c,) in (await session.execute(select(BankConfig.bank_code))).all()
    }
    db_codes = await _pdf_password_db_codes(session)
    env_codes = settings.pdf_password_env_bank_codes()
    extra_rows = (
        await session.execute(
            select(
                BankSecretCandidate.id,
                BankSecretCandidate.bank_code,
                BankSecretCandidate.label,
                BankSecretCandidate.created_at,
            ).order_by(
                BankSecretCandidate.bank_code.asc(),
                BankSecretCandidate.id.asc(),
            )
        )
    ).all()
    extra_by_code: dict[str, list[PdfPasswordCandidateInfo]] = {}
    for cid, cbank, clabel, ccreated_at in extra_rows:
        extra_by_code.setdefault(cbank, []).append(
            PdfPasswordCandidateInfo(
                id=cid,
                bank_code=cbank,
                label=clabel,
                created_at=ccreated_at,
            )
        )

    statuses: list[PdfPasswordStatus] = []
    for code in sorted(
        config_codes | db_codes | env_codes | set(extra_by_code) | extra_code_set
    ):
        extras = tuple(extra_by_code.get(code, ()))
        has_db = code in db_codes
        has_env = code in env_codes
        statuses.append(
            PdfPasswordStatus(
                bank_code=code,
                has_db=has_db,
                has_env=has_env,
                effective_source=_source(
                    has_db=has_db or bool(extras),
                    has_env=has_env,
                ),
                extra_candidates=extras,
            )
        )
    return statuses


async def store_pdf_password(
    session: AsyncSession, settings: Settings, bank_code: str, password: str
) -> str:
    """Encrypt and upsert a bank's PDF password; return the normalized code.

    Raises:
        InvalidBankCodeError: *bank_code* fails the bank-code whitelist.
    """
    code = _normalize_pdf_bank_code(bank_code)
    await _upsert_encrypted(
        session,
        BankSecret,
        {"bank_code": code},
        "encrypted_password",
        settings.master_key_manager.encrypt(password),
    )
    return code


async def delete_pdf_password(
    session: AsyncSession, settings: Settings, bank_code: str
) -> tuple[str, SecretSource]:
    """Remove the DB password; return the code and the source still in effect.

    Raises:
        InvalidBankCodeError: *bank_code* fails the bank-code whitelist.
    """
    code = _normalize_pdf_bank_code(bank_code)
    await _delete_row(session, BankSecret, code)
    has_extra_candidates = (
        await session.scalar(
            select(BankSecretCandidate.id)
            .where(BankSecretCandidate.bank_code == code)
            .limit(1)
        )
    ) is not None
    has_env = settings.get_pdf_password(code) is not None
    return code, _source(has_db=has_extra_candidates, has_env=has_env)


async def import_pdf_passwords_from_env(
    session: AsyncSession, settings: Settings
) -> EnvImportReport:
    """Encrypt every env-only ``PDF_PASSWORD_{CODE}`` into a DB row."""
    db_codes = await _pdf_password_db_codes(session)
    imported: list[str] = []
    skipped = 0
    for code in sorted(settings.pdf_password_env_bank_codes()):
        if code in db_codes:
            skipped += 1
            continue
        plaintext = settings.get_pdf_password(code)
        if not plaintext:
            continue
        if await _insert_if_absent(
            session,
            BankSecret,
            bank_code=code,
            encrypted_password=settings.master_key_manager.encrypt(plaintext),
        ):
            imported.append(code)
        else:
            skipped += 1
    await session.commit()
    return EnvImportReport(imported=tuple(imported), skipped_already_in_db=skipped)


# --- Login credentials -----------------------------------------------------


async def _login_credential_db_keys(session: AsyncSession) -> set[tuple[str, str]]:
    rows = (
        await session.execute(
            select(BankLoginCredential.bank_code, BankLoginCredential.credential_key)
        )
    ).all()
    return {(bank, key) for bank, key in rows}


def _env_login_credential(settings: Settings, bank_code: str, key: str) -> str | None:
    # 空字串 env 值（或未設定）一律視為「無」。
    return settings.get_bank_credential(bank_code, key) or None


async def resolve_login_credential(
    session: AsyncSession, settings: Settings, bank_code: str, key: str
) -> str | None:
    """取得指定銀行的單一登入憑證值（DB > env > ``None``）。

    Raises:
        IngestError: DB row 存在但 master.key 無法解密該密文。
    """
    code = bank_code.upper()
    cred_key = key.upper()
    row = await session.get(BankLoginCredential, (code, cred_key))
    if row is not None:
        return _decrypt(
            settings,
            row.encrypted_value,
            error=IngestError,
            message=f"登入憑證解密失敗（{code}/{cred_key}）",
            bank_code=code,
        )
    return _env_login_credential(settings, code, cred_key)


async def list_login_credential_status(
    session: AsyncSession, settings: Settings
) -> list[LoginCredentialStatus]:
    """Source state for every registry credential ∪ every DB row."""
    db_keys = await _login_credential_db_keys(session)
    items: list[LoginCredentialStatus] = []
    for bank_code, credential_key in sorted(set(known_credentials()) | db_keys):
        has_db = (bank_code, credential_key) in db_keys
        has_env = _env_login_credential(settings, bank_code, credential_key) is not None
        items.append(
            LoginCredentialStatus(
                bank_code=bank_code,
                credential_key=credential_key,
                has_db=has_db,
                has_env=has_env,
                effective_source=_source(has_db=has_db, has_env=has_env),
            )
        )
    return items


async def store_login_credential(
    session: AsyncSession,
    settings: Settings,
    bank_code: str,
    credential_key: str,
    value: str,
) -> tuple[str, str]:
    """Encrypt and upsert one registry login credential; return its key pair.

    Only registry credentials are accepted, so no orphan row that the resolver
    never reads can be written.

    Raises:
        InvalidLoginCredentialError: the pair is empty or not in the registry.
    """
    bank = bank_code.strip().upper()
    key = credential_key.strip().upper()
    if not bank or not key:
        raise InvalidLoginCredentialError("bank_code 與 credential_key 不可為空")
    if (bank, key) not in set(known_credentials()):
        raise InvalidLoginCredentialError(f"未知的登入憑證組合：{bank}/{key}")
    await _upsert_encrypted(
        session,
        BankLoginCredential,
        {"bank_code": bank, "credential_key": key},
        "encrypted_value",
        settings.master_key_manager.encrypt(value),
    )
    return bank, key


async def delete_login_credential(
    session: AsyncSession, settings: Settings, bank_code: str, credential_key: str
) -> tuple[str, str, SecretSource]:
    """Remove the DB credential; return its key pair and the source in effect."""
    bank = bank_code.strip().upper()
    key = credential_key.strip().upper()
    await _delete_row(session, BankLoginCredential, (bank, key))
    has_env = _env_login_credential(settings, bank, key) is not None
    return bank, key, _source(has_db=False, has_env=has_env)


async def import_login_credentials_from_env(
    session: AsyncSession, settings: Settings
) -> EnvImportReport:
    """Encrypt every env-only registry credential into a DB row.

    ``imported`` lists ``{BANK}_{KEY}`` names.
    """
    db_keys = await _login_credential_db_keys(session)
    imported: list[str] = []
    skipped = 0
    for bank_code, credential_key in sorted(known_credentials()):
        if (bank_code, credential_key) in db_keys:
            skipped += 1
            continue
        plaintext = _env_login_credential(settings, bank_code, credential_key)
        if plaintext is None:
            continue
        if await _insert_if_absent(
            session,
            BankLoginCredential,
            bank_code=bank_code,
            credential_key=credential_key,
            encrypted_value=settings.master_key_manager.encrypt(plaintext),
        ):
            imported.append(f"{bank_code}_{credential_key}")
        else:
            skipped += 1
    await session.commit()
    return EnvImportReport(imported=tuple(imported), skipped_already_in_db=skipped)
