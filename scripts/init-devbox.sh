#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
umask 077
mkdir -p .devbox
identity=.devbox/identity.yaml
if [[ ! -f "$identity" ]]; then
    if [[ -e "$identity" || -L "$identity" ]]; then
        echo "Expected an installation identity file at $identity." >&2
        exit 1
    fi
    stage=$(mktemp -d .devbox/init.XXXXXXXX)
    trap 'rm -rf -- "$stage"' EXIT
    mkdir "$stage/identity-seed"
    nonce=$(od -An -N16 -tx1 /dev/urandom | tr -d '[:space:]')
    printf 'services:\n  installation:\n    hostname: devbox-%s\n' "$nonce" > "$stage/identity-seed/identity.yaml"
    # Renaming into the parent elects one complete, nonempty directory.
    # Concurrent starters and retries after interruption read the same seed.
    seed=.devbox/identity-seed/identity.yaml
    if ! mv "$stage/identity-seed" .devbox/ 2>/dev/null && [[ ! -f "$seed" ]]; then
        echo "Could not publish the installation identity in .devbox/identity-seed." >&2
        exit 1
    fi
    if [[ ! -f "$identity" ]]; then
        cp "$seed" "$stage/identity.yaml"
        mv "$stage/identity.yaml" "$identity"
    fi
fi
if [[ ! -e .devbox/credentials.env ]]; then
    : >> .devbox/credentials.env
fi
awk '$1 == "hostname:" {print $2}' "$identity"
