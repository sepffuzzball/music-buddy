"""Procrastinate queue schema.

Revision ID: 0002_queue
Revises: 0001_initial
Create Date: 2026-12-17 00:01:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from procrastinate.schema import SchemaManager

revision: str = "0002_queue"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    already_installed = bind.execute(
        sa.text("SELECT to_regclass('public.procrastinate_jobs') IS NOT NULL")
    ).scalar_one()
    if already_installed:
        # Older deployments may already have the worker-created queue schema.
        return
    schema_sql = SchemaManager.get_schema().replace("%", "%%")
    bind.exec_driver_sql(schema_sql)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.exec_driver_sql(
        """
        DO $$
        DECLARE
            fn record;
        BEGIN
            FOR fn IN
                SELECT p.oid::regprocedure AS signature
                FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public'
                  AND starts_with(p.proname, 'procrastinate_')
            LOOP
                EXECUTE 'DROP FUNCTION ' || fn.signature || ' CASCADE';
            END LOOP;
        END $$;
        DROP TABLE IF EXISTS procrastinate_events CASCADE;
        DROP TABLE IF EXISTS procrastinate_periodic_defers CASCADE;
        DROP TABLE IF EXISTS procrastinate_jobs CASCADE;
        DROP TABLE IF EXISTS procrastinate_workers CASCADE;
        DROP TYPE IF EXISTS procrastinate_job_to_defer_v2 CASCADE;
        DROP TYPE IF EXISTS procrastinate_lock_mode CASCADE;
        DROP TYPE IF EXISTS procrastinate_job_event_type CASCADE;
        DROP TYPE IF EXISTS procrastinate_job_status CASCADE;
        """
    )
