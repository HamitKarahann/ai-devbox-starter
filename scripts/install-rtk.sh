#!/bin/sh
set -eu
version=1.2.1
arch=$(dpkg --print-architecture)
case "$arch" in
    amd64) digest=6a1bcd0e5f17bda35207fca45b1dfb68d1c10292a2829481b21cf651397c0724 ;;
    arm64) digest=f4ad26cee6fa7d86e9be65d1ee0152bf9c900633964f3f54dd49bfbb39f964a0 ;;
    *) echo "Unsupported RTK Linux architecture: $arch" >&2; exit 1 ;;
esac
package=$(mktemp)
trap 'rm -f "$package"' EXIT
curl -fsSL --retry 3 "https://github.com/rtk-ai/rtk/releases/download/v$version/rtk-oss_${version}-1_${arch}.deb" -o "$package"
printf '%s  %s\n' "$digest" "$package" | sha256sum -c -
test "$(dpkg-deb -f "$package" Architecture)" = "$arch"
dpkg -i "$package"
/usr/bin/rtk --version
