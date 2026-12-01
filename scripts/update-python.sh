#!/usr/bin/env bash
set -Eeuo pipefail

# These destinations apply only while provisioning the image interpreter.
export UV_PYTHON_INSTALL_DIR=/opt/uv/python
export UV_PYTHON_BIN_DIR=/usr/local/bin

# Include installed versions and downloads for this platform. Ignore preview
# and free-threaded builds when choosing the devbox's default interpreter.
version="$(uv --no-config python list 3 --output-format json | jq -er '
    [.[] | select(.implementation == "cpython" and .variant == "default")
         | .version | select(test("^[0-9]+[.][0-9]+[.][0-9]+$"))]
    | max_by(split(".") | map(tonumber))')"
uv --no-config python install --default --force "${version}"

# CPython's helper derives its include prefix from argv[0]. Invoke it by
# its real path so that it also finds the headers under the managed prefix.
prefix="$("${UV_PYTHON_BIN_DIR}/python3" -c 'import sys; print(sys.base_prefix)')"
config="${prefix}/bin/python3-config"
test -x "${config}"
printf '#!/bin/sh\nexec "%s" "$@"\n' "${config}" > "${UV_PYTHON_BIN_DIR}/python3-config"
chmod 0755 "${UV_PYTHON_BIN_DIR}/python3-config"

# pkg-config needs a stable prefix so the relative paths inside CPython's .pc
# files keep pointing to its headers and libraries when the version changes.
ln -sfnT "${prefix}" /opt/uv/default
printf '%s\n' "${prefix}/lib" > /etc/ld.so.conf.d/devbox-python.conf
ldconfig
