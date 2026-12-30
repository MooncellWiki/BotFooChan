# syntax=docker/dockerfile:1

# Wiki Worker Sidecar（基于 @earendil-works/pi-coding-agent）：
# 为 Wiki Worker 提供隔离的容器执行环境，内置：
# - Pi coding agent CLI（@earendil-works/pi-coding-agent，走标准 OpenAI Responses / Chat / Anthropic API）
# - MooncellWiki/fgo-wikibot（公开仓库，仅只读/预演用途）
# - MooncellWiki/torappu（公开仓库，含 OpenArknightsFBS，PRTS 明日方舟官方解包与资源反查）
# - MooncellWiki/seraph 的全部公开 Python 依赖（UnityPy / crijndael / httpx2 等）；
#   私有 seraph 源码不打入公开镜像，运行期按需只读挂载到 /opt/tools/seraph 即可直接生效
# - 受控内网网关 CLI（wiki-mw / wiki-draft / wiki-report / wiki-web）
#
# 安全边界：容器内绝不存放 MediaWiki BotPassword 凭据，也无法直接调用
# action=edit 写主空间；所有草稿提交与最终写入均经由 BotFooChan 内网网关
# 与确定性审批权限层完成。

ARG PI_VERSION=""
ARG FGO_WIKIBOT_REF=""
ARG TORAPPU_REF=""

# 1. 在 Debian Bookworm Node 镜像里把 @earendil-works/pi-coding-agent 装到独立目录
#    默认走提交的 package-lock.json（npm ci --ignore-scripts），传入不同 PI_VERSION 时按指定版本安装
FROM node:22-bookworm-slim AS node-stage

ARG PI_VERSION

WORKDIR /opt/pi-cli

COPY package.json package-lock.json ./

RUN LOCKED_VERSION=$(node -p 'require("./package.json").dependencies["@earendil-works/pi-coding-agent"]') \
  && if [ -n "${PI_VERSION}" ] && [ "${PI_VERSION}" != "${LOCKED_VERSION}" ]; then \
       npm install --ignore-scripts --no-audit --no-fund "@earendil-works/pi-coding-agent@${PI_VERSION}"; \
     else \
       npm ci --ignore-scripts --no-audit --no-fund; \
     fi \
  && PI_OFFLINE=1 PI_TELEMETRY=0 node /opt/pi-cli/node_modules/@earendil-works/pi-coding-agent/dist/cli.js --version \
  && rm -rf /root/.npm

# 2. Python 3.13（seraph / fgo-wikibot / torappu 均要求 >=3.13，且 crijndael/UnityPy
#    有 cp313 轮子；arm64 架构下 UnityPy 需从源码编译，因此 builder 阶段带上 build-essential）
FROM python:3.13-slim-bookworm AS python-builder

ARG FGO_WIKIBOT_REF
ARG TORAPPU_REF

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
  && apt-get install -y --no-install-recommends \
    build-essential \
    ca-certificates \
    curl \
    git \
  && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

WORKDIR /opt/tools

# 静态 ffmpeg（来自 MooncellWiki/ffmpeg-build，供 torappu 的 Audio/Video 任务使用）
RUN ARCH=$(uname -m | sed 's/^aarch64$/arm64/') \
  && case "${ARCH}" in \
       arm64)  FFMPEG_SHA256="5ae8517585f4cbfc609b2dda1c3ae6be688da30ecd38cb0a94169e9310b6c6da" ;; \
       x86_64) FFMPEG_SHA256="772caafa67914a74d39df51ac62077deea4eaee5390e89bebc284d69cf3af54e" ;; \
       *) echo "Unsupported arch: ${ARCH}" >&2; exit 1 ;; \
     esac \
  && mkdir -p /opt/ffmpeg \
  && curl -fsSL -o /tmp/ffmpeg.tar.gz "https://github.com/MooncellWiki/ffmpeg-build/releases/download/v8.0-4/ffmpeg-8.0-audio-${ARCH}-linux-gnu.tar.gz" \
  && echo "${FFMPEG_SHA256}  /tmp/ffmpeg.tar.gz" | sha256sum -c - \
  && tar -xzf /tmp/ffmpeg.tar.gz -C /opt/ffmpeg --strip-components=2 --wildcards '*/bin/*' \
  && rm -f /tmp/ffmpeg.tar.gz \
  && chmod +x /opt/ffmpeg/*

# 静态/预编译 fd 10.3.0（Debian Bookworm 自带的 fd-find 为 8.6.0，缺少 Pi find 工具所需的 --no-require-git）
RUN ARCH=$(uname -m) \
  && case "${ARCH}" in \
       aarch64) FD_TARGET="aarch64-unknown-linux-gnu"; FD_SHA256="66f297e404400a3358e9a0c0b2f3f4725956e7e4435427a9ae56e22adbe73a68" ;; \
       x86_64)  FD_TARGET="x86_64-unknown-linux-gnu";  FD_SHA256="c3c2bc79f838e780173fc8f18b337ec273e7ba17c7ff8f551be29fc3c19b7916" ;; \
       *) echo "Unsupported arch: ${ARCH}" >&2; exit 1 ;; \
     esac \
  && mkdir -p /opt/fd \
  && curl -fsSL -o /tmp/fd.tar.gz "https://github.com/sharkdp/fd/releases/download/v10.3.0/fd-v10.3.0-${FD_TARGET}.tar.gz" \
  && echo "${FD_SHA256}  /tmp/fd.tar.gz" | sha256sum -c - \
  && tar -xzf /tmp/fd.tar.gz -C /opt/fd --strip-components=1 --wildcards '*/fd' \
  && rm -f /tmp/fd.tar.gz \
  && chmod +x /opt/fd/fd

RUN if [ -n "${FGO_WIKIBOT_REF}" ]; then \
      git init /opt/tools/fgo-wikibot \
      && git -C /opt/tools/fgo-wikibot remote add origin https://github.com/MooncellWiki/fgo-wikibot.git \
      && git -C /opt/tools/fgo-wikibot fetch --depth 1 origin "${FGO_WIKIBOT_REF}" \
      && git -C /opt/tools/fgo-wikibot checkout --detach FETCH_HEAD; \
    else \
      git clone --depth 1 https://github.com/MooncellWiki/fgo-wikibot.git /opt/tools/fgo-wikibot; \
    fi \
  && git -C /opt/tools/fgo-wikibot rev-parse --short HEAD > /opt/tools/fgo-wikibot.rev \
  && if [ -n "${TORAPPU_REF}" ]; then \
      git init /opt/tools/torappu \
      && git -C /opt/tools/torappu remote add origin https://github.com/MooncellWiki/torappu.git \
      && git -C /opt/tools/torappu fetch --depth 1 origin "${TORAPPU_REF}" \
      && git -C /opt/tools/torappu checkout --detach FETCH_HEAD \
      && git -C /opt/tools/torappu submodule update --init --recursive; \
    else \
      git clone --depth 1 --recurse-submodules https://github.com/MooncellWiki/torappu.git /opt/tools/torappu; \
    fi \
  && git -C /opt/tools/torappu rev-parse --short HEAD > /opt/tools/torappu.rev

# 预装 fgo-wikibot、torappu、Sidecar Runner 以及 seraph 运行期全部公共依赖
# （torappu 以非 editable 方式装入 /opt/venv，避免工作区 tools/torappu 误改污染已安装包）
RUN uv venv /opt/venv \
  && uv pip install --python /opt/venv/bin/python --no-cache \
    -e /opt/tools/fgo-wikibot \
    /opt/tools/torappu \
    "anyio>=4.0.0,<5.0.0" \
    "beautifulsoup4>=4.12.3,<5.0.0" \
    "click>=8.1.7,<9.0.0" \
    "crijndael>=1.0.0,<2.0.0" \
    "fastapi>=0.115.0,<1.0.0" \
    "httpx>=0.28.0,<1.0.0" \
    "httpx2[http2]>=2.0.0,<3.0.0" \
    "loguru>=0.7.0,<1.0.0" \
    "lxml>=5.3.0,<7.0.0" \
    "msgpack>=1.1.0,<2.0.0" \
    "numpy>=2.2.4,<3.0.0" \
    "pillow>=11.0.0,<13.0.0" \
    "pycryptodome>=3.20.0,<5.0.0" \
    "pydantic>=2.0.0,<3.0.0" \
    "pydantic-settings>=2.0.0,<3.0.0" \
    "tenacity>=9.0.0,<10.0.0" \
    "unitypy==1.25.4" \
    "uvicorn[standard]>=0.34.0,<1.0.0" \
  && printf '/opt/tools/seraph\n' > /opt/venv/lib/python3.13/site-packages/external_tools.pth

# 3. 精简运行时镜像
FROM python:3.13-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
  TZ=Asia/Shanghai \
  PYTHONUNBUFFERED=1 \
  VIRTUAL_ENV="/opt/venv" \
  PATH="/opt/pi-runner/bin:/opt/venv/bin:${PATH}" \
  PI_OFFLINE="1" \
  PI_TELEMETRY="0" \
  PI_SKIP_VERSION_CHECK="1" \
  SERAPH_STORAGE_DIR="/data/shared/seraph" \
  SERAPH_ASSETS_DIR="/opt/tools/seraph/assets" \
  STORAGE_DIR="/data/shared/torappu" \
  FBS_DIR="/opt/tools/torappu/OpenArknightsFBS/FBS" \
  ASSETS_DIR="/opt/tools/torappu/assets" \
  WORKSPACES_DIR="/data/workspaces" \
  SHARED_DIR="/data/shared" \
  RUNTIME_DIR="/run/wiki-tickets" \
  TOOLS_DIR="/opt/tools"

RUN apt-get update \
  && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    diffutils \
    file \
    git \
    jq \
    less \
    patch \
    procps \
    ripgrep \
  && rm -rf /var/lib/apt/lists/*

COPY --from=node-stage /usr/local/bin/node /usr/local/bin/node
COPY --from=node-stage /opt/pi-cli /opt/pi-cli
# 走未打包的 dist/cli.js 而非 bin 默认指向的 dist/bundle/cli.js，
# 确保 package.json overrides 锁定的已修复传递依赖（如 minimatch）在运行期实际生效
RUN chmod +x /opt/pi-cli/node_modules/@earendil-works/pi-coding-agent/dist/cli.js \
  && ln -sf /opt/pi-cli/node_modules/@earendil-works/pi-coding-agent/dist/cli.js /usr/local/bin/pi \
  && pi --version

COPY --from=python-builder /opt/ffmpeg/ /usr/bin/
COPY --from=python-builder /opt/fd/fd /usr/local/bin/fd
COPY --from=python-builder /opt/venv /opt/venv
COPY --from=python-builder /opt/tools /opt/tools

WORKDIR /opt/pi-runner
COPY runner.py /opt/pi-runner/runner.py
COPY bin/ /opt/pi-runner/bin/

# 写入 /etc/profile.d/ 保证 login shell 下 python/python3 命中 /opt/venv，
# 并把全部工具 CLI 软链到 /usr/local/bin 双重兜底。
RUN chmod +x /opt/pi-runner/bin/wiki-* /opt/pi-runner/bin/seraph \
  && printf 'export VIRTUAL_ENV=/opt/venv\nexport PATH="/opt/pi-runner/bin:/opt/venv/bin:$PATH"\n' \
     > /etc/profile.d/pi-tools.sh \
  && for bin in /opt/pi-runner/bin/wiki-* /opt/pi-runner/bin/seraph /opt/venv/bin/wikibot /opt/venv/bin/fgo-wikibot /opt/venv/bin/torappu; do \
       ln -sf "$bin" "/usr/local/bin/$(basename "$bin")"; \
     done \
  && mkdir -p /data/shared/seraph /data/shared/torappu/assetbundle /data/shared/atlas /data/workspaces /run/wiki-tickets /opt/tools/seraph \
  && /opt/venv/bin/python -m compileall -q /opt/tools/fgo-wikibot \
  && /opt/venv/bin/python -m py_compile /opt/pi-runner/runner.py /opt/pi-runner/bin/_wiki_client.py \
  && chmod -R a-w /opt/tools/fgo-wikibot /opt/tools/torappu \
  && bash -lc 'pi --version && fd --version && torappu --version && ffmpeg -version >/dev/null && python3 -c "import fastapi, wikibot, torappu, UnityPy, crijndael, httpx2, ark_fbs; cfg = torappu.get_config(); assert cfg.fbs_dir.is_dir() and any(cfg.fbs_dir.glob(\"*.fbs\")), cfg.fbs_dir; assert cfg.assets_dir.is_dir(), cfg.assets_dir; print(\"pi sidecar deps ok\")"'

EXPOSE 8099

CMD ["uvicorn", "runner:app", "--app-dir", "/opt/pi-runner", "--host", "0.0.0.0", "--port", "8099"]
