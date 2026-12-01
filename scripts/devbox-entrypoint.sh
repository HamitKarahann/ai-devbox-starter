#!/bin/sh
set -u
ready=true

# Docker's static PATH also serves direct exec sessions for the default root user.
if [ -n "${HOME:-}" ] && [ "$HOME" != /root ]; then
    PATH=${PATH%:/root/.local/bin:/root/.cargo/bin:/root/.opencode/bin:/root/.dotnet/tools}
    export PATH="$PATH:$HOME/.local/bin:$HOME/.cargo/bin:$HOME/.opencode/bin:$HOME/.dotnet/tools"
fi

# Hydrate only the native cache, preserving custom package-manager selections.
# Check the selected launchers even when copying the bundled packages succeeds.
bundled_corepack=/opt/corepack
corepack_helper=/usr/local/lib/devbox/merge-corepack-defaults.py
if [ -n "${COREPACK_HOME+x}" ]; then
    cache=${COREPACK_HOME:-.}
    cache_check=--check-override
else
    cache_check=--check-cache
    # Corepack uses the first defined base, including an empty or relative
    # value. Use Node's path and home rules for numeric users as well.
    cache=$(NODE_OPTIONS='' /usr/local/bin/node -p '
        const path = require("node:path");
        const base = process.env.XDG_CACHE_HOME ?? process.env.LOCALAPPDATA
            ?? path.join(require("node:os").homedir(), ".cache");
        path.join(base, "node/corepack")
    ' 2>/dev/null) || cache=
    if [ -n "$cache" ] && mkdir -p -- "$cache" 2>/dev/null && [ -w "$cache" ]; then
        defaults=lastKnownGood.json
        if rsync -rlt --exclude="/$defaults" -- "$bundled_corepack/" "$cache/"; then
            flock "$cache" /usr/bin/python3 -I "$corepack_helper" \
                "$bundled_corepack/$defaults" "$cache"
        fi
    fi
fi
if [ -z "$cache" ] || ! /usr/bin/python3 -I "$corepack_helper" "$cache_check" "$cache"; then
    export COREPACK_HOME="$bundled_corepack"
    # A separate docker exec would not inherit this process-local fallback.
    printf 'devbox-entrypoint: Corepack cache validation (%s) failed. Using /opt/corepack for this process. Detached readiness is withheld because docker exec cannot inherit the fallback. Restore the cache or configure COREPACK_HOME=/opt/corepack.\n' "$cache_check" >&2
    ready=false
else
    case "$cache" in
        /*) ;;
        *)  # Corepack can pass a relative Yarn launcher to Node as a module name.
            COREPACK_HOME="$(pwd -P)/$cache"
            export COREPACK_HOME
            printf '%s\n' 'devbox-entrypoint: Corepack validated a relative cache path. Detached readiness is withheld because docker exec may start in another directory. Set COREPACK_HOME to the absolute cache path.' >&2
            ready=false ;;
    esac
fi

# Seed writable homes on a best-effort basis. The requested command may run
# under a numeric UID with no writable home and may not use Rust at all.
user_rustup=${RUSTUP_HOME:-${HOME:+$HOME/.rustup}}
seed=/usr/local/share/devbox/rustup-seed
if [ -n "$user_rustup" ] && mkdir -p -- "$user_rustup/toolchains" 2>/dev/null; then
    if [ ! -e "$user_rustup/settings.toml" ] && [ -w "$user_rustup" ]; then
        cp --update=none -- "$seed/settings.toml" "$user_rustup/" || ready=false
    fi
    bundled="$user_rustup/toolchains/devbox-stable"
    if [ ! -e "$bundled" ] && [ -w "$user_rustup/toolchains" ]; then
        # The seed link resolves to the current image's architecture.
        ln -sfT -- "$seed/toolchains/devbox-stable" "$bundled" || ready=false
    fi
    # rustup resolves a project's "stable" to the fully qualified host name.
    # Give it a private native installation so component changes survive recreation.
    sysroot=$(readlink -e -- "$seed/toolchains/devbox-stable")
    stable_name=${sysroot##*/}
    stable="$user_rustup/toolchains/$stable_name"
    if [ -n "$sysroot" ] && [ ! -e "$stable" ] && [ ! -L "$stable" ] && [ -w "$user_rustup/toolchains" ]; then
        (
            stage=$(mktemp -d "$user_rustup/.stable.XXXXXXXX") || exit 1
            trap 'rm -rf -- "$stage"' EXIT
            cp -R --preserve=mode,timestamps --reflink=auto -- "$sysroot" "$stage/toolchain" || exit 1
            mv -nT -- "$stage/toolchain" "$stable" || exit 1
            if [ ! -e "$stage/toolchain" ]; then
                mkdir -p -- "$user_rustup/update-hashes" &&
                    rsync -- "/usr/local/rustup/update-hashes/$stable_name" "$user_rustup/update-hashes/"
            fi
        ) || ready=false
    fi
    if [ ! -r "$user_rustup/settings.toml" ] || [ ! -x "$stable/bin/rustc" ] || [ ! -x "$bundled/bin/rustc" ]; then
        ready=false
    fi
else
    if [ -z "${RUSTUP_HOME+x}" ]; then
        export RUSTUP_HOME="$seed"
    fi
    ready=false
fi

# The detached launchers mount a fresh tmpfs here for each container start.
if [ -d /run/devbox ] && "$ready"; then
    mkdir -p -m 0700 /run/devbox/ready
fi
exec "$@"
