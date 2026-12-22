"""从 PRTS Torappu（ak-asset-storage）OpenAPI 3.1 Schema 生成强类型模型与异步客户端::

    # 离线按仓库内快照重新生成：
    uv run python scripts/gen_torappu_client.py

    # 拉取线上最新 OpenAPI Schema 并重新生成：
    uv run python scripts/gen_torappu_client.py --fetch

    # 校验生成产物是否与当前快照一致（CI / 预检用）：
    uv run python scripts/gen_torappu_client.py --check

生成文件：
- ``src/providers/gamedata/torappu_openapi.json``：OpenAPI 3.1 Schema 快照
- ``src/providers/gamedata/torappu_models_gen.py``：Pydantic v2 数据模型
  （由固定版本 ``datamodel-code-generator`` 生成）
- ``src/providers/gamedata/torappu_client_gen.py``：基于 ``httpx`` 的强类型异步客户端
"""

from __future__ import annotations

import argparse
import ast
import json
import keyword
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
GAMEDATA_DIR = ROOT / "src" / "providers" / "gamedata"
SCHEMA_PATH = GAMEDATA_DIR / "torappu_openapi.json"
MODELS_PATH = GAMEDATA_DIR / "torappu_models_gen.py"
CLIENT_PATH = GAMEDATA_DIR / "torappu_client_gen.py"

DEFAULT_OPENAPI_URL = "https://torappu.prts.wiki/api/v1/openapi.json"
DATAMODEL_CODEGEN_VERSION = "0.115.0"
DATAMODEL_CODEGEN_SPEC = f"datamodel-code-generator=={DATAMODEL_CODEGEN_VERSION}"
HTTP_METHODS = ("get", "post", "put", "patch", "delete")
BODY_SUCCESS_CODES = ("200", "201", "202")
PATH_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")

GENERATED_HEADER = (
    "# Auto-generated from src/providers/gamedata/torappu_openapi.json.\n"
    "# DO NOT EDIT MANUALLY.\n"
    "# Regenerate with: uv run python scripts/gen_torappu_client.py [--fetch]\n"
)
MODELS_GENERATED_HEADER = f"{GENERATED_HEADER}# ruff: noqa: E501\n"


def _to_snake(name: str) -> str:
    s1 = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    s2 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1)
    ident = re.sub(r"[^0-9a-zA-Z_]+", "_", s2).lower().strip("_")
    if not ident or ident[0].isdigit():
        ident = f"p_{ident}"
    if keyword.iskeyword(ident):
        ident += "_"
    return ident


def _ref_name(ref: str) -> str:
    prefix = "#/components/schemas/"
    if not ref.startswith(prefix):
        raise ValueError(f"Unsupported $ref: {ref}")
    return ref.removeprefix(prefix)


def _schema_to_type(
    schema: dict[str, Any] | None, *, referenced_models: set[str]
) -> str:
    if not schema:
        return "Any"
    if "$ref" in schema:
        name = _ref_name(schema["$ref"])
        referenced_models.add(name)
        return name
    if "oneOf" in schema or "anyOf" in schema:
        variants = schema.get("oneOf") or schema.get("anyOf") or []
        parts: list[str] = []
        has_null = False
        for variant in variants:
            if variant == {"type": "null"}:
                has_null = True
            else:
                parts.append(
                    _schema_to_type(variant, referenced_models=referenced_models)
                )
        if not parts:
            return "None"
        base = " | ".join(dict.fromkeys(parts))
        return f"{base} | None" if has_null else base
    if "enum" in schema:
        literals = ", ".join(repr(v) for v in schema["enum"])
        return f"Literal[{literals}]"

    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        has_null = "null" in raw_type
        non_null = [t for t in raw_type if t != "null"]
        parts = [
            _schema_to_type({**schema, "type": t}, referenced_models=referenced_models)
            for t in non_null
        ]
        if not parts:
            return "None"
        base = " | ".join(dict.fromkeys(parts))
        return f"{base} | None" if has_null else base

    if raw_type == "string":
        return "str"
    if raw_type == "integer":
        return "int"
    if raw_type == "number":
        return "float"
    if raw_type == "boolean":
        return "bool"
    if raw_type == "array":
        item_type = _schema_to_type(
            schema.get("items"), referenced_models=referenced_models
        )
        return f"list[{item_type}]"
    if raw_type == "object":
        return "dict[str, Any]"
    return "Any"


def _extract_nullable_ref(schema: dict[str, Any]) -> str | None:
    """识别形如 oneOf/anyOf: [{$ref: ...}, {type: null}] 的可空模型引用。"""
    variants = schema.get("oneOf") or schema.get("anyOf")
    if not isinstance(variants, list) or len(variants) != 2:
        return None
    non_null = [v for v in variants if v != {"type": "null"}]
    if len(non_null) == 1 and isinstance(non_null[0], dict) and "$ref" in non_null[0]:
        return _ref_name(non_null[0]["$ref"])
    return None


def _adapter_var(type_expr: str) -> str:
    slug = re.sub(r"[^0-9A-Za-z]+", "_", type_expr).strip("_").upper()
    return f"_ADAPTER_{slug}"


def _response_spec(
    operation: dict[str, Any],
    *,
    referenced_models: set[str],
    adapters: dict[str, str],
    label: str,
) -> tuple[str, list[str], bool]:
    """解析 2xx 响应的 (返回类型, 解析语句, 是否使用 _resp)。"""
    responses = operation.get("responses", {})
    has_204 = "204" in responses
    chosen_code = next((c for c in BODY_SUCCESS_CODES if c in responses), None)
    if chosen_code is None:
        if has_204:
            return "None", ["return None"], False
        raise ValueError(f"No supported 2xx response on {label}")

    ok = responses[chosen_code]
    content = ok.get("content", {})
    json_media = content.get("application/json")

    prefix_stmts = (
        ["if _resp.status_code == 204:", "    return None"] if has_204 else []
    )

    def _wrap_optional(ret_type: str, stmts: list[str]) -> tuple[str, list[str], bool]:
        final_type = (
            ret_type
            if (not has_204 or ret_type.endswith("| None") or ret_type == "Any")
            else f"{ret_type} | None"
        )
        return final_type, [*prefix_stmts, *stmts], True

    def _validated(type_expr: str) -> tuple[str, list[str], bool]:
        var = _adapter_var(type_expr)
        adapters[var] = type_expr
        return _wrap_optional(
            type_expr, [f"return {var}.validate_python(_resp.json())"]
        )

    if not json_media:
        return _wrap_optional("bytes", ["return _resp.content"])

    schema = json_media.get("schema")
    if not schema:
        return _wrap_optional("Any", ["return _resp.json()"])
    if "$ref" in schema:
        model = _ref_name(schema["$ref"])
        referenced_models.add(model)
        return _wrap_optional(model, [f"return {model}.model_validate(_resp.json())"])
    if (nullable_model := _extract_nullable_ref(schema)) is not None:
        referenced_models.add(nullable_model)
        return _wrap_optional(
            f"{nullable_model} | None",
            [
                "_raw = _resp.json()",
                (
                    "return None if _raw is None else "
                    f"{nullable_model}.model_validate(_raw)"
                ),
            ],
        )
    if schema.get("type") == "array" and isinstance(schema.get("items"), dict):
        items = schema["items"]
        if "$ref" in items:
            model = _ref_name(items["$ref"])
            referenced_models.add(model)
            return _validated(f"list[{model}]")
        item_type = _schema_to_type(items, referenced_models=referenced_models)
        if item_type in {"str", "int", "float", "bool", "Any", "dict[str, Any]"}:
            return _validated(f"list[{item_type}]")
        raise ValueError(f"Unsupported array response item schema on {label}: {items}")
    # 兼容 ak-asset-storage 的 utoipa 特性：部分接口（如 /item/{item_name}/demand）
    # 直接输出预序列化 JSON 字符串，schema 标为 application/json + string，
    # 运行期 resp.json() 实际返回 JSON 对象。
    if schema.get("type") == "string":
        return _wrap_optional("Any", ["return _resp.json()"])
    if schema.get("type") in {"integer", "number", "boolean", "object"}:
        ret_type = _schema_to_type(schema, referenced_models=referenced_models)
        return _validated(ret_type)

    raise ValueError(f"Unsupported JSON response schema on {label}: {schema}")


def _merge_parameters(
    path_item: dict[str, Any], op: dict[str, Any], *, label: str
) -> list[dict[str, Any]]:
    """按 OpenAPI 3.1 规范合并 Path Item 与 Operation 级 parameters。"""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for source in (path_item.get("parameters", []), op.get("parameters", [])):
        if not isinstance(source, list):
            continue
        for param in source:
            if not isinstance(param, dict):
                continue
            if "$ref" in param:
                raise ValueError(
                    f"Unsupported parameter $ref on {label}: {param['$ref']}"
                )
            key = (str(param["name"]), str(param["in"]))
            merged[key] = param
    return list(merged.values())


def _build_path_expr(path: str, path_var_map: dict[str, str], *, label: str) -> str:
    """安全构造路径表达式，避免把 schema 字面量直接拼进 f-string。"""
    placeholders = PATH_PLACEHOLDER_RE.findall(path)
    missing = [name for name in placeholders if name not in path_var_map]
    if missing:
        raise ValueError(f"Path placeholder(s) {missing} missing parameter on {label}")
    unused = [name for name in path_var_map if name not in placeholders]
    if unused:
        raise ValueError(f"Path parameter(s) {unused} not found in path on {label}")
    if not placeholders:
        return repr(path)

    pieces: list[str] = []
    pos = 0
    for match in PATH_PLACEHOLDER_RE.finditer(path):
        if match.start() > pos:
            pieces.append(repr(path[pos : match.start()]))
        py_name = path_var_map[match.group(1)]
        pieces.append(f'_quote(f"{{{py_name}}}", safe="")')
        pos = match.end()
    if pos < len(path):
        pieces.append(repr(path[pos:]))
    return " + ".join(pieces)


def _format_docstring_lines(doc: str) -> list[str]:
    """用 repr() 级安全转义输出方法 docstring，杜绝反斜杠/引号语法错误。"""
    doc_clean = " ".join(doc.splitlines()).strip()
    if not doc_clean:
        return []
    # 单行短摘要直接用 repr（绝对合法），长摘要按行包裹并把反斜杠与三引号/尾引号安全转义
    escaped = doc_clean.replace("\\", "\\\\").replace('"""', r"\"\"\"")
    wrapped = textwrap.wrap(escaped, width=76)
    if len(wrapped) == 1 and not wrapped[0].endswith('"'):
        return [f'        """{wrapped[0]}"""']
    lines = [f'        """{wrapped[0]}']
    for wline in wrapped[1:]:
        lines.append(f"        {wline}")
    lines.append('        """')
    return lines


def _generate_client_source(spec: dict[str, Any]) -> str:
    referenced_models: set[str] = set()
    adapters: dict[str, str] = {}
    uses_any = True  # _request 签名始终使用 Any
    uses_literal = False
    uses_quote = False
    method_blocks: list[str] = []
    global_security = spec.get("security")

    for path, path_item in sorted(spec.get("paths", {}).items()):
        if not isinstance(path_item, dict):
            continue
        for http_method in HTTP_METHODS:
            op = path_item.get(http_method)
            if not isinstance(op, dict):
                continue

            label = f"{http_method.upper()} {path}"
            op_id = op.get("operationId")
            if not op_id:
                raise ValueError(f"Missing operationId on {label}")
            fn_name = _to_snake(op_id)

            params = _merge_parameters(path_item, op, label=label)
            path_params = [p for p in params if p.get("in") == "path"]
            query_params = [p for p in params if p.get("in") == "query"]
            unsupported_in = [
                p.get("in") for p in params if p.get("in") not in {"path", "query"}
            ]
            if unsupported_in:
                raise ValueError(
                    f"Unsupported parameter location(s) {unsupported_in} on {label}"
                )

            body_obj = op.get("requestBody")
            body_schema: dict[str, Any] | None = None
            body_required = False
            if isinstance(body_obj, dict):
                if "$ref" in body_obj:
                    raise ValueError(f"Unsupported requestBody $ref on {label}")
                body_schema = (
                    body_obj.get("content", {})
                    .get("application/json", {})
                    .get("schema")
                )
                body_required = bool(body_obj.get("required", False))

            effective_security = (
                op["security"] if "security" in op else (global_security or [])
            )
            requires_auth = any(
                "torappu-auth" in sec
                for sec in effective_security
                if isinstance(sec, dict)
            )

            seen_py_names: set[str] = {
                "self",
                "request_timeout",
                "_params",
                "_resp",
                "_raw",
                "_quote",
            }
            sig_parts: list[str] = ["self"]
            path_var_map: dict[str, str] = {}
            for p in path_params:
                raw_name = str(p["name"])
                py_name = _to_snake(raw_name)
                if py_name in seen_py_names:
                    raise ValueError(
                        f"Duplicate Python parameter name {py_name!r} on {label}"
                    )
                seen_py_names.add(py_name)
                path_var_map[raw_name] = py_name
                p_type = _schema_to_type(
                    p.get("schema"), referenced_models=referenced_models
                )
                if "Literal[" in p_type:
                    uses_literal = True
                sig_parts.append(f"{py_name}: {p_type}")

            body_type: str | None = None
            body_is_model = False
            if body_schema is not None:
                if "body" in seen_py_names:
                    raise ValueError(
                        f"Parameter name 'body' collides with requestBody on {label}"
                    )
                seen_py_names.add("body")
                body_is_model = "$ref" in body_schema
                body_type = _schema_to_type(
                    body_schema, referenced_models=referenced_models
                )
                if "Literal[" in body_type:
                    uses_literal = True
                if body_required:
                    sig_parts.append(f"body: {body_type}")
                else:
                    sig_parts.append(f"body: {body_type} | None = None")

            kw_parts: list[str] = []
            query_mappings: list[tuple[str, str]] = []
            ordered_query = sorted(
                query_params, key=lambda p: (not bool(p.get("required", False)),)
            )
            for p in ordered_query:
                raw_name = str(p["name"])
                py_name = _to_snake(raw_name)
                if py_name in seen_py_names:
                    raise ValueError(
                        f"Duplicate Python parameter name {py_name!r} on {label}"
                    )
                seen_py_names.add(py_name)
                required = bool(p.get("required", False))
                p_type = _schema_to_type(
                    p.get("schema"), referenced_models=referenced_models
                )
                if not required and not p_type.endswith("| None"):
                    p_type = f"{p_type} | None"
                if "Literal[" in p_type:
                    uses_literal = True
                if required:
                    kw_parts.append(f"{py_name}: {p_type}")
                else:
                    kw_parts.append(f"{py_name}: {p_type} = None")
                query_mappings.append((raw_name, py_name))

            kw_parts.append("request_timeout: float | None = None")
            sig_parts.append("*")
            sig_parts.extend(kw_parts)

            ret_type, ret_stmts, needs_resp = _response_spec(
                op,
                referenced_models=referenced_models,
                adapters=adapters,
                label=label,
            )

            path_expr = _build_path_expr(path, path_var_map, label=label)
            if path_var_map:
                uses_quote = True

            lines: list[str] = []
            lines.append(f"    async def {fn_name}(")
            for part in sig_parts:
                lines.append(f"        {part},")
            lines.append(f"    ) -> {ret_type}:")

            doc = (op.get("summary") or op.get("description") or "").strip()
            lines.extend(_format_docstring_lines(doc))

            call_args: list[str] = [repr(http_method.upper()), path_expr]
            if query_mappings:
                lines.append("        _params: dict[str, Any] = {")
                for raw_name, py_name in query_mappings:
                    lines.append(f"            {raw_name!r}: {py_name},")
                lines.append("        }")
                call_args.append("params=_params")
            if body_type is not None:
                if body_is_model:
                    if body_required:
                        call_args.append(
                            'json_body=body.model_dump(mode="json", by_alias=True)'
                        )
                    else:
                        call_args.append(
                            'json_body=body.model_dump(mode="json", by_alias=True)'
                            " if body is not None else None"
                        )
                else:
                    call_args.append("json_body=body")
            if requires_auth:
                call_args.append("auth=True")
            call_args.append("request_timeout=request_timeout")

            joined_args = ", ".join(call_args)
            if needs_resp:
                lines.append(f"        _resp = await self._request({joined_args})")
            else:
                lines.append(f"        await self._request({joined_args})")
            for stmt in ret_stmts:
                lines.append(f"        {stmt}")
            method_blocks.append("\n".join(lines))

    imports: list[str] = [
        GENERATED_HEADER,
        '"""PRTS Torappu（ak-asset-storage）强类型异步客户端（自动生成）。"""',
        "",
        "from __future__ import annotations",
        "",
    ]
    typing_names: list[str] = []
    if uses_any:
        typing_names.append("Any")
    if uses_literal:
        typing_names.append("Literal")
    if typing_names:
        imports.append(f"from typing import {', '.join(typing_names)}")
    if uses_quote:
        imports.append("from urllib.parse import quote as _quote")
    imports.extend(
        [
            "",
            "import httpx",
        ]
    )
    if adapters:
        imports.append("from pydantic import TypeAdapter")
    imports.append("")
    if referenced_models:
        model_list = ", ".join(sorted(referenced_models))
        imports.append(f"from .torappu_models_gen import {model_list}")
        imports.append("")
    if adapters:
        for var_name, type_expr in sorted(adapters.items()):
            imports.append(f"{var_name} = TypeAdapter({type_expr})")
        imports.append("")

    class_header = '''
class TorappuApiClient:
    """PRTS Torappu（ak-asset-storage）OpenAPI 异步客户端。"""

    def __init__(
        self,
        base_url: str,
        *,
        auth_token: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url
        self.auth_token = auth_token
        self.timeout = timeout

    def _url(self, path: str) -> httpx.URL:
        return httpx.URL(self.base_url).join(path)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        auth: bool = False,
        request_timeout: float | None = None,
    ) -> httpx.Response:
        query = (
            {k: v for k, v in params.items() if v is not None}
            if params is not None
            else None
        )
        headers = {"torappu-auth": self.auth_token or ""} if auth else None
        async with httpx.AsyncClient(
            timeout=self.timeout if request_timeout is None else request_timeout
        ) as client:
            resp = await client.request(
                method,
                self._url(path),
                params=query,
                json=json_body,
                headers=headers,
            )
        resp.raise_for_status()
        return resp
'''
    source = (
        "\n".join(imports) + class_header + "\n" + "\n\n".join(method_blocks) + "\n"
    )
    ast.parse(source)
    return source


def _run_datamodel_codegen(schema_path: Path, output_path: Path) -> None:
    uvx = shutil.which("uvx")
    if uvx:
        cmd = [uvx, "--from", DATAMODEL_CODEGEN_SPEC, "datamodel-codegen"]
    else:
        exe = shutil.which("datamodel-codegen")
        if not exe:
            raise RuntimeError(
                "未找到 uvx 或 datamodel-codegen，无法生成 Pydantic 模型"
            )
        ver_proc = subprocess.run(
            [exe, "--version"], capture_output=True, text=True, check=True
        )
        ver_out = (ver_proc.stdout or ver_proc.stderr or "").strip()
        if DATAMODEL_CODEGEN_VERSION not in ver_out.split():
            raise RuntimeError(
                f"当前 datamodel-codegen 版本不匹配：期望 {DATAMODEL_CODEGEN_VERSION}，"
                f"实际 {ver_out!r}（请安装 uv 以使用固定版本）"
            )
        cmd = [exe]

    cmd.extend(
        [
            "--input",
            str(schema_path),
            "--input-file-type",
            "openapi",
            "--output",
            str(output_path),
            "--output-model-type",
            "pydantic_v2.BaseModel",
            "--target-python-version",
            "3.14",
            "--use-standard-collections",
            "--use-union-operator",
            "--use-annotated",
            "--field-constraints",
            "--snake-case-field",
            "--allow-population-by-field-name",
            "--extra-fields",
            "allow",
            "--collapse-root-models",
            "--disable-timestamp",
            "--no-formatters",
        ]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"datamodel-codegen 执行失败（exit={proc.returncode}）：\n{detail}"
        )

    raw = output_path.read_text(encoding="utf-8")
    source = f"{MODELS_GENERATED_HEADER}\n{raw}"
    ast.parse(source)
    output_path.write_text(source, encoding="utf-8")


def _format_with_ruff(paths: list[Path]) -> None:
    ruff = shutil.which("ruff")
    if ruff:
        base = [ruff]
    else:
        uv = shutil.which("uv")
        if not uv:
            raise RuntimeError("未找到 ruff 或 uv，无法格式化生成代码")
        base = [uv, "run", "ruff"]
    config = str(ROOT / "pyproject.toml")
    str_paths = [str(p) for p in paths]
    # 先排版折行，再修可自动修复项（如 import 排序），最后做严格 lint 校验
    subprocess.run(
        [*base, "format", "--config", config, "--quiet", *str_paths],
        cwd=ROOT,
        check=True,
    )
    subprocess.run(
        [*base, "check", "--config", config, "--fix", "--quiet", *str_paths],
        cwd=ROOT,
        check=True,
    )
    subprocess.run(
        [*base, "format", "--config", config, "--quiet", *str_paths],
        cwd=ROOT,
        check=True,
    )
    subprocess.run(
        [*base, "check", "--config", config, "--quiet", *str_paths],
        cwd=ROOT,
        check=True,
    )


def _fetch_schema(url: str) -> dict[str, Any]:
    resp = httpx.get(url, timeout=30.0, follow_redirects=True)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict) or "paths" not in data:
        raise ValueError(f"Invalid OpenAPI document from {url}")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(
        description="从 PRTS Torappu OpenAPI Schema 生成强类型模型与异步客户端"
    )
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="先从线上拉取最新 openapi.json 并更新本地快照",
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_OPENAPI_URL,
        help=f"OpenAPI Schema 地址（默认 {DEFAULT_OPENAPI_URL}）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="仅检查当前生成文件是否与本地快照一致（不一致返回非零退出码）",
    )
    args = parser.parse_args()

    if args.fetch and args.check:
        parser.error("--fetch 与 --check 不能同时使用")

    if args.fetch:
        spec = _fetch_schema(args.url)
        schema_text = json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True)
        schema_text += "\n"
    else:
        if not SCHEMA_PATH.is_file():
            raise FileNotFoundError(
                f"找不到 OpenAPI 快照 {SCHEMA_PATH}，请先运行 --fetch 拉取"
            )
        schema_text = SCHEMA_PATH.read_text(encoding="utf-8")
        spec = json.loads(schema_text)

    # 先在临时目录完整生成并校验，全部通过后再落盘，避免失败时快照与代码不一致
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        tmp_schema = tmp_dir / SCHEMA_PATH.name
        tmp_models = tmp_dir / MODELS_PATH.name
        tmp_client = tmp_dir / CLIENT_PATH.name

        tmp_schema.write_text(schema_text, encoding="utf-8")
        _run_datamodel_codegen(tmp_schema, tmp_models)
        tmp_client.write_text(_generate_client_source(spec), encoding="utf-8")
        _format_with_ruff([tmp_models, tmp_client])

        models_text = tmp_models.read_text(encoding="utf-8")
        client_text = tmp_client.read_text(encoding="utf-8")

    if args.check:
        stale: list[str] = []
        if not MODELS_PATH.is_file() or MODELS_PATH.read_text("utf-8") != models_text:
            stale.append(str(MODELS_PATH.relative_to(ROOT)))
        if not CLIENT_PATH.is_file() or CLIENT_PATH.read_text("utf-8") != client_text:
            stale.append(str(CLIENT_PATH.relative_to(ROOT)))
        if stale:
            sys.stderr.write(
                "以下生成文件已过期，请运行 "
                "`uv run python scripts/gen_torappu_client.py`：\n"
                + "\n".join(f"  - {p}" for p in stale)
                + "\n"
            )
            return 1
        return 0

    if args.fetch:
        SCHEMA_PATH.write_text(schema_text, encoding="utf-8")
    MODELS_PATH.write_text(models_text, encoding="utf-8")
    CLIENT_PATH.write_text(client_text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
