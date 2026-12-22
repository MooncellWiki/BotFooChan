#!/usr/bin/env bash
# 本地构建 Wiki Worker Sidecar 公开镜像（基于 Pi，不含私有仓库源码，无需 GitHub Token）。
# 可选通过环境变量覆盖版本/分支/提交 SHA：
#   PI_VERSION=0.73.1 FGO_WIKIBOT_REF=master TORAPPU_REF=main ./docker/pi/build.sh
set -euo pipefail

cd "$(dirname "$0")/../.."

resolve_sha() {
  local repo="$1" ref="$2" out="" sha=""
  if [ -z "$ref" ] || [ "$ref" = "HEAD" ]; then
    out=$(git ls-remote "$repo" HEAD) || return 1
    sha=$(printf '%s\n' "$out" | awk 'NR==1 {print $1}')
  elif [[ "$ref" =~ ^[0-9a-fA-F]{40}$ ]]; then
    sha="$ref"
  else
    out=$(git ls-remote "$repo" "refs/tags/${ref}^{}" "refs/tags/${ref}" "refs/heads/${ref}") || return 1
    sha=$(printf '%s\n' "$out" | awk -v r="$ref" '
      $2 == "refs/tags/" r "^{}" { print $1; found=1; exit }
      $2 == "refs/tags/" r && !tag { tag=$1 }
      $2 == "refs/heads/" r && !head { head=$1 }
      END { if (!found) print (tag ? tag : head) }
    ')
  fi
  if [[ ! "$sha" =~ ^[0-9a-fA-F]{40}$ ]]; then
    echo "Failed to resolve ${repo} (${ref:-HEAD}) to a 40-char commit SHA" >&2
    return 1
  fi
  printf '%s' "$sha"
}

PI_VERSION="${PI_VERSION:-latest}"
FGO_WIKIBOT_REF=$(resolve_sha https://github.com/MooncellWiki/fgo-wikibot.git "${FGO_WIKIBOT_REF:-}")
TORAPPU_REF=$(resolve_sha https://github.com/MooncellWiki/torappu.git "${TORAPPU_REF:-}")
IMAGE="${IMAGE:-starheart/botfoochan-pi}"

DOCKER_BUILDKIT=1 docker build \
  --build-arg "PI_VERSION=${PI_VERSION}" \
  --build-arg "FGO_WIKIBOT_REF=${FGO_WIKIBOT_REF}" \
  --build-arg "TORAPPU_REF=${TORAPPU_REF}" \
  -t "${IMAGE}:latest" \
  ./docker/pi
