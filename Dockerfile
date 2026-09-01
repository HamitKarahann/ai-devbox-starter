FROM ubuntu:24.04

ARG NODE_VERSION=22.23.2
ARG GH_VERSION=2.98.0
ARG CODEX_VERSION=0.152.0
ARG CLAUDE_CODE_VERSION=2.1.252
ARG OPENCODE_VERSION=1.18.25
ARG KILO_CODE_VERSION=7.5.6
ARG PNPM_VERSION=11.25.0
ARG PLAYWRIGHT_VERSION=1.62.1

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=Europe/Istanbul \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    PUPPETEER_SKIP_DOWNLOAD=true \
    PUPPETEER_EXECUTABLE_PATH=/usr/local/bin/chromium \
    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/root/.local/bin:/root/.opencode/bin:/root/.dotnet/tools

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        curl \
        docker-buildx \
        docker-compose-v2 \
        docker.io \
        dotnet-sdk-10.0 \
        git \
        jq \
        python3 \
        python3-pip \
        tmux \
        unzip \
        xz-utils \
        zsh \
    && rm -rf /var/lib/apt/lists/*

# Install a pinned Node.js 22 release from the official cross-platform binaries.
RUN set -eux; \
    dpkg_arch="$(dpkg --print-architecture)"; \
    case "${dpkg_arch}" in \
        amd64) node_arch="x64" ;; \
        arm64) node_arch="arm64" ;; \
        *) echo "Unsupported architecture for Node.js: ${dpkg_arch}" >&2; exit 1 ;; \
    esac; \
    node_archive="node-v${NODE_VERSION}-linux-${node_arch}.tar.xz"; \
    curl -fsSLO "https://nodejs.org/dist/v${NODE_VERSION}/${node_archive}"; \
    curl -fsSLo SHASUMS256.txt "https://nodejs.org/dist/v${NODE_VERSION}/SHASUMS256.txt"; \
    grep " ${node_archive}$" SHASUMS256.txt | sha256sum --check --strict -; \
    tar -xJf "${node_archive}" -C /usr/local --strip-components=1 --no-same-owner; \
    rm -f "${node_archive}" SHASUMS256.txt; \
    node --version; \
    npm --version

# Install the official GitHub CLI release and verify its checksum.
RUN set -eux; \
    gh_arch="$(dpkg --print-architecture)"; \
    case "${gh_arch}" in \
        amd64|arm64) ;; \
        *) echo "Unsupported architecture for GitHub CLI: ${gh_arch}" >&2; exit 1 ;; \
    esac; \
    gh_archive="gh_${GH_VERSION}_linux_${gh_arch}.tar.gz"; \
    curl -fsSLO "https://github.com/cli/cli/releases/download/v${GH_VERSION}/${gh_archive}"; \
    curl -fsSLo gh_checksums.txt "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_checksums.txt"; \
    grep " ${gh_archive}$" gh_checksums.txt | sha256sum --check --strict -; \
    tar -xzf "${gh_archive}"; \
    install -m 0755 "gh_${GH_VERSION}_linux_${gh_arch}/bin/gh" /usr/local/bin/gh; \
    rm -rf "${gh_archive}" gh_checksums.txt "gh_${GH_VERSION}_linux_${gh_arch}"; \
    gh --version

# Pin agent CLIs so rebuilding the same commit remains predictable.
RUN npm install --global \
        "@openai/codex@${CODEX_VERSION}" \
        "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
        "opencode-ai@${OPENCODE_VERSION}" \
        "@kilocode/cli@${KILO_CODE_VERSION}" \
        "pnpm@${PNPM_VERSION}" \
        "playwright@${PLAYWRIGHT_VERSION}" \
    && npm cache clean --force

# Ubuntu's chromium package is a Snap transition package and has no usable
# browser binary in a container. Playwright supplies Chromium for both amd64
# and arm64, outside /root so the persistent home volume cannot mask it.
RUN playwright install --with-deps chromium \
    && chromium_path="$(find "${PLAYWRIGHT_BROWSERS_PATH}" -type f -path '*/chrome-linux*/chrome' -print -quit)" \
    && test -n "${chromium_path}" \
    && ln -s "${chromium_path}" /usr/local/bin/chromium \
    && chmod -R a+rX "${PLAYWRIGHT_BROWSERS_PATH}" \
    && chromium --version \
    && rm -rf /var/lib/apt/lists/*

# Fail the image build if a promised tool is not callable.
RUN node --version | grep -E '^v22\.' \
    && dotnet --version \
    && docker --version \
    && docker buildx version \
    && docker compose version \
    && gh --version \
    && codex --version \
    && claude --version \
    && opencode --version \
    && kilo --version \
    && pnpm --version \
    && playwright --version \
    && chromium --version \
    && playwright screenshot --browser=chromium \
        'data:text/html,<title>playwright-smoke</title><h1>ready</h1>' \
        /tmp/playwright-smoke.png \
    && test -s /tmp/playwright-smoke.png \
    && rm -f /tmp/playwright-smoke.png

WORKDIR /workspace

EXPOSE 3000 3001 5173

CMD ["/bin/bash"]
