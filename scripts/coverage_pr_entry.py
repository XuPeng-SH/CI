"""Trusted event adapter. No dispatch, cache publication or PR-head execution."""
import datetime as dt
from http.client import HTTPException
import json
import os
import re
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

PROJECT = "matrixorigin/matrixone"
ENTRY = PROJECT + "/.github/workflows/entrypoint.yaml@refs/heads/main"
APPROVAL_ENTRY = PROJECT + "/.github/workflows/approved-pr-ci.yml@refs/heads/main"
RELEASE_BASE = "4.2-dev"
RELEASE_ENTRY = PROJECT + f"/.github/workflows/entrypoint.yaml@refs/heads/{RELEASE_BASE}"
S3_TESTS = ("cs_s3_fixture_test", "object_storage_arguments_test", "object_storage_test", "s3_fs_test")
RELEASE_FIXTURES = {
    "replay": "pkg/embed/firstreplay/cn_first_logtail_reconnect_test.go",
    "admission": "pkg/testutil/clusteradmission/admission.go",
    "intent_linux": "pkg/testutil/clusteradmission/intent_lock_linux.go",
    "service_admission": "pkg/tests/service/admission_test.go",
}
FIXTURE_QUERY = (
    """
query($ancestor: GitObjectID!, $base: GitObjectID!, $owner: String!, $name: String!, $head: GitObjectID!, $release: Boolean!) {
  target: repository(owner: "matrixorigin", name: "matrixone") { object(oid: $ancestor) { ...Fixture } }
  source: repository(owner: $owner, name: $name) { object(oid: $head) { ...Fixture ...ReleaseFixture @include(if: $release) } }
  current: repository(owner: "matrixorigin", name: "matrixone") @include(if: $release) { object(oid: $base) { ...ReleaseFixture } }
}
fragment Fixture on Commit {
"""
    + "\n".join(f'  {name}: file(path: "pkg/fileservice/{name}.go") {{ mode oid }}' for name in S3_TESTS)
    + "\n}\nfragment ReleaseFixture on Commit {\n"
    + "\n".join(f'  {name}: file(path: "{path}") {{ mode oid }}' for name, path in RELEASE_FIXTURES.items())
    + "\n}"
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def github_json(path, token, payload=None):
    request = Request("https://api.github.com/" + path,
                      data=None if payload is None else json.dumps(payload).encode(),
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with build_opener(NoRedirect).open(request, timeout=10) as response:
        limit = 128 * 1024
        size = response.getheader("Content-Length")
        raw = response.read(limit + 1)
        if len(raw) > limit or (size is not None and len(raw) != int(size)):
            raise ValueError("incomplete GitHub response")
    return json.loads(raw)


def regular_blob(entry):
    if entry and entry["mode"] in (0o100644, 0o100755):
        return entry["oid"]
    return None


def matches_target_fixture(source, sha, base, token):
    try:
        # GitHub includes the merge base on every page and the changed-file patches only on page one.
        comparison = github_json(f"repos/{PROJECT}/compare/{base}...{sha}?page=2&per_page=1", token)
        ancestor = comparison["merge_base_commit"]["sha"]
        if not re.fullmatch(r"[0-9a-f]{40}", ancestor):
            raise ValueError("invalid merge base")
        current_base = comparison["base_commit"]["sha"] if base == RELEASE_BASE else ancestor
        if not re.fullmatch(r"[0-9a-f]{40}", current_base):
            raise ValueError("invalid current base")
        owner, repo = source.split("/")
        variables = {"ancestor": ancestor, "base": current_base, "owner": owner, "name": repo, "head": sha,
                     "release": base == RELEASE_BASE}
        result = github_json("graphql", token, {"query": FIXTURE_QUERY, "variables": variables})
        if "errors" in result:
            raise ValueError("incomplete fixture query")
        target = result["data"]["target"]["object"]
        head = result["data"]["source"]["object"]
        for name in S3_TESTS:
            expected = regular_blob(target[name])
            if not expected or not re.fullmatch(r"[0-9a-f]{40}", expected) or regular_blob(head[name]) != expected:
                print(f"::notice::Using Shanghai Coverage. pkg/fileservice/{name}.go is missing or differs "
                      f"from the merge base with {base} ({ancestor[:12]}).")
                return False
        if base == RELEASE_BASE:
            # A missing current-base file keeps all release heads on the
            # single-slot route until the required admission fix is merged.
            current = result["data"]["current"]["object"]
            for name, path in RELEASE_FIXTURES.items():
                expected = regular_blob(current[name])
                if not expected or not re.fullmatch(r"[0-9a-f]{40}", expected) or regular_blob(head[name]) != expected:
                    print(f"::notice::Using Shanghai Coverage. {path} is missing or differs from "
                          f"the current {base} base ({current_base[:12]}).")
                    return False
        return True
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        print(f"::notice::Using Shanghai Coverage. GitHub could not verify the Coverage fixtures against {PROJECT}@{base}.")
        return False


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def require_caller(ctx, action):
    entries = (APPROVAL_ENTRY,) if action == "labeled" else (ENTRY, RELEASE_ENTRY)
    require(any(ctx == (PROJECT, "pull_request_target", entry) for entry in entries), "unexpected caller")


def route(ctx, event, live, member_status, verify_s3_fixture, *, enable_4_2_dev=False, admission=""):
    action = event["action"]
    require_caller(ctx, action)
    if action == "labeled":
        sender = event.get("sender", {})
        require(admission.startswith("external:") and event.get("label", {}).get("name") == "ci:run-approved"
                and sender.get("id") == 37929162 and sender.get("type") == "Bot"
                and sender.get("login") == "mergify[bot]", "unexpected approval event")
    else:
        require(action in {"opened", "synchronize", "reopened", "ready_for_review"}, "unexpected event action")
    pr = event["pull_request"]
    number = event["number"]
    require(type(number) is int and 0 < number < 10_000_000
            and number == pr["number"] == live["number"], "PR number differs")
    def identity(p):
        return (p["base"]["repo"]["full_name"], p["base"]["ref"], p["head"]["repo"]["full_name"],
                p["head"]["sha"], p["user"]["login"])
    project, base, source, sha, author = identity(live)
    require(identity(pr) == identity(live) and project == PROJECT
            and live["state"] == "open" and re.fullmatch(r"[0-9a-f]{40}", sha)
            and re.fullmatch(r"[\w.-]+/[\w.-]+", source, re.ASCII)
            and re.fullmatch(r"[\w-]+", author, re.ASCII), "stale or invalid PR identity")
    require(ctx[2] != RELEASE_ENTRY or base == RELEASE_BASE, "unexpected base for release caller")
    # The approved client never follows membership redirects. A 302 is not
    # proof of membership; like a 404 it must never grant access to cache runners.
    require(member_status in (204, 302, 404), "membership could not be verified")
    if admission:
        # Only the protected caller can attest an admission. It has verified
        # the writer or the exact external receipt before invoking Coverage.
        require(ctx[2] in (ENTRY, APPROVAL_ENTRY) and base == "main" and not live["head"]["repo"]["archived"]
                and admission in {"external:" + sha, "writer:" + sha}, "invalid preflight admission")
        if admission == "external:" + sha:
            require(action in {"labeled", "synchronize"} and not live["draft"], "unexpected external revision")
        if admission == "external:" + sha or member_status != 204:
            return {"route": "legacy", "allowed": "false", "approved_head": sha}
    # Never use an arbitrary caller-selected head, runner label or environment.
    # Draft and PR type labels do not alter CS eligibility. The old path
    # still enforces its own org/safe-to-test eligibility.
    cache_base = base == "main" or (base == RELEASE_BASE and enable_4_2_dev)
    if not cache_base or live["head"]["repo"]["archived"] or member_status != 204:
        return {"route": "legacy", "allowed": "false"}
    if not verify_s3_fixture(source, sha):
        return {"route": "legacy", "allowed": "false"}
    return {"route": "cache", "allowed": "true", "head_sha": sha, "head_repository": source}


def main():
    import node_cache_real_pr_gate as approved  # immutable reviewed helper checkout
    ctx = tuple(os.environ[k] for k in ("GITHUB_REPOSITORY", "GITHUB_EVENT_NAME", "GITHUB_WORKFLOW_REF"))
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    require_caller(ctx, event["action"])
    number = event["number"]
    require(type(number) is int and 0 < number < 10_000_000, "invalid PR number")
    token = os.environ["CS_PR_METADATA_TOKEN"]
    status, pr = approved.read(f"repos/{PROJECT}/pulls/{number}", token)
    require(status == 200, "PR metadata unavailable")
    status, checks = approved.membership(pr["user"]["login"], os.environ["CS_CACHE_READ_TOKEN"], token)
    admitted_source = os.environ.get("COVERAGE_ADMITTED_SOURCE")
    admitted_head = os.environ.get("COVERAGE_ADMITTED_HEAD")
    base = pr["base"]["ref"]

    def verify_fixture(source, sha):
        if admitted_source is not None or admitted_head is not None:
            # The trusted retry selector receives these exact values from the
            # parent eligibility job after its fixture verification succeeds.
            attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
            if not (attempt.isascii() and attempt.isdecimal() and int(attempt) > 1
                    and (source, sha) == (admitted_source, admitted_head)):
                return False
        return matches_target_fixture(source, sha, base, token)

    result = route(ctx, event, pr, status, verify_fixture, admission=os.environ.get("COVERAGE_ADMISSION", ""),
                   enable_4_2_dev=os.environ.get("COVERAGE_ENABLE_4_2_DEV") == "true")
    if result["route"] == "cache":
        # Preserve the validation workflow's allowlisted, independently auditable
        # authorization receipt; neither tokens nor the complete API payload are logged.
        receipt = {"schema": 2, "allowed": "true", "head_sha": result["head_sha"],
                   "head_repository": result["head_repository"], "pr_number": str(number),
                   "base_ref": pr["base"]["ref"],
                   "author": pr["user"]["login"], "project_cache_namespace": PROJECT,
                   "verified_membership_http_status": status, "membership_checks": checks,
                   "checked_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        if base == RELEASE_BASE:
            receipt["release_admission_slots"] = 2
        approved.c.atomic_json(Path(os.environ["RUNNER_TEMP"]) / "real-pr-authorization.json", receipt)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as f:
        for key, value in result.items():
            print(f"{key}={value}", file=f)


if __name__ == "__main__":
    main()
