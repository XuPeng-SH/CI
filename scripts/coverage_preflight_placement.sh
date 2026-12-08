#!/usr/bin/env bash
set -euo pipefail

kubectl_bin=$(bash "$(dirname "$0")/coverage_prepare_kubectl.sh")
if [[ -n "$kubectl_bin" ]]; then
    export PATH="$kubectl_bin:$PATH"
    trap 'rm -rf "${kubectl_bin%/usr/bin}"' EXIT
fi

python3 -I "$(dirname "$0")/coverage_cs_capacity.py" --placement
