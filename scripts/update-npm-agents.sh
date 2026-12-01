#!/usr/bin/env bash
set -Eeuo pipefail

cd /
agents=(
    @openai/codex
    @anthropic-ai/claude-code
    @github/copilot
    @google/gemini-cli
    @qwen-code/qwen-code
    @moonshot-ai/kimi-code
    opencode-ai
    @kilocode/cli
)
image_prefix=/usr/local
global_root="$(npm root --global --prefix "${image_prefix}")"
updates=()
for agent in "${agents[@]}"; do
    if [[ -f "${global_root}/${agent}/package.json" ]]; then
        installed="$(jq -er .version "${global_root}/${agent}/package.json")"
        latest="$(npm view "${agent}@latest" version --prefer-online)"
        [[ "${installed}" != "${latest}" ]] || continue
        updates+=("${agent}@${latest}")
    else
        updates+=("${agent}@latest")
    fi
done
if (( ${#updates[@]} )); then
    npm install --global --prefix "${image_prefix}" \
        --allow-scripts=@anthropic-ai/claude-code,@kilocode/cli,@moonshot-ai/kimi-code,opencode-ai,@github/keytar,node-pty \
        "${updates[@]}"
else
    echo "All npm agent CLIs are current."
fi
