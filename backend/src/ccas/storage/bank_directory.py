"""Resolve bank metadata and user preferences without caching across sessions."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.storage.models import BankConfig, BankSettings


@dataclass(frozen=True)
class Bank:
    code: str
    config: BankConfig | None
    enabled: bool
    display_name: str | None
    has_settings_row: bool


async def list_banks(session: AsyncSession, code: str | None = None) -> list[Bank]:
    """Include settings-only banks so Setup can flag missing metadata."""
    configs = select(BankConfig)
    preferences = select(
        BankSettings.code, BankSettings.enabled, BankSettings.display_name
    )
    if code is not None:
        configs = configs.where(BankConfig.bank_code == code)
        preferences = preferences.where(BankSettings.code == code)
    by_code = {c.bank_code: c for c in await session.scalars(configs)}
    overrides = {
        key: (enabled, name)
        for key, enabled, name in await session.execute(preferences)
    }
    banks = []
    for key in sorted(by_code.keys() | overrides.keys()):
        config = by_code.get(key)
        enabled, name = overrides.get(key, (config.is_active if config else True, None))
        banks.append(
            Bank(
                code=key,
                config=config,
                enabled=enabled,
                display_name=(name or "").strip()
                or (config.bank_name if config else None),
                has_settings_row=key in overrides,
            )
        )
    return banks


async def fetch_bank_names(session: AsyncSession) -> dict[str, str]:
    return {
        b.code: b.display_name
        for b in await list_banks(session)
        if b.display_name is not None
    }


async def active_configs(
    session: AsyncSession, code: str | None = None
) -> list[BankConfig]:
    return [
        b.config
        for b in await list_banks(session, code)
        if b.enabled and b.config is not None and b.config.gmail_filter.strip()
    ]


async def update_settings(
    session: AsyncSession,
    code: str,
    *,
    enabled: bool,
    display_name: str | None = None,
    notes: str | None = None,
) -> Bank:
    """Atomically upsert preferences, preserving omitted fields. Caller owns commit."""
    values: dict[str, object] = {"enabled": enabled}
    if display_name is not None:
        values["display_name"] = display_name
    if notes is not None:
        values["notes"] = notes
    stmt = insert(BankSettings).values(code=code, **values)
    await session.execute(
        stmt.on_conflict_do_update(index_elements=[BankSettings.code], set_=values)
    )
    (bank,) = await list_banks(session, code)
    return bank
