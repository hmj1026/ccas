"""Unit tests for boundary text redaction (ADR-0001 point 5, ADR-0007)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from fpdf import FPDF
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.config import Settings
from ccas.decryptor.external import extract_pdf_text
from ccas.services.identity import contains_sensitive_data
from ccas.services.redaction import (
    RedactionSecretsError,
    load_redaction_secrets,
    redact_text,
)
from ccas.storage import bank_credentials as bc
from ccas.storage.models import BankConfig, BankSecret, Base
from tests.conftest import build_test_settings


@pytest.fixture
async def db_session(tmp_path: Path) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'redaction.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


def _settings(tmp_path: Path, **pdf_passwords: str) -> Settings:
    return build_test_settings(
        master_key_path=tmp_path / "secrets" / "master.key",
        pdf_password_overrides=pdf_passwords,
    )


async def test_load_redaction_secrets_covers_all_sources_without_changing_all_stored(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    settings = _settings(
        tmp_path,
        ENVPRIMARY="ENV-PRIMARY-99",
        LEGACYONLY_LEGACY_1="ENV-LEGACY-ONLY-88",
    )
    # Inactive bank code in bank_configs still must have its secret masked.
    db_session.add(
        BankConfig(
            bank_code="INACTIVE",
            bank_name="Inactive Bank",
            gmail_filter="from:inactive@example.invalid",
            is_active=False,
        )
    )
    await db_session.commit()
    await bc.store_pdf_password(db_session, settings, "INACTIVE", "INACTIVE-PW-11")
    await bc.store_pdf_password(db_session, settings, "YUANTA_SEC", "BROKER-PW-22")
    await bc.add_pdf_password_candidate(
        db_session, settings, "YUANTA_SEC", "CANDIDATE-PW-33", label="extra"
    )

    secrets = await load_redaction_secrets(db_session, settings)

    for expected in (
        "INACTIVE-PW-11",
        "BROKER-PW-22",
        "CANDIDATE-PW-33",
        "ENV-PRIMARY-99",
        "ENV-LEGACY-ONLY-88",
    ):
        assert expected in secrets

    # Existing helper used by decrypt-pdf --all-stored must not gain LEGACYONLY.
    assert "LEGACYONLY" not in settings.pdf_password_env_bank_codes()
    assert "ENVPRIMARY" in settings.pdf_password_env_bank_codes()


async def test_load_redaction_secrets_fails_closed_on_unreadable_row(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    db_session.add(
        BankSecret(bank_code="BROKEN", encrypted_password="not-a-valid-fernet-token")
    )
    await db_session.commit()

    with pytest.raises(RedactionSecretsError):
        await load_redaction_secrets(db_session, settings)


def test_redact_text_handles_case_fullwidth_nested_and_short_secrets() -> None:
    stored = ["SHORT", "SixCh1", "NESTED", "OUTERNESTED99"]
    raw = (
        "short=SHORT; six=ｓｉｘｃｈ１; multi=outernested99; "
        "id=ａ１２３４５６７８９X; zh=身分證a9876543210; "
        "pan=卡號4111111111111111; fw_pan=卡號４１１１－１１１１－１１１１－１１１１; "
        "long_pan=12345678901234567890; "
        "cred=密碼password=mycredval; fw_cred=ｐａｓｓｗｏｒｄ＝ｆｗｃｒｅｄ; "
        "keep12=123456789012"
    )

    masked = redact_text(raw, stored)

    assert "SHORT" in masked
    assert "SixCh1" not in masked
    assert "sixch1" not in masked.lower()
    assert "outernested99" not in masked.lower()
    assert "99" not in masked.split("multi=")[1].split(";")[0]
    assert "a123456789" not in masked.lower()
    assert "a987654321" not in masked.lower()
    assert "4111111111111111" not in masked
    assert "4111-1111-1111-1111" not in masked
    assert "12345678901234567890" not in masked
    assert "mycredval" not in masked
    assert "fwcred" not in masked
    assert "123456789012" in masked
    assert "[REDACTED_SECRET]" in masked
    assert "[REDACTED_ID]" in masked
    assert "[REDACTED_PAN]" in masked
    assert "[REDACTED_CREDENTIAL]" in masked


def test_redact_text_slice_invariant_holds_across_all_offsets() -> None:
    stored = ["AlphaBeta", "Alpha", "A123456789", "Zx987654"]
    raw = (
        "前綴a123456789後綴 "
        "ID:z9876543210 "
        "卡號4111111111111111 "
        "卡號４１１１ １１１１ １１１１ １１１１ "
        "卡號1234-5678-9012-3456-7890 "
        "密碼password=verysecretvalue "
        "token:tok12345 "
        "nested=alphabeta "
        "full=ｚｘ９８７６５４"
    )

    masked = redact_text(raw, stored)
    assert not contains_sensitive_data(masked)

    for start in range(len(masked)):
        for length in (1, 5, 13, 19, 25, len(masked) - start):
            chunk = masked[start : start + length]
            assert not contains_sensitive_data(chunk), (
                f"Slice [{start}:{start + length}] triggered sensitive check: {chunk!r}"
            )


def test_redact_text_leaves_no_rest_of_overlapping_values() -> None:
    masked = redact_text(
        "a=A123456789; b=ABCDEFGHIJK; c=password: token: hidden99",
        ["123456", "ABCDEF", "CDEFGHIJK"],
    )

    assert masked == (
        "a=[REDACTED_SECRET]; b=[REDACTED_SECRET]; c=[REDACTED_CREDENTIAL]"
    )


def _pdf(draw: Callable[[FPDF], None]) -> bytes:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=10)
    draw(pdf)
    return bytes(pdf.output())


def _draw_wide(pdf: FPDF) -> None:
    pdf.set_char_spacing(4)
    pdf.cell(0, 10, text="A123456789")


def _draw_boxes(pdf: FPDF) -> None:
    for char in "A123456789":
        pdf.cell(8, 8, text=char, border=1)


def _draw_wrapped(pdf: FPDF) -> None:
    pdf.multi_cell(60, 6, text="A12345\n6789")


@pytest.mark.parametrize("draw", [_draw_wide, _draw_boxes, _draw_wrapped])
@pytest.mark.parametrize(
    ("stored", "placeholder"),
    [([], "[REDACTED_ID]"), (["A123456789"], "[REDACTED_SECRET]")],
)
def test_values_split_by_pdf_layout_are_masked(
    draw: Callable[[FPDF], None], stored: list[str], placeholder: str
) -> None:
    raw = extract_pdf_text(_pdf(draw), "statement.pdf")
    assert "A123456789" not in raw

    assert redact_text(raw, stored).strip() == placeholder


@pytest.mark.parametrize(
    "gap", ["\u200b", "\u00ad", "\u2060", "\ufeff", "\x00", "\ufe0f"]
)
def test_invisible_characters_do_not_hide_values(gap: str) -> None:
    raw = "; ".join(map(gap.join, ("A123456789", "4111111111111111", "hunter77")))

    assert redact_text(raw, ["hunter77"]) == (
        "[REDACTED_ID]; [REDACTED_PAN]; [REDACTED_SECRET]"
    )


@pytest.mark.parametrize(
    "gap", ["\u2013", "\u2011", "\u2212", "\n", "\t", "  ", " - ", "."]
)
def test_card_groups_with_other_separators_are_masked(gap: str) -> None:
    raw = gap.join(["4111", "1111", "1111", "1111"])

    assert redact_text(raw, []) == "[REDACTED_PAN]"


def test_password_made_of_id_and_birthday_leaves_no_rest() -> None:
    assert redact_text("A123456789 0101", ["A1234567890101"]) == "[REDACTED_SECRET]"


def test_ordinary_amount_columns_stay_readable() -> None:
    raw = (
        "2330 1,000 580.00 580,000 826 1,740\n"
        "USD 1000 580000\n"
        "2026/01/02 2026/01/05 100,000\n"
        "2330\n2317\n2454\n1101"
    )

    assert redact_text(raw, []) == raw


@pytest.mark.parametrize("raw", ["x \u0130123456789 y", "x I\u0307 123456789 y"])
def test_non_ascii_letter_before_nine_digits_does_not_fail(raw: str) -> None:
    assert "123456789" in redact_text(raw, [])
