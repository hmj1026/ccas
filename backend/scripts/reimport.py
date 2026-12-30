"""從已下載的 staged PDF 重新匯入帳單資料。

Usage:
    uv run python backend/scripts/reimport.py            # 重匯所有銀行
    uv run python backend/scripts/reimport.py --bank CTBC  # 僅重匯 CTBC

流程：
1. 確認 BankConfig + Categories 存在（警告但不中止）
2. 確認目標附件的 staged PDF 皆存在於磁碟（若有任何缺檔則中止，不清空既有資料）
3. 清空 Bills + Transactions（保留 BankConfig, Categories, StagedAttachments）
4. 重設 StagedAttachment.status: "parsed"/"parse_failed" → "decrypted"
5. 執行 parse job（force=False，因已清空，不會衝突）
6. 執行 classify job（全 NULL，直接分類）
7. 輸出統計摘要
"""

import argparse
import asyncio
from typing import Any, cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.classifier.job import run_classify_job
from ccas.config import get_settings
from ccas.parser.job import run_parse_job
from ccas.pipeline.options import PipelineOptions
from ccas.storage.models import (
    BankConfig,
    Base,
    Bill,
    Category,
    StagedAttachment,
    StagedAttachmentStatus,
    Transaction,
)
from ccas.storage.paths import resolve_staged_path
from ccas.storage.write_transaction import write_transaction

_REIMPORT_STATUSES = (
    StagedAttachmentStatus.PARSED,
    StagedAttachmentStatus.PARSE_FAILED,
    StagedAttachmentStatus.DECRYPTED,
)


async def _check_prerequisites(session: AsyncSession, bank_code: str | None) -> None:
    """確認 BankConfig 與 Categories 存在，若缺失則印出警告。"""
    stmt = select(func.count()).select_from(BankConfig)
    if bank_code:
        stmt = stmt.where(BankConfig.bank_code == bank_code)
    config_count = (await session.execute(stmt)).scalar_one()
    if config_count == 0:
        label = f"bank_code={bank_code}" if bank_code else "任何銀行"
        print(f"  [警告] 找不到 BankConfig（{label}），parse 可能失敗")

    cat_count = (
        await session.execute(select(func.count()).select_from(Category))
    ).scalar_one()
    if cat_count == 0:
        print("  [警告] Categories 資料表為空，classify 結果將全為 NULL")


async def find_missing_staged_pdfs(
    session: AsyncSession,
    staging_dir: str,
    bank_code: str | None = None,
) -> list[int]:
    """回傳目標附件中缺少或無法存取 staged PDF 的附件 ID 清單。"""
    stmt = select(StagedAttachment).where(
        StagedAttachment.status.in_(_REIMPORT_STATUSES)
    )
    if bank_code:
        stmt = stmt.where(StagedAttachment.bank_code == bank_code)
    attachments = (await session.execute(stmt)).scalars().all()

    missing_ids: list[int] = []
    for att in attachments:
        if att.staged_path is None:
            missing_ids.append(att.id)
            continue
        try:
            resolved = resolve_staged_path(staging_dir, att.staged_path)
        except ValueError:
            missing_ids.append(att.id)
            continue
        if not resolved.is_file():
            missing_ids.append(att.id)
    return missing_ids


async def clear_bills_and_transactions(session: AsyncSession) -> tuple[int, int]:
    """清空 Bills 與 Transactions（依 FK 順序）；由呼叫端的寫入交易提交。

    Returns:
        (bill_count, txn_count) 已刪除的筆數。
    """
    txn_count = (
        await session.execute(select(func.count()).select_from(Transaction))
    ).scalar_one()
    bill_count = (
        await session.execute(select(func.count()).select_from(Bill))
    ).scalar_one()

    await session.execute(delete(Transaction))
    await session.execute(delete(Bill))

    return bill_count, txn_count


async def reset_staged_statuses(
    session: AsyncSession,
    bank_code: str | None = None,
) -> int:
    """將 StagedAttachment.status 由 "parsed"/"parse_failed" 重設為 "decrypted"。

    Args:
        session: 非同步 DB Session。
        bank_code: 若指定則只重設該銀行的附件。

    Returns:
        已重設的附件數量。
    """
    stmt = (
        update(StagedAttachment)
        .where(StagedAttachment.status.in_(["parsed", "parse_failed"]))
        .values(status="decrypted", error_reason=None)
    )
    if bank_code:
        stmt = stmt.where(StagedAttachment.bank_code == bank_code)

    result = await session.execute(stmt)
    return cast(CursorResult[Any], result).rowcount


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Reimport CTBC bills from staged PDFs into the database.",
    )
    parser.add_argument(
        "--bank",
        type=str,
        default=None,
        metavar="BANK_CODE",
        help="Only reimport the specified bank (e.g., CTBC). Default: all banks.",
    )
    return parser.parse_args()


async def main(*, bank_code: str | None = None) -> int:
    """執行 reimport 流程並輸出統計，缺檔中止時回傳非零結束碼。"""
    settings = get_settings()
    engine = create_async_engine(settings.database_url, echo=False)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        session_factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )

        async with session_factory() as session:
            print("Checking prerequisites...")
            await _check_prerequisites(session, bank_code)

            # 缺檔檢查與清空在同一個寫入交易，期間其他服務無法寫入（ADR-0008）。
            bill_count = txn_count = reset_count = 0
            async with write_transaction(session):
                missing_ids = await find_missing_staged_pdfs(
                    session, settings.staging_dir, bank_code
                )
                if not missing_ids:
                    print("Clearing bills and transactions...")
                    bill_count, txn_count = await clear_bills_and_transactions(session)
                    print("Resetting staged attachment statuses...")
                    reset_count = await reset_staged_statuses(session, bank_code)
            if missing_ids:
                print(
                    f"  [錯誤] 發現 {len(missing_ids)} 筆目標附件缺少 staged PDF，"
                    "已中止 reimport 且未清空既有帳單與交易。"
                    "請改用 `--from ingest` 重新下載附件後再執行。"
                )
                return 1

            print(f"  Deleted {bill_count} bill(s) and {txn_count} transaction(s)")
            print(f"  Reset {reset_count} attachment(s) to 'decrypted'")

            print("Running parse job...")
            options = PipelineOptions(bank_code=bank_code, force=False)
            parse_summary = await run_parse_job(session, options)
            print(
                f"  Parsed: {parse_summary.parsed_count}, "
                f"Skipped: {parse_summary.skipped_count}, "
                f"Failed: {parse_summary.failed_count}"
            )
            if parse_summary.errors:
                for err in parse_summary.errors:
                    print(f"  [Error] {err}")

            print("Running classify job...")
            classify_summary = await run_classify_job(session)
            print(f"  Classified: {classify_summary.classified_count} transaction(s)")

            # Final counts
            final_bills = (
                await session.execute(select(func.count()).select_from(Bill))
            ).scalar_one()
            final_txns = (
                await session.execute(select(func.count()).select_from(Transaction))
            ).scalar_one()
            print(
                f"Done. DB now has {final_bills} bill(s) and {final_txns} "
                "transaction(s)."
            )
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    args = _parse_args()
    raise SystemExit(asyncio.run(main(bank_code=args.bank)))
