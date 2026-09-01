# AI Devbox Starter

Docker-based development workspace for AI agent CLIs and application development.

## Included tools

- Claude Code
- OpenAI Codex CLI
- OpenCode
- Kilo Code CLI
- GitHub CLI (`gh`)
- Node.js 22 and pnpm
- .NET 10 SDK
- Python 3
- Docker CLI, Buildx, and Docker Compose
- Playwright and Chromium

The image supports `amd64` and `arm64`. Tool versions are pinned as Docker build arguments so upgrades are explicit and reproducible.

## Quick start

1. Create your local environment file:

   ```bash
   cp .env.example .env
   ```

2. Add the API keys you want to use. `GH_TOKEN` is optional; without it you can authenticate interactively with `gh auth login`.

3. Build and start the devbox:

   ```bash
   docker compose build
   docker compose up -d
   docker compose exec ai-devbox bash
   ```

   The equivalent Make targets are `make build`, `make up`, and `make shell`.

To rebuild without cache:

```bash
./scripts/rebuild.sh
```

## Workspace and ports

- `./workspace` is mounted at `/workspace`.
- `/root` uses the persistent `ai_devbox_home` volume, retaining CLI logins and settings across rebuilds.
- Ports `3000`, `3001`, and `5173` are mapped to the host. Add project-specific port mappings to `docker-compose.yml` when needed.

## GitHub CLI

Authenticate interactively:

```bash
gh auth login
gh auth status
```

Alternatively, set `GH_TOKEN` in `.env`. The `.env` file is ignored by both Git and the Docker build context.

## Security note

The container runs as privileged, disables the default AppArmor and seccomp confinement, and mounts `/var/run/docker.sock`. Together these settings provide effectively unrestricted host-level access. Only run trusted projects and tools in this devbox. Remove `privileged`, `security_opt`, and the Docker socket mount when this access is unnecessary.
