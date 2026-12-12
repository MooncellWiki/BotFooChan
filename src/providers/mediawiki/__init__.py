"""MediaWiki 1.43 多站点统一 Provider（Mooncell / PRTS）。"""

import difflib

from .client import MediaWikiClient as MediaWikiClient
from .client import get_client as get_client
from .client import get_site_config as get_site_config
from .client import list_sites as list_sites
from .client import resolve_site_key as resolve_site_key
from .config import Config as Config
from .config import ScopedConfig as ScopedConfig
from .config import SiteConfig as SiteConfig
from .config import mw_config as mw_config
from .models import EditConflictError as EditConflictError
from .models import EditResult as EditResult
from .models import MediaWikiError as MediaWikiError
from .models import NamespaceDeniedError as NamespaceDeniedError
from .models import PageContent as PageContent
from .models import ParseCheckResult as ParseCheckResult
from .models import RecentChangeEntry as RecentChangeEntry
from .models import RevisionEntry as RevisionEntry
from .models import SearchHit as SearchHit


def compute_unified_diff(
    old_text: str,
    new_text: str,
    title: str,
    *,
    context_lines: int = 3,
) -> tuple[str, int, int]:
    """计算 Unified Diff 并统计增删行数：返回 ``(diff_text, added, removed)``。"""
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{title}",
            tofile=f"b/{title}",
            n=context_lines,
        )
    )
    added = sum(
        1 for line in diff_lines if line.startswith("+") and not line.startswith("+++")
    )
    removed = sum(
        1 for line in diff_lines if line.startswith("-") and not line.startswith("---")
    )
    return "".join(diff_lines), added, removed
