FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
ENV TZ=Europe/Istanbul
ENV PUPPETEER_SKIP_DOWNLOAD=true
ENV PUPPETEER_EXECUTABLE_PATH=/usr/bin/chromium

RUN apt-get update && apt-get install -y \
    ca-certificates \
    curl \
    git \
    jq \
    unzip \
    zsh \
    tmux \
    python3 \
    python3-pip \
    build-essential \
    docker.io \
    && rm -rf /var/lib/apt/lists/*

# Node.js 22
RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get update \
    && apt-get install -y nodejs chromium \
    && node --version \
    && npm --version


# .NET 10 SDK
RUN apt-get update && apt-get install -y dotnet-sdk-10.0

# Claude Code CLI
RUN curl -fsSL https://claude.ai/install.sh | bash

# OpenAI Codex CLI
RUN npm install -g @openai/codex

# OpenCode
RUN curl -fsSL https://opencode.ai/install | bash || true

# Kilo Code CLI
RUN npm install -g @kilocode/cli

# Git Update
RUN apt-get update && apt-get install -y git

# Docker Compose
RUN apt update \
    && apt install -y docker-compose-v2

# Handy extras
RUN npm install -g pnpm

WORKDIR /workspace

EXPOSE 5173 3001

CMD ["/bin/bash"]
