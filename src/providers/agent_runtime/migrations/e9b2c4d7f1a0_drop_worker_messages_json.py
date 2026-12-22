"""drop unused worker_messages_json column on agent_ticket

迁移 ID: e9b2c4d7f1a0
父迁移: d4f7b1a8e2c5
创建时间: 2026-12-22 16:45:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "e9b2c4d7f1a0"
down_revision: str | Sequence[str] | None = "d4f7b1a8e2c5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade(name: str = "") -> None:
    if name:
        return

    # 直接执行原生 ALTER TABLE DROP COLUMN（SQLite >= 3.35 支持），避免
    # batch_alter_table 重建并删除 agent_ticket 时在 foreign_keys=ON 下级联清空
    # agent_ticket_draft / agent_ticket_report 子表数据。
    op.drop_column("agent_ticket", "worker_messages_json")


def downgrade(name: str = "") -> None:
    if name:
        return

    op.add_column(
        "agent_ticket", sa.Column("worker_messages_json", sa.Text(), nullable=True)
    )
