"""Collect the package evidence and compact mode:set profiles from both UT workers."""
import argparse
import heapq
import json
from collections import Counter
from itertools import groupby
from operator import itemgetter
from pathlib import Path


def artifact(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected a regular coverage artifact: {path}")
    return path


def combined_manifest(root, head):
    plans = [json.loads(artifact(root / str(i) / "coverage-group-plan.json").read_bytes()) for i in (0, 1)]
    results = [json.loads(artifact(root / str(i) / "ut-coverage-skip-manifest.json").read_bytes()) for i in (0, 1)]
    if not head or any(result["source_sha"] != head for result in results):
        raise ValueError("source does not match the admitted PR head")
    if any(plans[0][key] != plans[1][key] for key in ("groups", "scope_sha256", "scope_count")):
        raise ValueError("group plans differ")
    left, right = map(set, plans[0]["groups"])
    if not left or not right or left & right or len(left | right) != plans[0]["scope_count"]:
        raise ValueError("incomplete or overlapping group scope")
    counts = Counter()
    for i, (plan, result) in enumerate(zip(plans, results)):
        if plan["selected_group"] != i or set(result["started_packages"]) != set(plan["groups"][i]):
            raise ValueError(f"group {i} package scope does not match its plan")
        if result["producer_status"] != "passed" or result["malformed_events"] or result["failed"] or result["package_timeouts"]:
            raise ValueError(f"group {i} reported incomplete or failed tests")
        events = result["event_counts"]
        if not isinstance(events, dict) or any(type(count) is not int or count < 0 for count in events.values()):
            raise ValueError(f"group {i} reported invalid event counts")
        counts.update(events)
    shared = ("schema", "source_sha", "producer_status", "producer_reason", "malformed_events", "note")
    combined = {key: results[0][key] for key in shared}
    combined["event_counts"] = dict(counts)
    for key in ("started_packages", "skipped_tests", "packages_without_tests", "failed", "package_timeouts"):
        combined[key] = results[0][key] + results[1][key]
    combined["started_packages"] = sorted(combined["started_packages"])
    combined["runner"] = "two isolated runner jobs"
    mode = results[0]["storage_mode"]
    combined["storage_mode"] = mode if mode == results[1]["storage_mode"] else "mixed"
    # The workers can overlap. Their individual durations do not determine wall time.
    combined["elapsed_seconds"] = None
    combined["workers"] = [
        {
            "group": group,
            "runner": result["runner"],
            "storage_mode": result["storage_mode"],
            "elapsed_seconds": result["elapsed_seconds"],
        }
        for group, result in enumerate(results)
    ]
    return combined


def records(path):
    # The worker compactor writes strictly increasing byte keys and a 0/1 hit.
    # Bound each read even if an artifact lost its record delimiters.
    limit = 1 << 20
    previous = b""
    with artifact(path).open("rb") as source:
        if source.readline(len(b"mode: set\n") + 1) != b"mode: set\n":
            raise ValueError(f"invalid coverage header in {path}")
        while line := source.readline(limit + 1):
            key = line[:-3]
            name, _, statements = key.partition(b" ")
            if (len(line) > limit or line[-3:] not in (b" 0\n", b" 1\n") or
                    not name or not statements.isdigit() or key <= previous):
                raise ValueError(f"invalid or unordered compact coverage record in {path}")
            if b"pkg/pb" in name or b"pkg/sql/parsers/goyacc" in name or b"yaccpar" in name:
                raise ValueError(f"unexpected generated path in compact worker profile: {path}")
            previous = key
            yield key, line[-2:-1]
    if not previous:
        raise ValueError(f"empty compact coverage profile in {path}")


def merge_profiles(root, destination):
    # Only the current record from each sorted worker profile needs to be resident.
    streams = [records(root / str(i) / "ut-coverage.out") for i in (0, 1)]
    with destination.open("wb") as output:
        output.write(b"mode: set\n")
        for key, rows in groupby(heapq.merge(*streams), key=itemgetter(0)):
            hit = max(value for _, value in rows)
            output.write(key + b" " + hit + b"\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--expected-sha", required=True)
    args = parser.parse_args()
    manifest = combined_manifest(args.root / "groups", args.expected_sha)
    merge_profiles(args.root / "profiles", args.profile)
    args.manifest.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Validated {len(manifest['started_packages'])} packages across both groups")


if __name__ == "__main__":
    main()
