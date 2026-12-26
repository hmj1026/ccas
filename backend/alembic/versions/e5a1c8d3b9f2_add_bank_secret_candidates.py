"""add bank_secret_candidates

Revision ID: e5a1c8d3b9f2
Revises: d6e8f0a2b4c6
Create Date: 2026-12-26 16:30:00.000000

Issue #312：支援同一銀行代碼儲存多組加密備用 PDF 密碼（例如證券對帳單），
與既有的 ``bank_secrets`` 主密碼表並列。所有 DDL 均以 ``sa.inspect`` /
``IF [NOT] EXISTS`` 保護，確保 SQLite half-run 可重試。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e5a1c8d3b9f2"
down_revision: str | Sequence[str] | None = "d6e8f0a2b4c6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE_NAME = "bank_secret_candidates"
_INDEX_NAME = "ix_bank_secret_candidates_bank_code"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE_NAME not in inspector.get_table_names():
        op.create_table(
            _TABLE_NAME,
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("bank_code", sa.String(length=32), nullable=False),
            sa.Column("label", sa.String(length=64), nullable=False),
            sa.Column("encrypted_password", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    # Keep index creation outside the table guard so a half-run interrupted
    # right after CREATE TABLE still finishes creating the index on rerun.
    existing_indexes = {idx["name"] for idx in inspector.get_indexes(_TABLE_NAME)}
    if _INDEX_NAME not in existing_indexes:
        op.create_index(_INDEX_NAME, _TABLE_NAME, ["bank_code"], unique=False)
    # Outside the table guard: SQLite DDL is not transactional, so a rerun
    # after interruption must still create the updated_at trigger.
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS bank_secret_candidates_updated_at_trigger
        AFTER UPDATE ON bank_secret_candidates
        FOR EACH ROW
        WHEN NEW.updated_at = OLD.updated_at
        BEGIN
          UPDATE bank_secret_candidates
            SET updated_at = CURRENT_TIMESTAMP
            WHERE id = NEW.id;
        END;
        """
    )


def downgrade() -> None:
    # Downgrade discards all stored backup PDF passwords; re-upgrading starts empty.
    op.execute("DROP TRIGGER IF EXISTS bank_secret_candidates_updated_at_trigger")
    op.execute(f"DROP INDEX IF EXISTS {_INDEX_NAME}")
    op.execute(f"DROP TABLE IF EXISTS {_TABLE_NAME}")
