"""Storage operations for brokerage statements. The caller owns the transaction."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.storage.models import (
    BankConfig,
    InvestmentStatement,
    InvestmentStatementStatus,
)
from ccas.storage.paths import normalize_bank_code
from ccas.storage.secrets import MasterKeyManager


async def password_ref_conflicts(session: AsyncSession, password_ref: str) -> bool:
    """Even inactive credit card banks reserve their password keys."""
    code = normalize_bank_code(password_ref)
    return (
        await session.scalar(select(BankConfig.id).where(BankConfig.bank_code == code))
        is not None
    )


def export_statement_text(
    statement: InvestmentStatement,
    manager: MasterKeyManager,
    plaintext: str,
    *,
    page_count: int,
) -> None:
    """Encrypt before changing any persistent state, including the export status."""
    statement.encrypted_text = manager.encrypt(plaintext)
    statement.text_chars = len(plaintext)
    statement.page_count = page_count
    statement.error_code = None
    statement.error_reason = None
    statement.status = InvestmentStatementStatus.EXPORTED


def read_statement_text(
    statement: InvestmentStatement, manager: MasterKeyManager
) -> str | None:
    """Return unredacted text for internal use only."""
    if statement.encrypted_text is None:
        return None
    return manager.decrypt(statement.encrypted_text)
