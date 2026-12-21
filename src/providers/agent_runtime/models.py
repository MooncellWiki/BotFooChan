"""SuperAgent 持久化 ORM 模型（票据、报告、草稿、工作区、审批人与规则库）。"""

from datetime import UTC, datetime
from typing import Any

from nonebot import require

require("nonebot_plugin_orm")
from nonebot_plugin_orm import Model
from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class WikiWorkspace(Model):
    """按群/会话作用域维护的 Wiki 工作区配置。"""

    __tablename__ = "wiki_workspace"

    scope_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    """会话标识（与 chat_history.scope_id 一致，如 QQ group_openid）"""
    label: Mapped[str] = mapped_column(String(128), default="")
    """便于识别的群名/备注"""
    platform: Mapped[str] = mapped_column(String(32), default="qq")
    """所属平台（qq / feishu / discord 等）"""
    default_site: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """默认 Wiki 站点：mooncell / prts / both / None"""
    wiki_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    """是否在本会话启用 SuperAgent Wiki Worker 派单"""
    allow_sandbox: Mapped[bool] = mapped_column(Boolean, default=True)
    """是否允许 Worker 写入机器人沙盒页"""
    allow_direct_write: Mapped[bool] = mapped_column(Boolean, default=True)
    """审批通过后是否允许直接提交写入主空间"""
    allow_proactive_notify: Mapped[bool] = mapped_column(Boolean, default=False)
    """QQ 被动回复 5 分钟窗口过期后，是否允许消耗 1 次主动推送额度交付"""
    extra_instructions: Mapped[str] = mapped_column(Text, default="")
    """本工作区专属补充提示词"""
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class WikiApprover(Model):
    """Wiki 写入审批人（适配 QQ 官方机器人拿不到群管角色的现实约束）。"""

    __tablename__ = "wiki_approver"
    __table_args__ = (
        UniqueConstraint("scope_id", "user_id", name="uq_wiki_approver_scope_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope_id: Mapped[str] = mapped_column(String(128), index=True)
    """生效群作用域；``*`` 表示全局审批人"""
    user_id: Mapped[str] = mapped_column(String(128), index=True)
    """用户 ID（QQ 官方机器人为 member_openid）"""
    display_name: Mapped[str] = mapped_column(String(128), default="")
    """群内昵称/备注"""
    wiki_username: Mapped[str] = mapped_column(String(128), default="")
    """可选的 MediaWiki 用户名，写入 Edit Summary 用于审计归责"""
    sites: Mapped[list[str]] = mapped_column(JSON, default=lambda: ["*"])
    """有权批准的站点列表，如 ``["mooncell"]`` 或 ``["*"]``"""
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    """状态：active（已授权） / pending（待超管确认）"""
    added_by: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class AgentTicket(Model):
    """一张 Super 派发给 Worker 的任务票据。

    不存冗余的 stage 字段——实时阶段由 :func:`.stage.derive_stage` 按事实派生。
    """

    __tablename__ = "agent_ticket"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    """乐观递增版本号，每次变更 +1"""
    scope_id: Mapped[str] = mapped_column(String(128), index=True)
    adapter: Mapped[str] = mapped_column(String(32), default="qq")
    bot_id: Mapped[str] = mapped_column(String(64), default="")
    target_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    """出站回投地址（如 group_openid / user_openid / channel_id）"""
    requester_id: Mapped[str] = mapped_column(String(128), default="")
    requester_name: Mapped[str] = mapped_column(String(128), default="")
    title: Mapped[str] = mapped_column(String(128))
    goal: Mapped[str] = mapped_column(Text)
    context_text: Mapped[str] = mapped_column(Text, default="")
    site: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    priority: Mapped[str] = mapped_column(String(16), default="normal")
    """urgent / normal / low"""
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    """open / ended"""
    assignment: Mapped[str] = mapped_column(String(16), default="idle", index=True)
    """idle / queued / running / ended"""
    outcome: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    """ready / waiting_approval / committed / rejected / blocked / failed / cancelled"""
    delivered: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    """最新产出/结果是否已送达聊天群"""
    delivery_ref_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True, index=True
    )
    """交付消息的 ref_idx / message_id，用于群内引用卡片直接审批"""
    trigger_msg_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    worker_step_cursor: Mapped[int] = mapped_column(Integer, default=0)
    last_step_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    stalled: Mapped[bool] = mapped_column(Boolean, default=False)
    worker_messages_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    """pydantic-ai ModelMessagesTypeAdapter 序列化历史，用于 cancel/blocked 后冷续"""
    codex_thread_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    """Codex CLI 会话线程 ID，用于 ``codex exec resume`` 冷续原工作区上下文"""
    worker_trace: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    """Worker 最近的工具调用轨迹（供 Super peek 与 WebUI 展示）"""
    ended_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AgentTicketReport(Model):
    """票据的结构化进展与汇报记录（仅追加）。"""

    __tablename__ = "agent_ticket_report"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("agent_ticket.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(24))
    """progress/ready/draft/blocked/failed/approved/committed/rejected/note"""
    actor: Mapped[str] = mapped_column(String(128), default="worker")
    summary: Mapped[str] = mapped_column(Text)
    question: Mapped[str | None] = mapped_column(Text, nullable=True)
    """结构化的「卡住等人回答的问题」，不从自然语言里猜"""
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )


class AgentTicketDraft(Model):
    """Worker 生成的 Wiki 页面修改草稿与审批提交记录。"""

    __tablename__ = "agent_ticket_draft"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("agent_ticket.id", ondelete="CASCADE"), index=True
    )
    site: Mapped[str] = mapped_column(String(32), index=True)
    page_title: Mapped[str] = mapped_column(String(256))
    namespace: Mapped[int] = mapped_column(Integer, default=0)
    base_rev_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """读取页面时的 revid，提交时作为 baserevid 乐观锁防覆盖"""
    base_timestamp: Mapped[str | None] = mapped_column(String(64), nullable=True)
    original_text: Mapped[str] = mapped_column(Text, default="")
    proposed_text: Mapped[str] = mapped_column(Text)
    unified_diff: Mapped[str] = mapped_column(Text, default="")
    added_lines: Mapped[int] = mapped_column(Integer, default=0)
    removed_lines: Mapped[int] = mapped_column(Integer, default=0)
    edit_summary: Mapped[str] = mapped_column(String(480), default="")
    parse_ok: Mapped[bool] = mapped_column(Boolean, default=True)
    parse_warnings: Mapped[list[str]] = mapped_column(JSON, default=list)
    lua_errors: Mapped[list[str]] = mapped_column(JSON, default=list)
    sandbox_title: Mapped[str | None] = mapped_column(String(256), nullable=True)
    sandbox_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    """pending / committed / rejected / superseded / conflict"""
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    committed_rev_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    committed_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    commit_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class WikiRule(Model):
    """分站点的 Wiki 编辑规范与避坑规则（L1 索引常驻 + L2 正文按需读）。"""

    __tablename__ = "wiki_rule"
    __table_args__ = (UniqueConstraint("site", "slug", name="uq_wiki_rule_site_slug"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site: Mapped[str] = mapped_column(String(32), index=True)
    """mooncell / prts / all"""
    slug: Mapped[str] = mapped_column(String(128))
    title: Mapped[str] = mapped_column(String(256))
    """L1 索引单行标题，推荐写成「当 <条件> 时，<动作>」"""
    content: Mapped[str] = mapped_column(Text)
    """L2 正文（示例、模板字段说明、注意事项）"""
    status: Mapped[str] = mapped_column(String(16), default="candidate", index=True)
    """candidate（待审核候选） / active（正式生效） / superseded（已作废）"""
    source: Mapped[str] = mapped_column(String(32), default="human")
    """human / correction"""
    created_by: Mapped[str] = mapped_column(String(128), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
