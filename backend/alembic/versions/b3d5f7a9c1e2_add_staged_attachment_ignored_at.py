"""Mark ignored statement attachments and remove stale retry guidance."""

import sqlalchemy as sa

from alembic import op

revision = "b3d5f7a9c1e2"
down_revision = "a7c3e9f1b5d2"

_STALE = "；設定完成後，下一次 Ingestion 會自動重試。"


def upgrade() -> None:
    columns = {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns("staged_attachments")
    }
    if "ignored_at" not in columns:
        op.add_column(
            "staged_attachments", sa.Column("ignored_at", sa.DateTime(), nullable=True)
        )
    op.execute(
        sa.text(
            "UPDATE staged_attachments "
            "SET error_reason = replace(error_reason, :stale, '。') "
            "WHERE status = 'fetch_credentials_missing' "
            "AND error_reason LIKE '%' || :stale"
        ).bindparams(stale=_STALE)
    )


def downgrade() -> None:
    columns = {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns("staged_attachments")
    }
    if "ignored_at" in columns:
        op.drop_column("staged_attachments", "ignored_at")
