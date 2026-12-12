"""票据实时阶段派生（借鉴 Super-110：stage 不落库，按事实表驱动实时计算）。"""

from collections.abc import Sequence
from typing import Literal

from .models import AgentTicket, AgentTicketDraft, AgentTicketReport

TicketStage = Literal[
    "ended",
    "waiting_approval",
    "waiting_answer",
    "working_stalled",
    "working",
    "queued",
    "ready_to_deliver",
    "failed",
    "idle",
]

STAGE_LABELS: dict[TicketStage, str] = {
    "ended": "已结束",
    "waiting_approval": "待审批",
    "waiting_answer": "等人回答",
    "working_stalled": "可能卡顿",
    "working": "执行中",
    "queued": "排队中",
    "ready_to_deliver": "待交付",
    "failed": "执行失败",
    "idle": "已暂停",
}


def derive_stage(
    ticket: AgentTicket,
    latest_report: AgentTicketReport | None = None,
    drafts: Sequence[AgentTicketDraft] = (),
) -> TicketStage:
    """自上而下按优先级派生票据阶段，确保状态真相唯一。"""
    if ticket.status == "ended":
        return "ended"
    if ticket.assignment == "running":
        return "working_stalled" if ticket.stalled else "working"
    if ticket.assignment == "queued":
        return "queued"
    if any(d.status in {"pending", "conflict"} for d in drafts):
        return "waiting_approval"
    if (
        latest_report is not None
        and latest_report.kind == "blocked"
        and latest_report.question
    ) or ticket.outcome == "blocked":
        return "waiting_answer"
    if ticket.outcome == "ready" and not ticket.delivered:
        return "ready_to_deliver"
    if ticket.outcome == "failed":
        return "failed"
    return "idle"
