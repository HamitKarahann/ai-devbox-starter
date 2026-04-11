# AI Devbox Starter

This starter pack gives you a Docker-based workspace for AI agent CLIs and app development.

Included:
- Claude Code
- OpenAI Codex CLI
- OpenCode
- Node.js 22
- Docker CLI inside the container
- Default port mappings: 3000, 3001, 8080, 8081

## Quick start

1. Copy `.env.example` to `.env`
2. Add your API keys
3. Run:

```bash
docker compose build --no-cache
docker compose up -d
```

Or:

```bash
chmod +x scripts/rebuild.sh
./scripts/rebuild.sh
```

## Notes

- The container mounts `/var/run/docker.sock`, so Docker commands inside the container use the host Docker daemon.
- `./workspace` is mounted into `/workspace`.
- Rebuilding with `--no-cache` helps fetch the latest CLI versions.
- Using latest versions is convenient, but not always stable. Pin versions later if you want a more reproducible setup.
