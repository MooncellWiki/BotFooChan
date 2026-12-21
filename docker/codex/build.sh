#!/usr/bin/env bash
# 本地构建 Codex Wiki Sidecar 公开镜像（不含任何私有仓库源码，无需 GitHub Token）。
# 可选通过环境变量覆盖版本/分支：
#   CODEX_VERSION=0.179.0 FGO_WIKIBOT_REF=master ./docker/codex/build.sh
set -euo pipefail

cd "$(dirname "$0")/../.."

CODEX_VERSION="${CODEX_VERSION:-latest}"
FGO_WIKIBOT_REF="${FGO_WIKIBOT_REF:-}"
IMAGE="${IMAGE:-starheart/botfoochan-codex}"

DOCKER_BUILDKIT=1 docker build \
  --build-arg "CODEX_VERSION=${CODEX_VERSION}" \
  --build-arg "FGO_WIKIBOT_REF=${FGO_WIKIBOT_REF}" \
  -t "${IMAGE}:latest" \
  ./docker/codex
