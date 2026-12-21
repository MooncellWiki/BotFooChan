#!/usr/bin/env bash
# 本地构建 Wiki Worker Sidecar 公开镜像（基于 Pi，不含私有仓库源码，无需 GitHub Token）。
# 可选通过环境变量覆盖版本/分支：
#   PI_VERSION=0.73.1 FGO_WIKIBOT_REF=master ./docker/codex/build.sh
set -euo pipefail

cd "$(dirname "$0")/../.."

PI_VERSION="${PI_VERSION:-latest}"
FGO_WIKIBOT_REF="${FGO_WIKIBOT_REF:-}"
IMAGE="${IMAGE:-starheart/botfoochan-codex}"

DOCKER_BUILDKIT=1 docker build \
  --build-arg "PI_VERSION=${PI_VERSION}" \
  --build-arg "FGO_WIKIBOT_REF=${FGO_WIKIBOT_REF}" \
  -t "${IMAGE}:latest" \
  ./docker/codex
