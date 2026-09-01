#!/usr/bin/env bash
set -Eeuo pipefail

docker compose down
docker compose build --no-cache
docker compose up -d
