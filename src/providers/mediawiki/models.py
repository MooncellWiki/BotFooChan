"""MediaWiki 数据模型与异常类型。"""

from dataclasses import dataclass, field


class MediaWikiError(RuntimeError):
    """MediaWiki API 返回业务错误或权限被本地边界拦截。"""

    def __init__(self, site: str, code: str, info: str) -> None:
        self.site = site
        self.code = code
        self.info = info
        super().__init__(f"[{site}] MediaWiki error ({code}): {info}")


class EditConflictError(MediaWikiError):
    """提交编辑时页面已被他人更新（baserevid 冲突）。"""


class NamespaceDeniedError(MediaWikiError):
    """目标页面所在命名空间不在允许编辑范围内。"""


@dataclass(frozen=True)
class PageContent:
    site: str
    title: str
    page_id: int | None
    namespace: int
    exists: bool
    content: str
    rev_id: int | None
    timestamp: str | None
    content_model: str
    url: str


@dataclass(frozen=True)
class SearchHit:
    title: str
    page_id: int
    snippet: str
    size: int
    timestamp: str


@dataclass(frozen=True)
class RevisionEntry:
    rev_id: int
    parent_id: int
    user: str
    timestamp: str
    size: int
    comment: str


@dataclass(frozen=True)
class RecentChangeEntry:
    rc_id: int
    rev_id: int
    old_rev_id: int
    title: str
    namespace: int
    user: str
    timestamp: str
    comment: str
    change_type: str
    minor: bool
    bot: bool


@dataclass(frozen=True)
class ParseCheckResult:
    ok: bool
    title: str
    html_preview: str
    warnings: list[str] = field(default_factory=list)
    lua_errors: list[str] = field(default_factory=list)
    missing_links: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    templates: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class EditResult:
    site: str
    title: str
    result: str
    page_id: int | None
    old_rev_id: int | None
    new_rev_id: int | None
    timestamp: str | None
    url: str
    nochange: bool = False
