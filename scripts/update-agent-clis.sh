#!/usr/bin/env bash
set -Eeuo pipefail

# Explicit, interactive maintenance command. System tools are refreshed by a build.
cd /
status=0
update-npm-agents || status=1
# Cursor installs and switches releases relative to its installation home.
/usr/local/libexec/devbox/provision-cursor /usr/local/bin/agent update || status=1
exit "${status}"
