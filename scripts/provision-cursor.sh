#!/bin/sh
set -eu

# Archive owners belong to the publisher. Extract as root without the ability
# to assign those IDs, including while an update is still in progress.
export HOME=/opt/cursor
export TAR_OPTIONS='--no-same-owner --no-same-permissions'
umask 022
mkdir -p "$HOME"
exec 9<"$HOME"
flock 9
normalize_release() {
    trap '' HUP INT TERM
    find "$HOME" \( ! -uid 0 -o ! -gid 0 \) -exec chown -h root:root -- {} + || exit 1
    find "$HOME" ! -type l -perm /022 -exec chmod go-w -- {} + || exit 1
}
trap normalize_release EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
setpriv --bounding-set=-chown -- "$@" 9<&-
