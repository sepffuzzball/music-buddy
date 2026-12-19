"""M2 review fixes: rejected jobs, job runs, usage ledger, notification outbox.

Revision ID: 0006_m2_fixes
Revises: 0005_m2
Create Date: 2026-12-17 00:10:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_m2_fixes"
down_revision: str | None = "0005_m2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_JOB_STATUSES = (
    "status IN ('pending_approval', 'queued', 'running', 'paused', "
    "'cancelled', 'done', 'failed')"
)
_NEW_JOB_STATUSES = (
    "status IN ('pending_approval', 'queued', 'running', 'paused', "
    "'cancelled', 'done', 'failed', 'rejected')"
)


def upgrade() -> None:
    op.drop_constraint("ck_jobs_status", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_status", "jobs", _NEW_JOB_STATUSES)

    op.create_table(
        "job_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("claim_token", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_job_runs_job_id", "job_runs", ["job_id"])

    op.create_table(
        "usage_ledger",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=True),
        sa.Column("artist_id", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('artist_activation', 'download_bytes')",
            name="ck_usage_ledger_kind",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_usage_ledger_user_id_kind_created_at",
        "usage_ledger",
        ["user_id", "kind", "created_at"],
    )

    op.add_column("notifications", sa.Column("dedupe_key", sa.String(length=200), nullable=True))
    op.add_column(
        "notifications",
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_unique_constraint(
        "uq_notifications_dedupe_key", "notifications", ["dedupe_key"]
    )

    op.add_column(
        "scheduler_runs",
        sa.Column("occurrence", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("scheduler_runs", sa.Column("revision", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("scheduler_runs", "revision")
    op.drop_column("scheduler_runs", "occurrence")

    op.drop_constraint("uq_notifications_dedupe_key", "notifications", type_="unique")
    op.drop_column("notifications", "delivered_at")
    op.drop_column("notifications", "dedupe_key")

    op.drop_index("ix_usage_ledger_user_id_kind_created_at", table_name="usage_ledger")
    op.drop_table("usage_ledger")

    op.execute("DELETE FROM jobs WHERE status = 'rejected'")
    op.drop_index("ix_job_runs_job_id", table_name="job_runs")
    op.drop_table("job_runs")

    op.drop_constraint("ck_jobs_status", "jobs", type_="check")
    op.create_check_constraint("ck_jobs_status", "jobs", _OLD_JOB_STATUSES)
