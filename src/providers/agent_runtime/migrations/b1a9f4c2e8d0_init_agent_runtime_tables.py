"""init agent runtime tables

迁移 ID: b1a9f4c2e8d0
父迁移:
创建时间: 2026-12-12 21:40:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "b1a9f4c2e8d0"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = ("agent_runtime",)
depends_on: str | Sequence[str] | None = None


def upgrade(name: str = "") -> None:
    if name:
        return

    op.create_table(
        "wiki_workspace",
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("label", sa.String(length=128), nullable=False),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("default_site", sa.String(length=32), nullable=True),
        sa.Column("wiki_enabled", sa.Boolean(), nullable=False),
        sa.Column("allow_sandbox", sa.Boolean(), nullable=False),
        sa.Column("allow_direct_write", sa.Boolean(), nullable=False),
        sa.Column("allow_proactive_notify", sa.Boolean(), nullable=False),
        sa.Column("extra_instructions", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("scope_id", name=op.f("pk_wiki_workspace")),
        info={"bind_key": "agent_runtime"},
    )

    op.create_table(
        "wiki_approver",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("user_id", sa.String(length=128), nullable=False),
        sa.Column("display_name", sa.String(length=128), nullable=False),
        sa.Column("wiki_username", sa.String(length=128), nullable=False),
        sa.Column("sites", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("added_by", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_wiki_approver")),
        sa.UniqueConstraint("scope_id", "user_id", name="uq_wiki_approver_scope_user"),
        info={"bind_key": "agent_runtime"},
    )
    with op.batch_alter_table("wiki_approver", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_wiki_approver_scope_id"), ["scope_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_wiki_approver_user_id"), ["user_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_wiki_approver_status"), ["status"], unique=False
        )

    op.create_table(
        "agent_ticket",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("adapter", sa.String(length=32), nullable=False),
        sa.Column("bot_id", sa.String(length=64), nullable=False),
        sa.Column("target_json", sa.JSON(), nullable=False),
        sa.Column("requester_id", sa.String(length=128), nullable=False),
        sa.Column("requester_name", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=128), nullable=False),
        sa.Column("goal", sa.Text(), nullable=False),
        sa.Column("context_text", sa.Text(), nullable=False),
        sa.Column("site", sa.String(length=32), nullable=True),
        sa.Column("priority", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("assignment", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=32), nullable=True),
        sa.Column("delivered", sa.Boolean(), nullable=False),
        sa.Column("delivery_ref_id", sa.String(length=128), nullable=True),
        sa.Column("trigger_msg_id", sa.String(length=128), nullable=True),
        sa.Column("worker_step_cursor", sa.Integer(), nullable=False),
        sa.Column("last_step_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stalled", sa.Boolean(), nullable=False),
        sa.Column("worker_messages_json", sa.Text(), nullable=True),
        sa.Column("worker_trace", sa.JSON(), nullable=False),
        sa.Column("ended_reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_ticket")),
        info={"bind_key": "agent_runtime"},
    )
    with op.batch_alter_table("agent_ticket", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_scope_id"), ["scope_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_site"), ["site"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_status"), ["status"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_assignment"), ["assignment"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_outcome"), ["outcome"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_delivered"), ["delivered"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_delivery_ref_id"),
            ["delivery_ref_id"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_created_at"), ["created_at"], unique=False
        )

    op.create_table(
        "agent_ticket_report",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("ticket_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("question", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["ticket_id"],
            ["agent_ticket.id"],
            name=op.f("fk_agent_ticket_report_ticket_id_agent_ticket"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_ticket_report")),
        info={"bind_key": "agent_runtime"},
    )
    with op.batch_alter_table("agent_ticket_report", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_report_ticket_id"), ["ticket_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_report_created_at"),
            ["created_at"],
            unique=False,
        )

    op.create_table(
        "agent_ticket_draft",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("ticket_id", sa.Integer(), nullable=False),
        sa.Column("site", sa.String(length=32), nullable=False),
        sa.Column("page_title", sa.String(length=256), nullable=False),
        sa.Column("namespace", sa.Integer(), nullable=False),
        sa.Column("base_rev_id", sa.Integer(), nullable=True),
        sa.Column("base_timestamp", sa.String(length=64), nullable=True),
        sa.Column("original_text", sa.Text(), nullable=False),
        sa.Column("proposed_text", sa.Text(), nullable=False),
        sa.Column("unified_diff", sa.Text(), nullable=False),
        sa.Column("added_lines", sa.Integer(), nullable=False),
        sa.Column("removed_lines", sa.Integer(), nullable=False),
        sa.Column("edit_summary", sa.String(length=480), nullable=False),
        sa.Column("parse_ok", sa.Boolean(), nullable=False),
        sa.Column("parse_warnings", sa.JSON(), nullable=False),
        sa.Column("lua_errors", sa.JSON(), nullable=False),
        sa.Column("sandbox_title", sa.String(length=256), nullable=True),
        sa.Column("sandbox_url", sa.String(length=512), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("approved_by", sa.String(length=128), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("committed_rev_id", sa.Integer(), nullable=True),
        sa.Column("committed_url", sa.String(length=512), nullable=True),
        sa.Column("commit_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["ticket_id"],
            ["agent_ticket.id"],
            name=op.f("fk_agent_ticket_draft_ticket_id_agent_ticket"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_ticket_draft")),
        info={"bind_key": "agent_runtime"},
    )
    with op.batch_alter_table("agent_ticket_draft", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_draft_ticket_id"), ["ticket_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_draft_site"), ["site"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_agent_ticket_draft_status"), ["status"], unique=False
        )

    op.create_table(
        "wiki_rule",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("site", sa.String(length=32), nullable=False),
        sa.Column("slug", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=256), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_wiki_rule")),
        sa.UniqueConstraint("site", "slug", name="uq_wiki_rule_site_slug"),
        info={"bind_key": "agent_runtime"},
    )
    with op.batch_alter_table("wiki_rule", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_wiki_rule_site"), ["site"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_wiki_rule_status"), ["status"], unique=False
        )


def downgrade(name: str = "") -> None:
    if name:
        return

    with op.batch_alter_table("wiki_rule", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_wiki_rule_status"))
        batch_op.drop_index(batch_op.f("ix_wiki_rule_site"))
    op.drop_table("wiki_rule")

    with op.batch_alter_table("agent_ticket_draft", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_agent_ticket_draft_status"))
        batch_op.drop_index(batch_op.f("ix_agent_ticket_draft_site"))
        batch_op.drop_index(batch_op.f("ix_agent_ticket_draft_ticket_id"))
    op.drop_table("agent_ticket_draft")

    with op.batch_alter_table("agent_ticket_report", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_agent_ticket_report_created_at"))
        batch_op.drop_index(batch_op.f("ix_agent_ticket_report_ticket_id"))
    op.drop_table("agent_ticket_report")

    with op.batch_alter_table("agent_ticket", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_agent_ticket_created_at"))
        batch_op.drop_index(batch_op.f("ix_agent_ticket_delivery_ref_id"))
        batch_op.drop_index(batch_op.f("ix_agent_ticket_delivered"))
        batch_op.drop_index(batch_op.f("ix_agent_ticket_outcome"))
        batch_op.drop_index(batch_op.f("ix_agent_ticket_assignment"))
        batch_op.drop_index(batch_op.f("ix_agent_ticket_status"))
        batch_op.drop_index(batch_op.f("ix_agent_ticket_site"))
        batch_op.drop_index(batch_op.f("ix_agent_ticket_scope_id"))
    op.drop_table("agent_ticket")

    with op.batch_alter_table("wiki_approver", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_wiki_approver_status"))
        batch_op.drop_index(batch_op.f("ix_wiki_approver_user_id"))
        batch_op.drop_index(batch_op.f("ix_wiki_approver_scope_id"))
    op.drop_table("wiki_approver")

    op.drop_table("wiki_workspace")
