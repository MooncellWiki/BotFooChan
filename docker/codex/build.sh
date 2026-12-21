#!/usr/bin/env bash
# 本地构建 Codex Wiki Sidecar 镜像。
# 可选通过环境变量覆盖版本/分支：
#   CODEX_VERSION=0.179.0 SERAPH_REF=main FGO_WIKIBOT_REF=main ./docker/codex/build.sh
# 若 MooncellWiki/seraph 或 fgo-wikibot 为私有仓库，会自动读取 GITHUB_TOKEN
# 或 `gh auth token` 通过 BuildKit secret 安全传入（不写入镜像层）。
set -euo pipefail

cd "$(dirname "$0")/../.."

CODEX_VERSION="${CODEX_VERSION:-latest}"
SERAPH_REF="${SERAPH_REF:-}"
FGO_WIKIBOT_REF="${FGO_WIKIBOT_REF:-}"
IMAGE="${IMAGE:-starheart/botfoochan-codex}"

if [ -z "${GITHUB_TOKEN:-}" ] && command -v gh >/dev/null 2>&1; then
  GITHUB_TOKEN="$(gh auth token 2>/dev/null || true)"
fi
if [ -z "${GITHUB_TOKEN:-}" ]; then
  GITHUB_TOKEN="$(printf 'protocol=https\nhost=github.com\n\n' | git credential fill 2>/dev/null | sed -n 's/^password=//p' | head -n 1 || true)"
fi

SECRET_ARGS=()
if [ -n "${GITHUB_TOKEN:-}" ]; then
  export GITHUB_TOKEN
  SECRET_ARGS+=(--secret id=github_token,env=GITHUB_TOKEN)
fi

DOCKER_BUILDKIT=1 docker build \
  "${SECRET_ARGS[@]}" \
  --build-arg "CODEX_VERSION=${CODEX_VERSION}" \
  --build-arg "SERAPH_REF=${SERAPH_REF}" \
  --build-arg "FGO_WIKIBOT_REF=${FGO_WIKIBOT_REF}" \
  -t "${IMAGE}:latest" \
  ./docker/codex
