"""用远程 Playwright 把 Wiki 编辑草稿渲染为高可读性 Diff 审阅卡片。"""

from functools import cache

import jinja2
from nonebot_plugin_htmlrender import render_html

from .models import AgentTicket, AgentTicketDraft

CARD_WIDTH = 720
MAX_DIFF_LINES = 90

_CSS = """
:root {
  --bg: #ffffff;
  --surface: #f7f8fa;
  --line: #e5e7eb;
  --text: #111827;
  --muted: #6b7280;
  --mono: "Sarasa Mono SC", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: "Sarasa UI SC", "PingFang SC", "Microsoft YaHei",
    "Noto Sans CJK SC", system-ui, sans-serif;
  font-size: 14px;
  line-height: 1.6;
}
.card { padding: 18px 20px 20px; display: flex; flex-direction: column; gap: 12px; }
.header {
  display: flex; align-items: center; justify-content: space-between; gap: 10px;
}
.title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.badge {
  display: inline-flex; align-items: center; padding: 2px 9px; border-radius: 999px;
  font-size: 12px; font-weight: 600;
}
.badge.mooncell { background: #e0ecff; color: #1d4ed8; }
.badge.prts { background: #dff7f5; color: #0f766e; }
.badge.other { background: #ede9fe; color: #6d28d9; }
.ticket-id { font-family: var(--mono); font-size: 13px; color: var(--muted); }
.page-title { font-size: 17px; font-weight: 700; word-break: break-all; }
.meta {
  display: flex; flex-wrap: wrap; gap: 12px; font-size: 12.5px; color: var(--muted);
  padding: 8px 12px; background: var(--surface); border: 1px solid var(--line);
  border-radius: 10px;
}
.stat-add { color: #15803d; font-weight: 600; font-family: var(--mono); }
.stat-del { color: #b91c1c; font-weight: 600; font-family: var(--mono); }
.banner {
  padding: 8px 12px; border-radius: 10px; font-size: 13px;
  border: 1px solid var(--line);
}
.banner.ok { background: #f0fdf4; border-color: #bbf7d0; color: #166534; }
.banner.warn { background: #fffbeb; border-color: #fde68a; color: #92400e; }
.banner.err { background: #fef2f2; border-color: #fecaca; color: #991b1b; }
.banner ul { margin: 4px 0 0 18px; padding: 0; }
.diff-box {
  border: 1px solid var(--line); border-radius: 10px; overflow: hidden;
  font-family: var(--mono); font-size: 12px; line-height: 1.55;
}
.diff-line {
  padding: 1px 10px; white-space: pre-wrap; word-break: break-all;
}
.diff-line.hunk {
  background: #eff6ff; color: #1e40af; font-weight: 600; padding: 3px 10px;
}
.diff-line.add { background: #ecfdf5; color: #14532d; }
.diff-line.del { background: #fef2f2; color: #7f1d1d; }
.diff-line.ctx { background: #ffffff; color: #374151; }
.diff-line.hdr { background: #f3f4f6; color: #4b5563; font-weight: 600; }
.truncated {
  padding: 6px 10px; background: var(--surface); color: var(--muted);
  font-size: 12px; border-top: 1px solid var(--line); text-align: center;
}
.footer {
  padding: 10px 12px; background: #f8fafc; border: 1px dashed #cbd5e1;
  border-radius: 10px; font-size: 12.5px; color: #334155;
}
"""

_TEMPLATE = """
<!DOCTYPE html>
<html lang="zh">
<head>
  <meta charset="utf-8">
  <style>{{ css|safe }}</style>
</head>
<body>
  <main class="card">
    <div class="header">
      <div class="title-row">
        <span class="badge {{ site_class }}">{{ site_label }}</span>
        <span class="ticket-id">工单 #{{ ticket.id }} · 草稿 #{{ draft.id }}</span>
      </div>
      <div>
        <span class="stat-add">+{{ draft.added_lines }}</span>
        <span class="stat-del">-{{ draft.removed_lines }}</span>
      </div>
    </div>

    <div class="page-title">{{ draft.page_title }}</div>

    <div class="meta">
      <span>基线版本：{{ draft.base_rev_id or '新建页面' }}</span>
      <span>命名空间：{{ draft.namespace }}</span>
      <span>摘要：{{ draft.edit_summary or ticket.title }}</span>
      {% if draft.sandbox_title %}
      <span>沙盒：{{ draft.sandbox_title }}</span>
      {% endif %}
    </div>

    {% if draft.lua_errors %}
    <div class="banner err">
      <strong>MediaWiki 解析检测到错误（请务必先核查或打回重改）：</strong>
      <ul>{% for e in draft.lua_errors[:6] %}<li>{{ e }}</li>{% endfor %}</ul>
    </div>
    {% elif draft.parse_warnings %}
    <div class="banner warn">
      <strong>解析校验通过，但有以下提示：</strong>
      <ul>{% for w in draft.parse_warnings[:6] %}<li>{{ w }}</li>{% endfor %}</ul>
    </div>
    {% else %}
    <div class="banner ok">MediaWiki action=parse 校验通过（无模板/Lua 报错）</div>
    {% endif %}

    {% if diff_rows %}
    <div class="diff-box">
      {% for kind, line in diff_rows %}
      <div class="diff-line {{ kind }}">{{ line }}</div>
      {% endfor %}
      {% if truncated > 0 %}
      <div class="truncated">
        其余 {{ truncated }} 行已省略，完整 Diff 请在管理后台审阅
      </div>
      {% endif %}
    </div>
    {% endif %}

    <div class="footer">
      审批指引：授权管理员可直接<strong>引用本图回复「批准」</strong>写入 Wiki；
      回复修改意见将让下属重改；回复「驳回」关闭工单。
    </div>
  </main>
</body>
</html>
"""


@cache
def _template() -> jinja2.Template:
    return jinja2.Environment(autoescape=True).from_string(_TEMPLATE)


def _classify_diff_lines(diff_text: str) -> tuple[list[tuple[str, str]], int]:
    raw_lines = diff_text.splitlines()
    rows: list[tuple[str, str]] = []
    for line in raw_lines[:MAX_DIFF_LINES]:
        if line.startswith(("+++", "---")):
            rows.append(("hdr", line))
        elif line.startswith("@@"):
            rows.append(("hunk", line))
        elif line.startswith("+"):
            rows.append(("add", line))
        elif line.startswith("-"):
            rows.append(("del", line))
        else:
            rows.append(("ctx", line))
    return rows, max(0, len(raw_lines) - MAX_DIFF_LINES)


async def render_draft_card(
    ticket: AgentTicket,
    draft: AgentTicketDraft,
    *,
    site_label: str | None = None,
) -> bytes:
    """将单份 Wiki 编辑草稿渲染为 PNG 字节流。"""
    diff_rows, truncated = _classify_diff_lines(draft.unified_diff)
    site_class = draft.site if draft.site in {"mooncell", "prts"} else "other"
    html = _template().render(
        css=_CSS,
        ticket=ticket,
        draft=draft,
        site_class=site_class,
        site_label=site_label or draft.site.upper(),
        diff_rows=diff_rows,
        truncated=truncated,
    )
    rendered = await render_html(html, width=CARD_WIDTH, device_pixel_ratio=2.0)
    return rendered.data
