#!/usr/bin/env bash
set -euo pipefail

# Run on a trusted builder against protected source checkouts.
if (( $# < 2 )); then
  echo "Usage: $0 OUTPUT_DIRECTORY SOURCE_CHECKOUT..." >&2
  exit 2
fi
output=$1
shift
if [[ -e "$output" || -L "$output" ]]; then
  echo "Go module proxy output already exists: $output" >&2
  exit 1
fi
stage=$(mktemp -d "$(dirname -- "$output")/.go-module-proxy.XXXXXXXX")
stage=$(realpath -- "$stage")
trap 'rm -rf -- "$stage"' EXIT
export GOMODCACHE="$stage/modules" GOTOOLCHAIN=local GOWORK=off GOFLAGS=-modcacherw
for source; do
  (
    cd "$source"
    go mod download
  )
done

# The cache download tree already implements the GOPROXY protocol. Retain
# only that payload, so readers verify it using their own go.sum and sumdb.
proxy="$GOMODCACHE/cache/download"
test -d "$proxy"
rm -rf -- "$proxy/sumdb"
find "$proxy" -type f ! -name '*.zip' ! -name '*.mod' ! -name '*.info' ! -name list -delete
find "$proxy" -depth -mindepth 1 -type d -empty -delete
chmod -R a+rX "$proxy"
mv -T -- "$proxy" "$output"
