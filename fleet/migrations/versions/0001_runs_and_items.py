"""Runs, item versions and which versions each run saw."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "0001"
down_revision = None


def key(length: int) -> sa.String:
    return sa.String(length).with_variant(mysql.VARCHAR(length, collation="utf8mb4_bin"), "mysql")


def upgrade() -> None:
    op.create_table(
        "runs",
        sa.Column("id", key(40), nullable=False),
        sa.Column("source", key(32), nullable=False),
        sa.Column("params", sa.JSON, nullable=False),
        sa.Column("status", key(20), nullable=False),
        sa.Column("item_count", sa.Integer, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("stored_at", sa.DateTime, nullable=False),
        sa.Column("verdict", sa.JSON, nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_runs"),
    )
    op.create_index("ix_runs_source", "runs", ["source"])
    op.create_table(
        "items",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer, "sqlite"), autoincrement=True, nullable=False),
        sa.Column("source", key(32), nullable=False),
        sa.Column("external_id", key(64), nullable=False),
        sa.Column("content_hash", key(64), nullable=False),
        sa.Column("data", sa.JSON, nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_items"),
        sa.UniqueConstraint("source", "external_id", "content_hash", name="uq_items_source_external_id_content_hash"),
    )
    op.create_table(
        "run_items",
        sa.Column("run_id", key(40), nullable=False),
        sa.Column("item_id", sa.BigInteger().with_variant(sa.Integer, "sqlite"), nullable=False),
        sa.PrimaryKeyConstraint("run_id", "item_id", name="pk_run_items"),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], name="fk_run_items_runs"),
        sa.ForeignKeyConstraint(["item_id"], ["items.id"], name="fk_run_items_items"),
    )
    op.create_index("ix_run_items_item_id", "run_items", ["item_id"])


def downgrade() -> None:
    op.drop_table("run_items")
    op.drop_table("items")
    op.drop_table("runs")
