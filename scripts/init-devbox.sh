#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
umask 077

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

valid_hostname() {
    [[ $1 =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ && ${#1} -le 64 ]]
}

# Find assignments without evaluating dotenv text. Skip quoted continuation
# lines so text inside an unrelated value cannot masquerade as a setting.
dotenv_assignment() {
    [[ -f .env ]] || return 0
    awk -v key="$1" -v single_quote="'" '
        function closing_quote(text, quote, start, i, ch) {
            for (i = start; i <= length(text); i++) {
                ch = substr(text, i, 1)
                if (ch == "\\") i++
                else if (ch == quote) return i
            }
            return 0
        }
        {
            if (continued != "") {
                end = closing_quote($0, continued, 1)
                if (!end) next
                $0 = substr($0, end + 1)
                continued = ""
            }
            if (NR == 1) sub(/^\357\273\277/, "")
            sub(/^[[:space:]]*/, "")
            sub(/^export[[:space:]]+/, "")
            if (!match($0, /^[^#[:space:]=:]+[[:space:]]*[:=][[:space:]]*/)) next
            name = substr($0, 1, RLENGTH)
            sub(/[[:space:]]*[:=].*$/, "", name)
            value = substr($0, RLENGTH + 1)
            quote = substr(value, 1, 1)
            if (quote == "\"" || quote == single_quote) {
                end = closing_quote(value, quote, 2)
                if (!end) continued = quote
                else value = substr(value, 2, end - 2)
            } else {
                sub(/ #.*$/, "", value)
                sub(/[[:space:]]*$/, "", value)
            }
            if (name == key) assignment = "set:" value
        }
        END { if (assignment != "") print assignment }
    ' .env
}

migrate_legacy_hostname() (
    local identity=.devbox/identity.yaml
    if [[ ! -e $identity && ! -L $identity ]]; then
        identity=.devbox/identity-seed/identity.yaml
        if [[ ! -e $identity && ! -L $identity ]]; then
            return
        fi
    fi

    local assignment
    assignment=$(dotenv_assignment DEVBOX_HOSTNAME)
    [[ $assignment != set:* ]] || return 0

    [[ -f $identity ]] || fail "Expected an installation identity file at $identity."
    local hostname
    hostname=$(awk '$1 == "hostname:" { print $2 }' "$identity")
    if [[ $hostname == \"*\" || $hostname == \'*\' ]]; then
        hostname=${hostname:1:${#hostname}-2}
    fi
    valid_hostname "$hostname" ||
        fail "Could not read a literal hostname from $identity. Set DEVBOX_HOSTNAME in .env."

    local lock=.env.devbox-init.lock attempt
    for ((attempt = 0; ; attempt++)); do
        if mkdir "$lock" 2>/dev/null; then
            break
        fi
        ((attempt < 100)) ||
            fail "Could not lock .env. If no initializer is running, remove the empty $lock directory and retry."
        sleep 0.1
    done
    trap 'rmdir "$lock"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    # Another invocation may have migrated while this one was waiting.
    assignment=$(dotenv_assignment DEVBOX_HOSTNAME)
    [[ $assignment != set:* ]] || return 0

    if [[ -e .env || -L .env ]]; then
        if [[ -L .env || ! -f .env || ! -w .env ||
              -z $(find .env -prune \( -perm -200 -o -perm -020 -o -perm -002 \) -print) ]]; then
            fail "Cannot update .env safely. Add DEVBOX_HOSTNAME to .env using the hostname in $identity."
        fi
        printf '\nDEVBOX_HOSTNAME=%s\n' "$hostname" >> .env
    else
        printf 'DEVBOX_HOSTNAME=%s\n' "$hostname" >> .env
    fi
)

migrate_legacy_hostname
if [[ ${1-} == --migrate-only ]]; then
    exit
fi

hostname=${DEVBOX_HOSTNAME-}
if [[ -z ${DEVBOX_HOSTNAME+x} ]]; then
    assignment=$(dotenv_assignment DEVBOX_HOSTNAME)
    hostname=${assignment#set:}
fi

if [[ -z $hostname ]]; then
    hostname=${COMPOSE_PROJECT_NAME-}
    if [[ -z ${COMPOSE_PROJECT_NAME+x} ]]; then
        assignment=$(dotenv_assignment COMPOSE_PROJECT_NAME)
        hostname=${assignment#set:}
    fi
    if [[ -z $hostname ]]; then
        hostname=$(printf '%s' "${PWD##*/}" | LC_ALL=C tr '[:upper:]' '[:lower:]' |
            LC_ALL=C tr -cd 'a-z0-9_-' | sed 's/^[-_]*//')
    fi
fi

if ! valid_hostname "$hostname"; then
    # Let Compose resolve expressions when a standalone caller has the plugin.
    if ! hostname=$(docker compose config --format json ai-devbox 2>/dev/null | awk -F '"' '
        /^  "[^"]+":/ { services = ($2 == "services") }
        services && /^    "[^"]+":/ { devbox = ($2 == "ai-devbox") }
        services && devbox && /^      "hostname": "/ { print $4 }
    ') || ! valid_hostname "$hostname"; then
        fail "Export the resolved DEVBOX_HOSTNAME before running this script."
    fi
fi
printf '%s\n' "$hostname"
