#!/usr/bin/env bash
set -Eeuo pipefail

cd "$(dirname "$0")/.."
./scripts/init-devbox.sh --migrate-only
docker compose build --pull --no-cache
docker compose up --wait --no-build --pull never
