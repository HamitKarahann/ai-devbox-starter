#!/usr/bin/env bash
set -Eeuo pipefail

# Avoid project-specific global.json, rust-toolchain and packageManager overrides.
cd /
status=0

version_line() {
    local label="$1"
    local output
    shift
    if ! output="$("$@")" || [[ -z "${output}" ]]; then
        printf '%-18s %s\n' "${label}" "version unavailable" >&2
        status=1
        return
    fi
    output="${output%%$'\n'*}"
    printf '%-18s %s\n' "${label}" "${output}"
}

version_line "Node.js" node --version
version_line "npm" npm --version
version_line "Git" git --version
version_line "Git LFS" git lfs version
version_line "GitHub CLI" gh --version
version_line "Azure CLI" az version --query '"azure-cli"' --output tsv
version_line "Azure DevOps" az extension show --name azure-devops --query version --output tsv
version_line "Python" python --version
version_line "pip" pip --version
version_line "uv" uv --version
version_line "Rust" rustc --version
version_line ".NET" dotnet --version
version_line "Docker" docker --version
version_line "Codex" codex --version
version_line "Claude Code" claude --version
version_line "Cursor Agent" agent --version
version_line "Copilot" copilot --version
version_line "Gemini" gemini --version
version_line "Qwen Code" qwen --version
version_line "Kimi Code" kimi --version
version_line "OpenCode" opencode --version
version_line "Kilo Code" kilo --version
version_line "pnpm" pnpm --version
version_line "Yarn" yarn --version
version_line "Playwright" playwright --version
version_line "Chromium" chromium --version
exit "${status}"
