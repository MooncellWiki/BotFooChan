"""add codex_thread_id to agent_ticket

迁移 ID: c8e4a2d9f1b3
父迁移: b1a9f4c2e8d0
创建时间: 2026-12-21 14:40:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "c8e4a2d9f1b3"
down_revision: str | Sequence[str] | None = "b1a9f4c2e8d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade(name: str = "") -> None:
    if name:
        return

    with op.batch_alter_table("agent_ticket", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("codex_thread_id", sa.String(length=128), nullable=True)
        )


def downgrade(name: str = "") -> None:
    if name:
        return

    with op.batch_alter_table("agent_ticket", schema=None) as batch_op:
        batch_op.drop_column("codex_thread_id")
