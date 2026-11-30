#!/usr/bin/env bash
set -euo pipefail

# Hosted runners already have kubectl. On a cold control runner, extract only
# the pinned client from the upstream package without installing it system-wide.
if ! command -v kubectl >/dev/null && [[
    -n "${CS_COVERAGE_CAPACITY_KUBECONFIG_JED:-}${CS_COVERAGE_CAPACITY_KUBECONFIG_MNL2:-}" ||
    -n "${CS_COVERAGE_CAPACITY_KUBECONFIG_MTY:-}${CS_COVERAGE_CAPACITY_KUBECONFIG_RUH:-}"
]]; then
    arch=$(dpkg --print-architecture)
    case "$arch" in
        amd64) digest=8b7cbb11514f5d1d6eadffe61c8338d09d15de551daecc7d0e109d6c4fd0799f ;;
        arm64) digest=a7660aed8fbd6930aecddb73d518e94e2e1f88b7df54c723d236190ececdf42e ;;
        *) exit 1 ;;
    esac
    directory=$(mktemp -d "$RUNNER_TEMP/coverage-kubectl.XXXXXXXX")
    trap 'rm -rf "$directory"' EXIT
    package="$directory/kubectl.deb"
    curl --proto '=https' --proto-redir '=https' --fail --silent --show-error --location --max-time 15 \
        "https://pkgs.k8s.io/core:/stable:/v1.32/deb/$arch/kubectl_1.32.3-1.1_${arch}.deb" -o "$package"
    printf '%s  %s\n' "$digest" "$package" | sha256sum --check --status
    dpkg-deb -x "$package" "$directory"
    export PATH="$directory/usr/bin:$PATH"
fi

python3 -I "$(dirname "$0")/coverage_cs_capacity.py" --placement
