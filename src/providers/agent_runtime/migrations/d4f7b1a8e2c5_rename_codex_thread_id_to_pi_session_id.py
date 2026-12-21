"""rename codex_thread_id to pi_session_id on agent_ticket

迁移 ID: d4f7b1a8e2c5
父迁移: c8e4a2d9f1b3
创建时间: 2026-12-21 17:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "d4f7b1a8e2c5"
down_revision: str | Sequence[str] | None = "c8e4a2d9f1b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade(name: str = "") -> None:
    if name:
        return

    with op.batch_alter_table("agent_ticket", schema=None) as batch_op:
        batch_op.alter_column(
            "codex_thread_id",
            new_column_name="pi_session_id",
            existing_type=sa.String(length=128),
            existing_nullable=True,
        )


def downgrade(name: str = "") -> None:
    if name:
        return

    with op.batch_alter_table("agent_ticket", schema=None) as batch_op:
        batch_op.alter_column(
            "pi_session_id",
            new_column_name="codex_thread_id",
            existing_type=sa.String(length=128),
            existing_nullable=True,
        )
