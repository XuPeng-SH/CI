"""Sanitized Coverage failure details shared by the worker and dispatcher."""

import json
import re
import sys
from pathlib import Path

PHASES = {
    "configure_coverage": "Coverage setup",
    "discover_packages": "Go package discovery",
    "build_coverage_scope": "Coverage scope discovery",
    "select_coverage_group": "Coverage group selection",
    "prepare_cgo": "CGo build",
    "configure_native_flags": "Native build setup",
    "cs_s3_smoke": "CS S3 smoke (Coverage UT did not start)",
    "launch_coverage_suite": "Coverage UT",
    "compact_profile": "Coverage profile compaction",
}
SMOKE_TESTS = frozenset({
    "TestObjectStorages/cs-s3/minio/basic",
    "TestS3FSFromSpecs/cs-s3/streaming_write",
    "TestCSStoragePrefixScopedInitialization",
    "TestCITestS3ErrorRedactsDetails",
    "TestCSStorageArgumentsPreservePrefix",
    "TestCITestS3FixtureSafety",
    "TestValidCITestS3Prefix",
})
ERROR_CODES = (
    "AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "NoSuchBucket",
    "RequestTimeTooSkewed", "AuthorizationHeaderMalformed", "InvalidRequest",
    "DeadlineExceeded", "Canceled", "unknown",
)
FIXTURE_ERROR = re.compile(
    r"CS S3 (initialize fixture|list fixture prefix|remove fixture object) failed "
    r"\(HTTP ([0-9]{1,3}), code (" + "|".join(ERROR_CODES) + r"), type [*a-zA-Z0-9_.]+\)\s*$"
)
LOCATION = r"(?:file_service|s3_fs|object_storage(?:_arguments)?|cs_s3_fixture)_test\.go:[1-9][0-9]{0,5}"
ASSERTION_LOCATION = re.compile(r"^\s*(" + LOCATION + r"):\s")
ERROR_CLASSES = (
    ("deadline_exceeded", ("context deadline exceeded", "context.deadlineexceedederror{}")),
    ("connection_reset", ("connection reset by peer",)),
    ("connection_refused", ("connection refused",)),
    ("dns_lookup", ("no such host",)),
    ("io_timeout", ("i/o timeout",)),
    ("canceled", ("context canceled",)),
)
REASONS = {
    "coverage_setup_failed": "Coverage worker setup failed before UT started",
    "runner_build_dependencies_failure": "Runner dependency setup failed before UT started",
    "node_cache_configuration_failure": "Node cache setup failed before UT started",
    "coverage_phase_deadline": "Coverage phase timed out",
    "coverage_preparation_or_compaction_failure": "Coverage preparation or compaction failed",
    "coverage_step_terminated_without_status": "Coverage step stopped before recording a result",
    "post_test_phase_failure": "Coverage failed after UT finished",
    "coverage_profile_artifact_upload_failure": "Coverage profile upload failed",
    "incremental_cache_validation_failure": "Incremental cache validation failed",
    "internal_deadline": "Coverage UT timed out",
    "package_no_progress": "Coverage package made no test progress before its deadline",
    "fallback_deadline": "Coverage UT timed out",
    "runner_unresponsive": "Coverage UT runner stopped responding",
    "runner_exit_without_status": "Coverage UT runner exited before recording a result",
    "command_exit": "Coverage UT command failed",
}
TOKENS = {
    "smoke_location": LOCATION,
    "smoke_signal": "unknown|go_test_timeout|assertion|" + "|".join(name for name, _ in ERROR_CLASSES),
    "smoke_operation": r"(initialize_fixture|list_fixture_prefix|remove_fixture_object) "
                       r"smoke_http_status=[0-9]{1,3} smoke_error_code=(?:" + "|".join(ERROR_CODES) + ")",
}


def smoke_lines(report):
    """Retain the first diagnostic for the first failed leaf, never raw output."""
    failed, locations, signals = [], {}, {}
    assertion_errors, later_assertions = set(), set()
    fallback = None
    with report.open(encoding="utf-8", errors="replace") as events:
        for line in events:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            test, action, output = event.get("Test"), event.get("Action"), event.get("Output")
            if action == "fail" and isinstance(test, str) and test in SMOKE_TESTS:
                if test not in failed:
                    failed.append(test)
            if action != "output" or not isinstance(output, str):
                continue
            if not failed and fallback is None and output.startswith("panic: test timed out after "):
                fallback = "smoke_signal=go_test_timeout"
            if not isinstance(test, str):
                continue
            if test.split("/", 2)[:2] in (["TestObjectStorages", "cs-s3"], ["TestS3FSFromSpecs", "cs-s3"]):
                if match := FIXTURE_ERROR.search(output):
                    operation, status, code = match.groups()
                    diagnostic = (f"smoke_operation={operation.replace(' ', '_')} "
                                  f"smoke_http_status={status} smoke_error_code={code}")
                    signals.setdefault(test, diagnostic)
                    if not failed:
                        fallback = fallback or diagnostic
            if test not in SMOKE_TESTS:
                continue
            if match := ASSERTION_LOCATION.match(output):
                if test in locations:
                    later_assertions.add(test)
                else:
                    locations[test] = match[1]
            if test in locations and output.lstrip().startswith("Error:"):
                assertion_errors.add(test)
            if test in assertion_errors and test not in later_assertions:
                lower = output.lower()
                for name, markers in ERROR_CLASSES:
                    if any(marker in lower for marker in markers):
                        signals.setdefault(test, f"smoke_signal={name}")
                        break

    if not failed:
        return [fallback or "smoke_signal=unknown"]
    first = failed[0]
    lines = [f"smoke_failed_test={test}" for test in failed]
    if first in locations:
        lines.append(f"smoke_location={locations[first]}")
    if signal := signals.get(first) or ("smoke_signal=assertion" if first in locations else fallback):
        lines.append(signal)
    return lines


def safe_phase(lines):
    if not isinstance(lines, list) or not lines or not isinstance(lines[0], str):
        return []
    header = re.fullmatch(r"phase=([a-z0-9_]+) status=([0-9]{1,3})", lines[0])
    if not header or header[1] not in PHASES or not 0 < int(header[2]) <= 255:
        return []
    safe = [lines[0]]
    # Preparation failures append raw tool output after the phase header.
    if header[1] == "cs_s3_smoke":
        for line in lines[1:32]:
            if not isinstance(line, str) or len(line) > 256:
                continue
            key, _, value = line.partition("=")
            if key in ("smoke_failed_test", "smoke_missing_test_pass") and value in SMOKE_TESTS:
                safe.append(line)
            elif key in TOKENS and re.fullmatch(TOKENS[key], value):
                safe.append(line)
    return safe


def phase_details(lines):
    safe = safe_phase(lines)
    if not safe:
        return None
    phase_field, code = safe[0].split()
    detail = f"{PHASES[phase_field.split('=')[1]]} (exit {code.split('=')[1]})"
    fields = {}
    for line in safe[1:]:
        key, _, value = line.partition("=")
        if key in ("smoke_failed_test", "smoke_missing_test_pass"):
            fields.setdefault("test", f"missing pass for {value}" if key == "smoke_missing_test_pass" else value)
        elif key == "smoke_signal":
            fields.setdefault(key, value.replace("_", " "))
        else:
            fields.setdefault(key, value)
    return " · ".join([detail, *fields.values()])


def status_details(status):
    if not isinstance(status, dict) or status.get("result") not in ("failed", "timeout"):
        return None
    reason = status.get("reason")
    details = (phase_details(status.get("phase_failure")), REASONS.get(reason) if isinstance(reason, str) else None)
    return " · ".join(detail for detail in details if detail) or None


def read_phase(path):
    if not path.is_file() or path.is_symlink():
        return []
    with path.open("rb") as source:
        return source.read(4096).decode("ascii", errors="replace").splitlines()


def read_status(path):
    if not path.is_file() or path.is_symlink():
        return None
    try:
        with path.open("rb") as source:
            data = source.read(32769)
        return json.loads(data) if len(data) <= 32768 else None
    except (OSError, ValueError):
        return None


if __name__ == "__main__":
    command, path, *extra = sys.argv[1:]
    if command == "smoke":
        print("\n".join(smoke_lines(Path(path))))
    elif command == "lines":
        lines = safe_phase(read_phase(Path(path)))
        if lines:
            print(json.dumps(lines))
    elif command == "display":
        lines = safe_phase(read_phase(Path(path)))
        status = read_status(Path(extra[0]))
        if isinstance(status, dict) and lines:
            status["phase_failure"] = lines
        if detail := status_details(status) or phase_details(lines):
            print(detail)
