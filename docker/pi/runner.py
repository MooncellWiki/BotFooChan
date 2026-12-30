"""Wiki Worker Sidecar HTTP Runner（基于 ``@earendil-works/pi-coding-agent``）。

为 BotFooChan 的 SuperAgent 提供容器内隔离的 Pi Coding Agent 执行服务：
- 仅在 Docker 内网暴露 8099 端口，业务接口支持 Bearer Token 校验；
- 走标准 OpenAI Responses / Chat Completions / Anthropic Messages API，
  支持任意自定义模型（GPT / DeepSeek / Kimi / Claude）；
- 按工单在 ``/data/workspaces/ticket-{id}`` 准备独立工作区、工具软链
  （``tools/seraph``、``tools/fgo-wikibot``、``tools/torappu``、``shared``）、
  工单专属 ``AGENTS.md`` 与隔离的 ``.pi/agent/{models,settings}.json``；
- MediaWiki 凭据永不进入容器，且子 Shell 通过 ``shellCommandPrefix`` 清除
  LLM API Key 环境变量；
- 以 ``pi --mode json -p`` 执行并将精简后的 NDJSON 事件流实时透传回 BotFooChan，
  附带心跳保活、超时兜底与进程组级取消。
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import time
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

WORKSPACES_DIR = Path(os.environ.get("WORKSPACES_DIR", "/data/workspaces"))
SHARED_DIR = Path(os.environ.get("SHARED_DIR", "/data/shared"))
RUNTIME_DIR = Path(os.environ.get("RUNTIME_DIR", "/run/wiki-tickets"))
TOOLS_DIR = Path(os.environ.get("TOOLS_DIR", "/opt/tools"))
RUNNER_TOKEN = os.environ.get("PI_RUNNER_TOKEN", "").strip()
WORKSPACE_TTL_HOURS = int(os.environ.get("WORKSPACE_TTL_HOURS", "168"))
MAX_WORKSPACES = int(os.environ.get("MAX_WORKSPACES", "60"))
HEARTBEAT_INTERVAL_SEC = 15.0

_PI_API_MAP: dict[str, str] = {
    "responses": "openai-responses",
    "chat": "openai-completions",
    "anthropic": "anthropic-messages",
}

_PI_AI_MODELS_JS = Path(
    "/opt/pi-cli/node_modules/@earendil-works/pi-ai/dist/models.generated.js"
)

# Claude 4.6+ / 5+ 在 Anthropic Messages API 下需要 adaptive thinking
# （thinking.type="adaptive" + output_config.effort），旧式 budget 会被上游 400 拒绝；
# 优先从 Pi 内置目录读取各模型精确能力声明，未命中目录的新版 Claude 再回退正则。
_ANTHROPIC_ADAPTIVE_THINKING_RE = re.compile(
    r"(?:^|/)claude-(?:opus|sonnet|haiku|fable|mythos)-"
    r"(?:4[.-](?:[6-9]|\d{2,})|(?:[5-9]|\d{2,})(?:[.-]\d+)?)(?:$|[.-])"
)

_FIRST_PARTY_PROVIDERS = frozenset(
    {
        "anthropic",
        "openai",
        "google",
        "xai",
        "deepseek",
        "mistral",
        "groq",
        "moonshot",
        "kimi",
    }
)


def _uses_anthropic_adaptive_thinking(model_id: str) -> bool:
    return bool(_ANTHROPIC_ADAPTIVE_THINKING_RE.search(model_id.strip().lower()))


def _load_pi_model_catalog(
    models_js: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """从已安装的 @earendil-works/pi-ai 内置目录提取模型推理与 thinking 能力。"""
    path = models_js or _PI_AI_MODELS_JS
    if not path.is_file():
        return {}
    script = (
        "import { pathToFileURL } from 'node:url';"
        "const mod = await import(pathToFileURL(process.argv[1]).href);"
        "const firstParty = new Set(JSON.parse(process.argv[2]));"
        "const out = {};"
        "const score = (prov, id) => (firstParty.has(prov) ? 2 : 0)"
        " + (id.includes('/') ? 0 : 1);"
        "for (const [prov, models] of Object.entries(mod.MODELS || {})) {"
        "  for (const m of Object.values(models || {})) {"
        "    if (!m || !m.id || !m.api) continue;"
        "    const raw = m.id.toLowerCase();"
        "    const base = raw.split('/').pop();"
        "    const rec = {"
        "      prov,"
        "      firstParty: firstParty.has(prov),"
        "      reasoning: Boolean(m.reasoning),"
        "      forceAdaptiveThinking: Boolean(m.compat?.forceAdaptiveThinking),"
        "      thinkingLevelMap: m.thinkingLevelMap || null,"
        "      _s: score(prov, m.id),"
        "    };"
        "    for (const k of [`${m.api}::${base}`, `*::${base}`]) {"
        "      if (!out[k] || rec._s > out[k]._s) out[k] = rec;"
        "    }"
        "    if (firstParty.has(prov)) {"
        "      const fk = `fp::${base}`;"
        "      if (!out[fk] || rec._s > out[fk]._s) out[fk] = rec;"
        "    }"
        "  }"
        "}"
        "for (const v of Object.values(out)) delete v._s;"
        "process.stdout.write(JSON.stringify(out));"
    )
    try:
        raw = subprocess.check_output(
            [
                "node",
                "--input-type=module",
                "-e",
                script,
                str(path),
                json.dumps(sorted(_FIRST_PARTY_PROVIDERS)),
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_PI_MODEL_CATALOG: dict[str, dict[str, Any]] = _load_pi_model_catalog()


def _model_id_candidates(model_id: str) -> list[str]:
    norm = model_id.strip().lower()
    base = norm.rsplit("/", 1)[-1]
    candidates = [base]
    # 双向兼容 Claude 版本号的点号与短横线写法（如 4.7 <-> 4-7、5.2 <-> 5-2）
    dashed = re.sub(r"(claude-[a-z]+-\d+)\.(\d+)", r"\1-\2", base)
    if dashed not in candidates:
        candidates.append(dashed)
    dotted = re.sub(r"(claude-[a-z]+-\d+)-(\d+)", r"\1.\2", base)
    if dotted not in candidates:
        candidates.append(dotted)
    return candidates


def _lookup_pi_model_meta(
    model_id: str, pi_api: str, base_url: str = ""
) -> dict[str, Any] | None:
    candidates = _model_id_candidates(model_id)
    api_entry: dict[str, Any] | None = None
    fp_entry: dict[str, Any] | None = None
    any_entry: dict[str, Any] | None = None
    for cand in candidates:
        if api_entry is None:
            api_entry = _PI_MODEL_CATALOG.get(f"{pi_api}::{cand}")
        if fp_entry is None:
            fp_entry = _PI_MODEL_CATALOG.get(f"fp::{cand}")
        if any_entry is None:
            any_entry = _PI_MODEL_CATALOG.get(f"*::{cand}")

    if api_entry is None:
        return fp_entry or any_entry
    if api_entry.get("firstParty") or fp_entry is None:
        return api_entry

    # 第三方中转在同协议下可能带有自身限制（如 MiniMax 为 DeepSeek-Flash 禁用 off）；
    # base_url 明确命中该第三方时沿用其规则，否则优先第一方映射并保留 adaptive 标记
    api_prov = str(api_entry.get("prov") or "").lower().split("-", 1)[0]
    if api_prov and api_prov in base_url.lower():
        return api_entry

    merged = dict(fp_entry)
    if pi_api == "anthropic-messages" and api_entry.get("forceAdaptiveThinking"):
        merged["forceAdaptiveThinking"] = True
    return merged


_SENSITIVE_INHERITED_VARS = frozenset(
    {
        "PI_RUNNER_TOKEN",
        "BOTFOOCHAN_LLM_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "MOONSHOT_API_KEY",
        "KIMI_API_KEY",
        "WIKI_USERNAME",
        "WIKI_PASSWORD",
        "TORAPPU_AUTH_TOKEN",
    }
)

# Pi 的流式 token delta 事件体量很大，过滤后再转发给 BotFooChan，保留完整生命周期事件
_IGNORED_PI_EVENT_TYPES = frozenset({"message_update", "tool_execution_update"})


def _read_rev(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


def _detect_pi_version() -> str:
    pkg_json = Path(
        "/opt/pi-cli/node_modules/@earendil-works/pi-coding-agent/package.json"
    )
    if pkg_json.is_file():
        try:
            ver = str(
                json.loads(pkg_json.read_text(encoding="utf-8")).get("version", "")
            )
            if ver:
                return f"pi {ver}"
        except Exception:
            pass
    try:
        out = subprocess.check_output(
            ["pi", "--version"],
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
            env={**os.environ, "PI_OFFLINE": "1", "PI_TELEMETRY": "0"},
        )
        ver = out.strip().splitlines()[-1] if out.strip() else ""
        return f"pi {ver}" if ver else "pi unknown"
    except Exception as e:
        return f"unavailable ({e})"


def _detect_seraph_status() -> tuple[bool, str | None]:
    seraph_dir = TOOLS_DIR / "seraph"
    if not (seraph_dir / "seraph" / "__init__.py").is_file():
        return False, None
    rev = _read_rev(TOOLS_DIR / "seraph.rev")
    if rev != "unknown":
        return True, rev
    try:
        out = subprocess.check_output(
            [
                "git",
                "-c",
                "safe.directory=*",
                "-C",
                str(seraph_dir),
                "rev-parse",
                "--short",
                "HEAD",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
        ).strip()
        return True, out or "mounted"
    except Exception:
        return True, "mounted"


PI_VERSION = _detect_pi_version()
FGO_WIKIBOT_REV = _read_rev(TOOLS_DIR / "fgo-wikibot.rev")
TORAPPU_REV = _read_rev(TOOLS_DIR / "torappu.rev")


def _require_auth(authorization: str | None = Header(default=None)) -> None:
    if not RUNNER_TOKEN:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")
    provided = authorization.removeprefix("Bearer ").strip()
    if not secrets.compare_digest(provided, RUNNER_TOKEN):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid bearer token")


@dataclass
class _ActiveRun:
    ticket_id: int
    started_at: float
    process: asyncio.subprocess.Process | None = None
    run_id: str | None = None
    cancelled: bool = False


_active_runs: dict[int, _ActiveRun] = {}


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _rewrite_fgo_wikibot_config(workspace: Path) -> Path:
    """生成指向当前工单可写目录与共享解包目录的 fgo-wikibot 配置。"""
    src = TOOLS_DIR / "fgo-wikibot" / "config.toml"
    dst = workspace / "tools" / "fgo-wikibot.toml"
    base_text = src.read_text(encoding="utf-8") if src.is_file() else ""

    cache_dir = str((workspace / "scratch" / "wikibot_cache").resolve())
    report_dir = str((workspace / "out" / "wikibot_reports").resolve())
    state_path = str((workspace / "scratch" / "wikibot_state.json").resolve())
    game_data_dir = str(
        (SHARED_DIR / "seraph" / "asset" / "masterdata" / "cn").resolve()
    )

    paths_block = (
        "[paths]\n"
        f"cache_dir = {_toml_str(cache_dir)}\n"
        f"report_dir = {_toml_str(report_dir)}\n"
        f"state_path = {_toml_str(state_path)}\n"
        f"game_data_dir = {_toml_str(game_data_dir)}\n"
    )

    pattern = re.compile(r"(?ms)^\[paths\]\s*\n.*?(?=^\[|\Z)")
    if pattern.search(base_text):
        rendered = pattern.sub(paths_block + "\n", base_text, count=1)
    else:
        rendered = base_text.rstrip() + "\n\n" + paths_block

    dst.write_text(rendered, encoding="utf-8")
    return dst


def _move_conflict(path: Path) -> None:
    backup = path.with_name(f"{path.name}.conflict-{secrets.token_hex(4)}")
    path.rename(backup)


def _ensure_real_dir(path: Path) -> None:
    """确保受管目录为真实本地目录（非符号链接、非普通文件），冲突时备份后重建。"""
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        _move_conflict(path)
    path.mkdir(parents=True, exist_ok=True)


def _ensure_symlink(link_path: Path, target: Path) -> None:
    if not target.exists():
        return
    target_resolved = target.resolve()
    if link_path.is_symlink():
        try:
            if link_path.resolve() == target_resolved:
                return
        except OSError:
            pass
        link_path.unlink()
    elif link_path.exists():
        if link_path.resolve() == target_resolved:
            raise RuntimeError(
                f"Managed symlink path {link_path} resolves to target {target}"
            )
        _move_conflict(link_path)
    link_path.symlink_to(target)


def _find_pi_session(sessions_dir: Path, session_id: str | None) -> str | None:
    """仅当对应 Pi 会话文件存在于当前工单 sessions 目录时才启用 --session 续跑。"""
    if not session_id or not session_id.strip():
        return None
    sid = session_id.strip()
    if not sessions_dir.is_dir():
        return None
    for entry in sessions_dir.iterdir():
        if entry.is_file() and entry.suffix == ".jsonl" and sid in entry.name:
            return str(entry)
    return None


def _prepare_workspace(
    req: RunRequest,
    *,
    runtime_file: Path | None = None,
) -> tuple[Path, Path, Path, Path, Path, Path]:
    """初始化或刷新单张工单的隔离工作区、Pi 模型/设置文件与短时网关凭据。"""
    workspace = WORKSPACES_DIR / f"ticket-{req.ticket_id}"
    _ensure_real_dir(workspace)
    for sub in ("pages", "scratch", "out", "tools"):
        _ensure_real_dir(workspace / sub)
    (SHARED_DIR / "seraph").mkdir(parents=True, exist_ok=True)
    (SHARED_DIR / "torappu" / "assetbundle").mkdir(parents=True, exist_ok=True)
    (SHARED_DIR / "atlas").mkdir(parents=True, exist_ok=True)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

    # Torappu 按工单隔离 hot_update_list 与解包输出（asset/gamedata、asset/raw），
    # 仅共享多进程安全的 content-addressed assetbundle 下载缓存，避免并发工单互相覆盖。
    torappu_storage = workspace / "scratch" / "torappu"
    _ensure_real_dir(torappu_storage)
    _ensure_symlink(
        torappu_storage / "assetbundle", SHARED_DIR / "torappu" / "assetbundle"
    )

    if (TOOLS_DIR / "seraph" / "seraph" / "__init__.py").is_file():
        _ensure_symlink(workspace / "tools" / "seraph", TOOLS_DIR / "seraph")
    _ensure_symlink(workspace / "tools" / "fgo-wikibot", TOOLS_DIR / "fgo-wikibot")
    _ensure_symlink(workspace / "tools" / "torappu", TOOLS_DIR / "torappu")
    _ensure_symlink(workspace / "shared", SHARED_DIR)
    wikibot_cfg = _rewrite_fgo_wikibot_config(workspace)

    (workspace / "AGENTS.md").write_text(req.agents_md, encoding="utf-8")

    pi_agent_dir = workspace / ".pi" / "agent"
    pi_sessions_dir = workspace / ".pi" / "sessions"
    pi_agent_dir.mkdir(parents=True, exist_ok=True)
    pi_sessions_dir.mkdir(parents=True, exist_ok=True)

    pi_api = _PI_API_MAP.get(req.api_type, "openai-responses")
    catalog_meta = _lookup_pi_model_meta(req.model, pi_api, req.base_url)
    if catalog_meta is not None:
        enable_reasoning = bool(catalog_meta.get("reasoning", False))
    else:
        # 未知自定义模型仅在显式开启非 off 推理强度时打开 reasoning，
        # 避免对不支持推理的模型发送 reasoning.effort="none" 或 thinking.type="disabled"
        enable_reasoning = bool(req.thinking and req.thinking != "off")
    model_entry: dict[str, Any] = {
        "id": req.model,
        "name": req.model,
        "reasoning": enable_reasoning,
        "input": ["text", "image"] if req.vision else ["text"],
        "contextWindow": 272000,
        "maxTokens": 32768,
    }
    if pi_api == "anthropic-messages":
        force_adaptive = (
            bool(catalog_meta.get("forceAdaptiveThinking", False))
            if catalog_meta is not None
            else _uses_anthropic_adaptive_thinking(req.model)
        )
        if force_adaptive:
            model_entry["compat"] = {"forceAdaptiveThinking": True}
    if catalog_meta is not None and isinstance(
        catalog_meta.get("thinkingLevelMap"), dict
    ):
        model_entry["thinkingLevelMap"] = catalog_meta["thinkingLevelMap"]
    models_cfg = {
        "providers": {
            "botfoochan": {
                "baseUrl": req.base_url.rstrip("/"),
                "api": pi_api,
                "apiKey": "$BOTFOOCHAN_LLM_API_KEY",
                "models": [model_entry],
            }
        }
    }
    (pi_agent_dir / "models.json").write_text(
        json.dumps(models_cfg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    settings_cfg: dict[str, Any] = {
        "quietStartup": True,
        "compaction": {
            "enabled": True,
            "reserveTokens": 16384,
            "keepRecentTokens": 20000,
        },
        "retry": {
            "enabled": True,
            "maxRetries": 3,
            "baseDelayMs": 2000,
        },
        "shellCommandPrefix": (
            "unset BOTFOOCHAN_LLM_API_KEY OPENAI_API_KEY "
            "ANTHROPIC_API_KEY DEEPSEEK_API_KEY"
        ),
    }
    (pi_agent_dir / "settings.json").write_text(
        json.dumps(settings_cfg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    if runtime_file is None:
        runtime_file = (
            RUNTIME_DIR / f"ticket-{req.ticket_id}-{secrets.token_hex(8)}.json"
        )
    runtime_payload = {
        "ticket_id": req.ticket_id,
        "gateway_url": req.gateway_url.rstrip("/"),
        "gateway_token": req.gateway_token,
        "default_site": req.default_site,
    }
    runtime_file.write_text(
        json.dumps(runtime_payload, ensure_ascii=False), encoding="utf-8"
    )
    with contextlib.suppress(OSError):
        runtime_file.chmod(0o600)

    return (
        workspace,
        pi_agent_dir,
        pi_sessions_dir,
        runtime_file,
        wikibot_cfg,
        torappu_storage,
    )


def _terminate_process_group(
    proc: asyncio.subprocess.Process, *, force: bool = False
) -> None:
    if proc.returncode is not None:
        return
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        return
    except Exception:
        with contextlib.suppress(ProcessLookupError):
            proc.kill() if force else proc.terminate()


def _prune_old_workspaces() -> None:
    if not WORKSPACES_DIR.is_dir():
        return
    now = time.time()
    ttl_sec = max(1, WORKSPACE_TTL_HOURS) * 3600
    candidates: list[tuple[float, int, Path]] = []
    for entry in WORKSPACES_DIR.iterdir():
        if not entry.is_dir() or not entry.name.startswith("ticket-"):
            continue
        suffix = entry.name.removeprefix("ticket-")
        if not suffix.isdigit():
            continue
        tid = int(suffix)
        if tid in _active_runs:
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        candidates.append((mtime, tid, entry))

    candidates.sort(key=lambda item: item[0], reverse=True)
    for idx, (mtime, _tid, path) in enumerate(candidates):
        if idx >= MAX_WORKSPACES or (now - mtime) > ttl_sec:
            shutil.rmtree(path, ignore_errors=True)


class RunRequest(BaseModel):
    ticket_id: int = Field(ge=1)
    run_id: str | None = None
    session_id: str | None = None
    prompt: str = Field(min_length=1)
    fresh_prompt: str | None = None
    agents_md: str = Field(min_length=1)
    model: str = Field(min_length=1)
    base_url: str = Field(min_length=1)
    api_key: str = Field(min_length=1)
    api_type: Literal["responses", "chat", "anthropic"] = "responses"
    vision: bool = False
    proxy: str | None = None
    thinking: str | None = None
    gateway_url: str = Field(min_length=1)
    gateway_token: str = Field(min_length=1)
    default_site: str | None = None
    timeout_sec: int = Field(default=900, ge=60, le=3600)


app = FastAPI(title="BotFooChan Pi Wiki Runner", docs_url=None, redoc_url=None)


class _RunStreamingResponse(StreamingResponse):
    """在 ASGI 生命周期外层兜底清理，确保响应头失败或未进入生成器时也不泄漏占位。"""

    def __init__(
        self,
        *args: Any,
        on_cleanup: Callable[[], None],
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._on_cleanup = on_cleanup

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._on_cleanup()


def _count_workspaces() -> int:
    if not WORKSPACES_DIR.is_dir():
        return 0
    return sum(
        1
        for p in WORKSPACES_DIR.iterdir()
        if p.is_dir() and p.name.startswith("ticket-")
    )


@app.get("/health")
async def health() -> dict[str, Any]:
    seraph_mounted, seraph_rev = _detect_seraph_status()
    return {
        "ok": True,
        "harness": "pi",
        "pi_version": PI_VERSION,
        "seraph_mounted": seraph_mounted,
        "seraph_rev": seraph_rev,
        "fgo_wikibot_rev": FGO_WIKIBOT_REV,
        "torappu_rev": TORAPPU_REV,
        "active_tickets": sorted(_active_runs),
        "workspaces_count": _count_workspaces(),
    }


@app.post("/runs", dependencies=[Depends(_require_auth)])
async def start_run(req: RunRequest) -> StreamingResponse:
    if req.ticket_id in _active_runs:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Ticket #{req.ticket_id} already has an active run",
        )

    # 在任何 await / create_subprocess_exec 之前先占位，杜绝同票据并发双启
    active = _ActiveRun(
        ticket_id=req.ticket_id,
        started_at=time.monotonic(),
        run_id=req.run_id,
    )
    _active_runs[req.ticket_id] = active
    runtime_file = RUNTIME_DIR / f"ticket-{req.ticket_id}-{secrets.token_hex(8)}.json"
    cleaned = False

    def _cleanup_sync() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        if active.process is not None and active.process.returncode is None:
            _terminate_process_group(active.process, force=True)
        owns_slot = _active_runs.get(req.ticket_id) is active
        if owns_slot:
            with contextlib.suppress(OSError):
                runtime_file.unlink(missing_ok=True)
            _active_runs.pop(req.ticket_id, None)

    try:
        _prune_old_workspaces()
        (
            workspace,
            pi_agent_dir,
            pi_sessions_dir,
            runtime_file,
            wikibot_cfg,
            torappu_storage,
        ) = _prepare_workspace(req, runtime_file=runtime_file)

        session_file = _find_pi_session(pi_sessions_dir, req.session_id)
        use_resume = session_file is not None
        effective_prompt = (
            req.prompt if use_resume else (req.fresh_prompt or req.prompt)
        )

        cmd = [
            "pi",
            "--mode",
            "json",
            "-p",
            "--offline",
            "--no-extensions",
            "--no-mcp",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--session-dir",
            str(pi_sessions_dir),
            "--provider",
            "botfoochan",
            "--model",
            req.model,
            "--tools",
            "read,bash,edit,write,grep,find,ls",
        ]
        if req.thinking:
            cmd.extend(["--thinking", req.thinking])
        if session_file is not None:
            cmd.extend(["--session", session_file])

        env = {
            k: v for k, v in os.environ.items() if k not in _SENSITIVE_INHERITED_VARS
        }
        env["PI_CODING_AGENT_DIR"] = str(pi_agent_dir)
        env["PI_OFFLINE"] = "1"
        env["PI_TELEMETRY"] = "0"
        env["PI_SKIP_VERSION_CHECK"] = "1"
        env["BOTFOOCHAN_LLM_API_KEY"] = req.api_key
        env["WIKI_RUNTIME_FILE"] = str(runtime_file)
        env["SERAPH_STORAGE_DIR"] = str(SHARED_DIR / "seraph")
        env["SERAPH_ASSETS_DIR"] = str(TOOLS_DIR / "seraph" / "assets")
        env["STORAGE_DIR"] = str(torappu_storage)
        env["FBS_DIR"] = str(TOOLS_DIR / "torappu" / "OpenArknightsFBS" / "FBS")
        env["ASSETS_DIR"] = str(TOOLS_DIR / "torappu" / "assets")
        env["WIKI_CONFIG_PATH"] = str(wikibot_cfg)
        if req.default_site:
            env["WIKI_DEFAULT_SITE"] = req.default_site
        if req.proxy:
            env["HTTP_PROXY"] = req.proxy
            env["HTTPS_PROXY"] = req.proxy
            env["ALL_PROXY"] = req.proxy
            no_proxy = env.get("NO_PROXY", "")
            internal_hosts = "nonebot,localhost,127.0.0.1,playwright,pi"
            env["NO_PROXY"] = (
                f"{no_proxy},{internal_hosts}" if no_proxy else internal_hosts
            )
            env["no_proxy"] = env["NO_PROXY"]
    except BaseException:
        _cleanup_sync()
        raise

    async def _stream() -> AsyncIterator[str]:
        stderr_lines: deque[str] = deque(maxlen=60)
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        proc: asyncio.subprocess.Process | None = None
        stdin_task: asyncio.Task[None] | None = None
        stdout_task: asyncio.Task[None] | None = None
        stderr_task: asyncio.Task[None] | None = None
        timed_out = False

        try:
            if active.cancelled:
                yield (
                    json.dumps(
                        {
                            "type": "runner.exit",
                            "returncode": -15,
                            "cancelled": True,
                            "timed_out": False,
                            "stderr_tail": "",
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                return

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(workspace),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=10 * 1024 * 1024,
            )
            active.process = proc
            if active.cancelled:
                _terminate_process_group(proc, force=False)

            async def _write_stdin() -> None:
                assert proc is not None
                if proc.stdin is None:
                    return
                try:
                    proc.stdin.write(effective_prompt.encode("utf-8"))
                    await proc.stdin.drain()
                    proc.stdin.close()
                    with contextlib.suppress(Exception):
                        await proc.stdin.wait_closed()
                except Exception:
                    pass

            async def _read_stdout() -> None:
                assert proc is not None
                assert proc.stdout is not None
                try:
                    while True:
                        raw = await proc.stdout.readline()
                        if not raw:
                            break
                        line = raw.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        try:
                            parsed = json.loads(line)
                            if (
                                isinstance(parsed, dict)
                                and parsed.get("type") in _IGNORED_PI_EVENT_TYPES
                            ):
                                continue
                        except json.JSONDecodeError:
                            pass
                        await queue.put(line)
                finally:
                    await queue.put(None)

            async def _read_stderr() -> None:
                assert proc is not None
                assert proc.stderr is not None
                while True:
                    raw = await proc.stderr.readline()
                    if not raw:
                        break
                    text = raw.decode("utf-8", errors="replace").rstrip()
                    if text:
                        stderr_lines.append(text)

            stdin_task = asyncio.create_task(_write_stdin())
            stdout_task = asyncio.create_task(_read_stdout())
            stderr_task = asyncio.create_task(_read_stderr())

            yield (
                json.dumps(
                    {
                        "type": "runner.started",
                        "harness": "pi",
                        "ticket_id": req.ticket_id,
                        "resumed": use_resume,
                        "workspace": str(workspace),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )

            deadline = time.monotonic() + req.timeout_sec
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    _terminate_process_group(proc, force=False)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except TimeoutError:
                        _terminate_process_group(proc, force=True)
                    yield (
                        json.dumps(
                            {
                                "type": "runner.timeout",
                                "timeout_sec": req.timeout_sec,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    break
                try:
                    item = await asyncio.wait_for(
                        queue.get(), timeout=min(HEARTBEAT_INTERVAL_SEC, remaining)
                    )
                except TimeoutError:
                    yield (
                        json.dumps(
                            {
                                "type": "runner.heartbeat",
                                "elapsed_sec": round(
                                    time.monotonic() - active.started_at, 1
                                ),
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    continue
                if item is None:
                    break
                yield item + "\n"

            await asyncio.gather(
                stdin_task, stdout_task, stderr_task, return_exceptions=True
            )
            rc = await proc.wait()
            yield (
                json.dumps(
                    {
                        "type": "runner.exit",
                        "returncode": rc,
                        "cancelled": active.cancelled,
                        "timed_out": timed_out,
                        "stderr_tail": "\n".join(stderr_lines)[-2000:],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        finally:
            try:
                if proc is not None and proc.returncode is None:
                    _terminate_process_group(proc, force=False)
                    try:
                        await asyncio.shield(asyncio.wait_for(proc.wait(), timeout=5.0))
                    except (TimeoutError, asyncio.CancelledError):
                        _terminate_process_group(proc, force=True)
                        with contextlib.suppress(BaseException):
                            await asyncio.shield(
                                asyncio.wait_for(proc.wait(), timeout=2.0)
                            )
            finally:
                for task in (stdin_task, stdout_task, stderr_task):
                    if task is not None and not task.done():
                        task.cancel()
                _cleanup_sync()

    return _RunStreamingResponse(
        _stream(),
        media_type="application/x-ndjson",
        on_cleanup=_cleanup_sync,
    )


@app.post("/runs/{ticket_id}/cancel", dependencies=[Depends(_require_auth)])
async def cancel_run(ticket_id: int, run_id: str | None = None) -> dict[str, Any]:
    active = _active_runs.get(ticket_id)
    if active is None:
        return {"ok": True, "found": False}
    if run_id is not None and active.run_id is not None and active.run_id != run_id:
        return {"ok": True, "found": False}
    active.cancelled = True
    if active.process is not None:
        _terminate_process_group(active.process, force=False)
    return {"ok": True, "found": True}


@app.delete("/workspaces/{ticket_id}", dependencies=[Depends(_require_auth)])
async def delete_workspace(ticket_id: int) -> dict[str, Any]:
    if ticket_id in _active_runs:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Ticket #{ticket_id} is currently running",
        )
    path = WORKSPACES_DIR / f"ticket-{ticket_id}"
    existed = path.exists()
    shutil.rmtree(path, ignore_errors=True)
    return {"ok": True, "deleted": existed}
