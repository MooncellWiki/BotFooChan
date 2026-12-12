"""分站点 Wiki 编辑规范库（借鉴 Super-110 的 L1 索引 + L2 正文 + 候选审核晋升）。"""

import re

from nonebot_plugin_orm import get_session
from sqlalchemy import select

from .models import WikiRule

_SLUG_CLEAN = re.compile(r"[^a-z0-9\u4e00-\u9fff\-_]+")


def normalize_slug(raw: str) -> str:
    slug = _SLUG_CLEAN.sub("-", raw.strip().lower()).strip("-")
    return slug[:120] or "rule"


async def list_rules(
    *, site: str | None = None, status: str | None = None
) -> list[WikiRule]:
    async with get_session() as session:
        stmt = select(WikiRule).order_by(WikiRule.site, WikiRule.id.desc())
        if site is not None:
            stmt = stmt.where(WikiRule.site.in_([site, "all"]))
        if status is not None:
            stmt = stmt.where(WikiRule.status == status)
        return list((await session.scalars(stmt)).all())


async def get_rule(site: str, slug: str) -> WikiRule | None:
    async with get_session() as session:
        return await session.scalar(
            select(WikiRule).where(
                WikiRule.site.in_([site, "all"]),
                WikiRule.slug == slug,
                WikiRule.status == "active",
            )
        )


async def format_l1_index(site: str | None) -> str:
    """生成给 Worker 注入的 L1 规则目录（仅标题与 slug，正文按需用工具读取）。"""
    sites = [site, "all"] if site else ["mooncell", "prts", "all"]
    async with get_session() as session:
        rows = (
            await session.scalars(
                select(WikiRule)
                .where(WikiRule.site.in_(sites), WikiRule.status == "active")
                .order_by(WikiRule.site, WikiRule.id)
                .limit(120)
            )
        ).all()
    if not rows:
        return "（当前站点尚无已激活的编辑规范条目）"
    return "\n".join(f"- [{r.site}/{r.slug}] {r.title}" for r in rows)


async def propose_rule_candidate(
    *,
    site: str,
    slug: str,
    title: str,
    content: str,
    created_by: str,
    source: str = "correction",
) -> WikiRule:
    """从群内纠偏或编辑反馈写入一条待审核候选规则（不会直接生效污染上下文）。"""
    clean_slug = normalize_slug(slug)
    async with get_session() as session:
        existing = await session.scalar(
            select(WikiRule).where(WikiRule.site == site, WikiRule.slug == clean_slug)
        )
        if existing is not None and existing.status == "active":
            clean_slug = f"{clean_slug}-update"
            existing = await session.scalar(
                select(WikiRule).where(
                    WikiRule.site == site, WikiRule.slug == clean_slug
                )
            )
        if existing is None:
            row = WikiRule(
                site=site,
                slug=clean_slug,
                title=title.strip()[:250],
                content=content.strip(),
                status="candidate",
                source=source,
                created_by=created_by,
            )
            session.add(row)
        else:
            existing.title = title.strip()[:250]
            existing.content = content.strip()
            existing.status = "candidate"
            existing.source = source
            existing.created_by = created_by
            row = existing
        await session.commit()
        await session.refresh(row)
        return row


async def save_rule(
    *,
    site: str,
    slug: str,
    title: str,
    content: str,
    status: str = "active",
    created_by: str = "admin",
) -> WikiRule:
    clean_slug = normalize_slug(slug)
    async with get_session() as session:
        row = await session.scalar(
            select(WikiRule).where(WikiRule.site == site, WikiRule.slug == clean_slug)
        )
        if row is None:
            row = WikiRule(
                site=site,
                slug=clean_slug,
                title=title.strip()[:250],
                content=content.strip(),
                status=status,
                source="human",
                created_by=created_by,
            )
            session.add(row)
        else:
            row.title = title.strip()[:250]
            row.content = content.strip()
            row.status = status
        await session.commit()
        await session.refresh(row)
        return row


async def update_rule_status(rule_id: int, status: str) -> WikiRule | None:
    async with get_session() as session:
        row = await session.get(WikiRule, rule_id)
        if row is None:
            return None
        row.status = status
        await session.commit()
        await session.refresh(row)
        return row
