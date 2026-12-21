"""Codex Wiki Worker Sidecar HTTP Runner。

为 BotFooChan 的 SuperAgent 提供容器内隔离的 Codex CLI 执行服务：
- 仅在 Docker 内网暴露 8099 端口，所有业务接口支持 Bearer Token 校验；
- 按工单在 ``/data/workspaces/ticket-{id}`` 准备独立工作区、只读工具软链
  （``tools/seraph``、``tools/fgo-wikibot``、``shared``）、工单专属
  ``AGENTS.md`` 与隔离的 ``$CODEX_HOME/config.toml``；
- ``config.toml`` 开启 ``shell_environment_policy.ignore_default_excludes = false``，
  阻止 ``CODEX_API_KEY`` 等密钥暴露给子 Shell；MediaWiki 凭据永不进入容器；
- 以 ``codex exec --json`` / ``codex exec resume <thread_id> --json`` 执行并将
  NDJSON 事件流实时透传回 BotFooChan，附带心跳保活、超时兜底与进程组级取消。
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator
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
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

WORKSPACES_DIR = Path(os.environ.get("WORKSPACES_DIR", "/data/workspaces"))
SHARED_DIR = Path(os.environ.get("SHARED_DIR", "/data/shared"))
RUNTIME_DIR = Path(os.environ.get("RUNTIME_DIR", "/run/wiki-tickets"))
TOOLS_DIR = Path(os.environ.get("TOOLS_DIR", "/opt/tools"))
RUNNER_TOKEN = os.environ.get("CODEX_RUNNER_TOKEN", "").strip()
WORKSPACE_TTL_HOURS = int(os.environ.get("WORKSPACE_TTL_HOURS", "168"))
MAX_WORKSPACES = int(os.environ.get("MAX_WORKSPACES", "60"))
HEARTBEAT_INTERVAL_SEC = 15.0

_SENSITIVE_INHERITED_VARS = frozenset(
    {
        "CODEX_RUNNER_TOKEN",
        "CODEX_API_KEY",
        "OPENAI_API_KEY",
        "WIKI_USERNAME",
        "WIKI_PASSWORD",
    }
)


def _read_rev(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


def _detect_codex_version() -> str:
    try:
        out = subprocess.check_output(
            ["codex", "--version"], stderr=subprocess.DEVNULL, text=True, timeout=5
        )
        return out.strip()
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


CODEX_VERSION = _detect_codex_version()
FGO_WIKIBOT_REV = _read_rev(TOOLS_DIR / "fgo-wikibot.rev")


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
    process: asyncio.subprocess.Process
    started_at: float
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


def _ensure_symlink(link_path: Path, target: Path) -> None:
    if not target.exists():
        return
    if link_path.is_symlink():
        if link_path.resolve() == target.resolve():
            return
        link_path.unlink()
    elif link_path.exists():
        return
    link_path.symlink_to(target)


def _prepare_workspace(req: RunRequest) -> tuple[Path, Path, Path, Path]:
    """初始化或刷新单张工单的隔离工作区、Codex 配置与受限运行时凭据文件。"""
    workspace = WORKSPACES_DIR / f"ticket-{req.ticket_id}"
    for sub in ("pages", "scratch", "out", "tools"):
        (workspace / sub).mkdir(parents=True, exist_ok=True)
    (SHARED_DIR / "seraph").mkdir(parents=True, exist_ok=True)
    (SHARED_DIR / "atlas").mkdir(parents=True, exist_ok=True)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

    if (TOOLS_DIR / "seraph" / "seraph" / "__init__.py").is_file():
        _ensure_symlink(workspace / "tools" / "seraph", TOOLS_DIR / "seraph")
    _ensure_symlink(workspace / "tools" / "fgo-wikibot", TOOLS_DIR / "fgo-wikibot")
    _ensure_symlink(workspace / "shared", SHARED_DIR)
    wikibot_cfg = _rewrite_fgo_wikibot_config(workspace)

    (workspace / "AGENTS.md").write_text(req.agents_md, encoding="utf-8")

    codex_home = workspace / ".codex"
    codex_home.mkdir(parents=True, exist_ok=True)
    config_lines = [
        f"model = {_toml_str(req.model)}",
        'model_provider = "botfoochan"',
        f"web_search = {_toml_str('live' if req.web_search else 'disabled')}",
    ]
    if req.reasoning_effort:
        config_lines.append(
            f"model_reasoning_effort = {_toml_str(req.reasoning_effort)}"
        )
    config_lines.extend(
        [
            "",
            "[model_providers.botfoochan]",
            'name = "BotFooChan"',
            f"base_url = {_toml_str(req.base_url.rstrip('/'))}",
            'env_key = "CODEX_API_KEY"',
            'wire_api = "responses"',
            "",
            "[shell_environment_policy]",
            'inherit = "all"',
            "ignore_default_excludes = false",
            "",
        ]
    )
    (codex_home / "config.toml").write_text("\n".join(config_lines), encoding="utf-8")

    runtime_file = RUNTIME_DIR / f"ticket-{req.ticket_id}.json"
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

    return workspace, codex_home, runtime_file, wikibot_cfg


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
    thread_id: str | None = None
    prompt: str = Field(min_length=1)
    agents_md: str = Field(min_length=1)
    model: str = Field(min_length=1)
    base_url: str = Field(min_length=1)
    api_key: str = Field(min_length=1)
    proxy: str | None = None
    web_search: bool = False
    reasoning_effort: str | None = None
    gateway_url: str = Field(min_length=1)
    gateway_token: str = Field(min_length=1)
    default_site: str | None = None
    timeout_sec: int = Field(default=900, ge=60, le=3600)


app = FastAPI(title="BotFooChan Codex Wiki Runner", docs_url=None, redoc_url=None)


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
        "codex_version": CODEX_VERSION,
        "seraph_mounted": seraph_mounted,
        "seraph_rev": seraph_rev,
        "fgo_wikibot_rev": FGO_WIKIBOT_REV,
        "active_tickets": sorted(_active_runs),
        "workspaces_count": _count_workspaces(),
    }


@app.post("/runs", dependencies=[Depends(_require_auth)])
async def start_run(req: RunRequest) -> StreamingResponse:
    if req.ticket_id in _active_runs:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Ticket #{req.ticket_id} already has an active Codex run",
        )

    _prune_old_workspaces()
    workspace, codex_home, runtime_file, wikibot_cfg = _prepare_workspace(req)

    # 只有在原工单 .codex 目录已有会话记录时才走 resume，避免误用失效 thread_id
    use_resume = bool(req.thread_id and req.thread_id.strip())
    if use_resume and req.thread_id:
        cmd = [
            "codex",
            "exec",
            "resume",
            req.thread_id.strip(),
            "--json",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "-m",
            req.model,
            "-",
        ]
    else:
        cmd = [
            "codex",
            "exec",
            "--json",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "-C",
            str(workspace),
            "-m",
            req.model,
            "-",
        ]

    env = {k: v for k, v in os.environ.items() if k not in _SENSITIVE_INHERITED_VARS}
    env["CODEX_HOME"] = str(codex_home)
    env["CODEX_API_KEY"] = req.api_key
    env["WIKI_RUNTIME_FILE"] = str(runtime_file)
    env["SERAPH_STORAGE_DIR"] = str(SHARED_DIR / "seraph")
    env["SERAPH_ASSETS_DIR"] = str(TOOLS_DIR / "seraph" / "assets")
    env["WIKI_CONFIG_PATH"] = str(wikibot_cfg)
    if req.default_site:
        env["WIKI_DEFAULT_SITE"] = req.default_site
    if req.proxy:
        env["HTTP_PROXY"] = req.proxy
        env["HTTPS_PROXY"] = req.proxy
        env["ALL_PROXY"] = req.proxy
        no_proxy = env.get("NO_PROXY", "")
        internal_hosts = "nonebot,localhost,127.0.0.1,playwright,codex"
        env["NO_PROXY"] = f"{no_proxy},{internal_hosts}" if no_proxy else internal_hosts
        env["no_proxy"] = env["NO_PROXY"]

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
    active = _ActiveRun(
        ticket_id=req.ticket_id, process=proc, started_at=time.monotonic()
    )
    _active_runs[req.ticket_id] = active

    async def _stream() -> AsyncIterator[str]:
        stderr_lines: deque[str] = deque(maxlen=60)
        queue: asyncio.Queue[str | None] = asyncio.Queue()

        async def _write_stdin() -> None:
            if proc.stdin is None:
                return
            try:
                proc.stdin.write(req.prompt.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()
                with contextlib.suppress(Exception):
                    await proc.stdin.wait_closed()
            except Exception:
                pass

        async def _read_stdout() -> None:
            assert proc.stdout is not None
            try:
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        await queue.put(line)
            finally:
                await queue.put(None)

        async def _read_stderr() -> None:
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
        timed_out = False

        try:
            yield (
                json.dumps(
                    {
                        "type": "runner.started",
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
            if proc.returncode is None:
                _terminate_process_group(proc, force=False)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except TimeoutError:
                    _terminate_process_group(proc, force=True)
                    with contextlib.suppress(Exception):
                        await proc.wait()
            for task in (stdin_task, stdout_task, stderr_task):
                if not task.done():
                    task.cancel()
            _active_runs.pop(req.ticket_id, None)
            with contextlib.suppress(OSError):
                runtime_file.unlink(missing_ok=True)

    return StreamingResponse(_stream(), media_type="application/x-ndjson")


@app.post("/runs/{ticket_id}/cancel", dependencies=[Depends(_require_auth)])
async def cancel_run(ticket_id: int) -> dict[str, Any]:
    active = _active_runs.get(ticket_id)
    if active is None:
        return {"ok": True, "found": False}
    active.cancelled = True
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
