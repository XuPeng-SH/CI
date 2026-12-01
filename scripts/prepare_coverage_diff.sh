#!/usr/bin/env bash
set -euo pipefail

worktree=$1
output=$2
: "${PR_REPOSITORY:?}" "${PR_NUMBER:?}" "${PR_BASE_SHA:?}" "${PR_HEAD_SHA:?}"
: "${GITHUB_API_URL:?}" "${GITHUB_SERVER_URL:?}" "${GH_TOKEN:?}"

if [[ ! "$PR_REPOSITORY" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ||
    ! "$PR_NUMBER" =~ ^[1-9][0-9]*$ ||
    ! "$PR_BASE_SHA" =~ ^[a-f0-9]{40}$ ||
    ! "$PR_HEAD_SHA" =~ ^[a-f0-9]{40}$ ]]; then
    echo '::error::Invalid PR identity for Coverage diff' >&2
    exit 1
fi
if [[ "$(git -C "$worktree" rev-parse HEAD)" != "$PR_HEAD_SHA" ]]; then
    echo '::error::Coverage checkout differs from the tested PR head' >&2
    exit 1
fi

github_json() {
    curl --fail --silent --show-error --connect-timeout 8 --max-time 15 \
        --retry 2 --retry-max-time 25 \
        -H 'Accept: application/vnd.github+json' \
        -H "Authorization: Bearer $GH_TOKEN" \
        -H 'X-GitHub-Api-Version: 2022-11-28' \
        "$GITHUB_API_URL/repos/$PR_REPOSITORY/$1"
}

if ! github_json "pulls/$PR_NUMBER" | jq -e --arg head "$PR_HEAD_SHA" '.head.sha == $head' >/dev/null; then
    echo '::error::The live PR head could not be verified for Coverage' >&2
    exit 1
fi

# The event fixes the base SHA. Page two also returns the merge base and skips
# the changed-file patches GitHub includes on the first page.
if ! ancestor=$(github_json "compare/$PR_BASE_SHA...$PR_HEAD_SHA?page=2&per_page=1" |
    jq -er --arg base "$PR_BASE_SHA" '
        select(.base_commit.sha == $base) | .merge_base_commit.sha |
        select(type == "string" and test("^[a-f0-9]{40}$"))
    '); then
    echo '::error::Could not resolve the tested PR merge base for Coverage' >&2
    exit 1
fi

# Keep the shallow head checkout. Fetch the ancestor's trees and let Git request
# only the missing blobs needed for the changed Go files.
upstream="$GITHUB_SERVER_URL/$PR_REPOSITORY.git"
basic_auth=$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 | tr -d '\r\n')
git_upstream() {
    # Also bound stalled HTTP reads when diff fetches missing blobs on demand.
    GIT_HTTP_LOW_SPEED_LIMIT=1 GIT_HTTP_LOW_SPEED_TIME="${GIT_HTTP_LOW_SPEED_TIME:-60}" \
    GIT_CONFIG_COUNT=1 \
        GIT_CONFIG_KEY_0="http.$GITHUB_SERVER_URL/.extraheader" \
        GIT_CONFIG_VALUE_0="Authorization: Basic $basic_auth" \
        git -C "$worktree" \
        -c "remote.coverage-base.url=$upstream" \
        -c remote.coverage-base.promisor=true \
        -c remote.coverage-base.partialclonefilter=blob:none "$@"
}
if ! git -C "$worktree" cat-file -e "$ancestor^{commit}" 2>/dev/null; then
    git_upstream fetch --no-tags --no-recurse-submodules --depth=1 --filter=blob:none coverage-base "$ancestor"
fi

# Restrict the patch to Go paths. Force text even when an attribute disables
# diffs for a source file. The parser handles bytes in fixtures on these paths.
temp=$(mktemp "${output}.XXXXXX")
trap 'rm -f -- "$temp"' EXIT
git_upstream -c core.quotePath=false diff --text --no-ext-diff --no-textconv --no-color \
    --find-renames --src-prefix=a/ --dst-prefix=b/ "$ancestor" "$PR_HEAD_SHA" -- '*.go' > "$temp"
mv -f -- "$temp" "$output"
printf 'Coverage diff uses merge base %s and head %s\n' "$ancestor" "$PR_HEAD_SHA"
