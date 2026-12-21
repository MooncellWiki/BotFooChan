"""Pi Sidecar 容器内 CLI 与 BotFooChan 受控内网网关之间的公共客户端。

从 ``WIKI_RUNTIME_FILE`` 读取当前工单的短时网关地址与单票据 Bearer Token，
所有命令均不接触任何 MediaWiki 账号密码。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any, NoReturn

import httpx


def load_runtime() -> dict[str, Any]:
    path_str = os.environ.get("WIKI_RUNTIME_FILE", "").strip()
    if not path_str:
        fail("缺少环境变量 WIKI_RUNTIME_FILE，无法连接 BotFooChan 内部网关")
    path = Path(path_str)
    if not path.is_file():
        fail(f"运行时网关配置文件不存在：{path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        fail(f"读取网关配置文件失败：{e}")


def fail(message: str, *, code: int = 1) -> NoReturn:
    sys.stderr.write(f"ERROR: {message}\n")
    sys.exit(code)


def _request(
    method: str,
    endpoint: str,
    *,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 120.0,
) -> Any:
    rt = load_runtime()
    url = f"{rt['gateway_url'].rstrip('/')}/{endpoint.lstrip('/')}"
    headers = {"Authorization": f"Bearer {rt['gateway_token']}"}
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            resp = client.request(
                method,
                url,
                headers=headers,
                json=json_body,
                params=params,
            )
    except httpx.HTTPError as e:
        fail(f"请求内部网关失败 ({method} {endpoint}): {e}")

    if resp.status_code >= 400:
        detail = resp.text
        try:
            parsed = resp.json()
            if isinstance(parsed, dict) and "detail" in parsed:
                detail = str(parsed["detail"])
        except Exception:
            pass
        fail(f"网关返回 HTTP {resp.status_code}: {detail}")

    try:
        return resp.json()
    except Exception:
        return resp.text


def get_json(endpoint: str, *, params: dict[str, Any] | None = None) -> Any:
    return _request("GET", endpoint, params=params)


def post_json(endpoint: str, payload: dict[str, Any], *, timeout: float = 120.0) -> Any:
    return _request("POST", endpoint, json_body=payload, timeout=timeout)


def delete_json(endpoint: str, *, params: dict[str, Any] | None = None) -> Any:
    return _request("DELETE", endpoint, params=params)


def print_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
