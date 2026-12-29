"""Add investment statements and collection runs.

Revision ID: a7c3e9f1b5d2
Revises: f8b2d4e6a9c1
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a7c3e9f1b5d2"
down_revision: str | Sequence[str] | None = "f8b2d4e6a9c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("investment_statements", "investment_runs")


def upgrade() -> None:
    tables = sa.inspect(op.get_bind()).get_table_names()
    if "investment_statements" not in tables:
        op.create_table(
            "investment_statements",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("source_code", sa.String(32), nullable=False),
            sa.Column("broker_code", sa.String(32), nullable=False),
            sa.Column("document_type", sa.String(32), nullable=False),
            sa.Column("gmail_message_id", sa.Text(), nullable=False),
            sa.Column("gmail_part_id", sa.Text(), nullable=False),
            sa.Column("message_date", sa.DateTime()),
            sa.Column("subject", sa.Text()),
            sa.Column("original_filename", sa.Text()),
            sa.Column(
                "status", sa.String(24), nullable=False, server_default="pending"
            ),
            sa.Column("error_code", sa.String(32)),
            sa.Column("error_reason", sa.Text()),
            sa.Column(
                "candidate_count", sa.Integer(), nullable=False, server_default="0"
            ),
            sa.Column(
                "attempt_count", sa.Integer(), nullable=False, server_default="0"
            ),
            sa.Column("last_attempt_at", sa.DateTime()),
            sa.Column("page_count", sa.Integer()),
            sa.Column("text_chars", sa.Integer()),
            sa.Column("encrypted_text", sa.Text()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint(
                "gmail_message_id", "gmail_part_id", name="uq_investment_message_part"
            ),
            sa.CheckConstraint(
                "status IN ('pending','password_missing','decrypt_failed','failed',"
                "'exported','app_only','no_text')",
                name="ck_investment_statement_status",
            ),
            sa.CheckConstraint(
                "error_code IN ('password_missing','password_rejected',"
                "'secret_store_error','download_failed','part_not_found',"
                "'attachment_too_large','text_extraction_failed','text_timeout')",
                name="ck_investment_error_code",
            ),
        )
    if "investment_runs" not in tables:
        op.create_table(
            "investment_runs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("job_id", sa.String(64), nullable=False),
            sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
            sa.Column("triggered_by", sa.String(32), nullable=False),
            sa.Column("params", sa.JSON(), nullable=False),
            sa.Column("source_summary", sa.JSON(), nullable=False),
            sa.Column("error_message", sa.Text()),
            sa.Column("started_at", sa.DateTime()),
            sa.Column("completed_at", sa.DateTime()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )

    # A previous run may have created either table without its trigger.
    for table in _TABLES:
        op.execute(f"""
            CREATE TRIGGER IF NOT EXISTS {table}_updated_at_trigger
            AFTER UPDATE ON {table}
            FOR EACH ROW
            WHEN NEW.updated_at = OLD.updated_at
            BEGIN
              UPDATE {table} SET updated_at = CURRENT_TIMESTAMP WHERE id = NEW.id;
            END;
        """)


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.execute(f"DROP TRIGGER IF EXISTS {table}_updated_at_trigger")
        op.execute(f"DROP TABLE IF EXISTS {table}")
