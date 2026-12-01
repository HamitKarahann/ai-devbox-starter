#!/usr/bin/env bash
set -Eeuo pipefail

node_arch="$(dpkg --print-architecture)"

case "${node_arch}" in
    amd64) node_arch="x64" ;;
    arm64) node_arch="arm64" ;;
    *)
        echo "Unsupported architecture for Node.js: ${node_arch}" >&2
        exit 1
        ;;
esac

node_version="$(
    curl -fsSL https://nodejs.org/dist/index.json \
        | jq -er 'first(.[] | select(.lts != false) | .version)'
)"

if [[ -z "${node_version}" || "${node_version}" == "null" ]]; then
    echo "Could not resolve the latest Node.js LTS release." >&2
    exit 1
fi

if command -v node >/dev/null 2>&1 && [[ "$(node --version)" == "${node_version}" ]]; then
    echo "Node.js ${node_version} is already current."
    exit 0
fi

temp_dir="$(mktemp -d)"
trap 'rm -rf "${temp_dir}"' EXIT

node_archive="node-${node_version}-linux-${node_arch}.tar.xz"
curl -fsSL "https://nodejs.org/dist/${node_version}/${node_archive}" \
    -o "${temp_dir}/${node_archive}"
curl -fsSL "https://nodejs.org/dist/${node_version}/SHASUMS256.txt" \
    -o "${temp_dir}/SHASUMS256.txt"

(
    cd "${temp_dir}"
    grep " ${node_archive}$" SHASUMS256.txt | sha256sum --check --strict -
)

tar -xJf "${temp_dir}/${node_archive}" \
    -C /usr/local \
    --strip-components=1 \
    --no-same-owner

echo "Installed Node.js $(node --version)."
