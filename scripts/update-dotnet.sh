#!/usr/bin/env bash
set -Eeuo pipefail

# Resolve only generally available SDKs. Keep the existing .NET 10 target
# usable side by side with the current SDK (including its matching runtime).
release_index="$(curl -fsSL https://builds.dotnet.microsoft.com/dotnet/release-metadata/releases-index.json)"
latest="$(jq -er '[."releases-index"[] | select(."support-phase" == "active" or ."support-phase" == "maintenance") | ."latest-sdk" | select(test("^[0-9]+[.][0-9]+[.][0-9]+$"))] | max_by(split(".") | map(tonumber))' <<< "${release_index}")"
channel10="$(jq -ec 'first(."releases-index"[] | select(."channel-version" == "10.0"))' <<< "${release_index}")"
sdk10="$(jq -er '."latest-sdk"' <<< "${channel10}")"
releases_url="$(jq -er '."releases.json"' <<< "${channel10}")"
# The default global.json roll-forward policy stays in the requested feature band.
sdk10_1xx="$(curl -fsSL "${releases_url}" | jq -er '
    [.releases[].sdks[]?.version | select(test("^10[.]0[.]1[0-9]{2}$"))]
    | max_by(split(".") | map(tonumber))')"
installer="$(mktemp)"
trap 'rm -f "${installer}"' EXIT
for sdk in "${latest}" "${sdk10}" "${sdk10_1xx}"; do
    if [[ -x "${DOTNET_ROOT}/dotnet" && -f "${DOTNET_ROOT}/sdk/${sdk}/dotnet.dll" ]]; then
        continue
    fi
    if [[ ! -s "${installer}" ]]; then
        curl -fsSL https://dot.net/v1/dotnet-install.sh -o "${installer}"
    fi
    args=(--version "${sdk}" --install-dir "${DOTNET_ROOT}" --no-path)
    if [[ "${sdk}" != "${latest}" ]]; then
        args+=(--skip-non-versioned-files)
    fi
    bash "${installer}" "${args[@]}"
done
