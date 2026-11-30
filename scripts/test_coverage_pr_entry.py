"""Coverage admission, worker placement and coverage profile contracts."""
import copy
import hashlib
from http.client import IncompleteRead, RemoteDisconnected
import json
import os
import subprocess
import textwrap
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from unittest import mock
from scripts.coverage_pr_entry import (
    ENTRY, PROJECT, RELEASE_BASE, RELEASE_ENTRY, RELEASE_S3_FIXTURE_BLOBS,
    S3_FIXTURE_BLOBS, has_s3_fixture, main, route,
)

ROOT = Path(__file__).resolve().parents[1]
LEGACY_HELPER_SHA = "96874e708fa46db2af5a6f833b64bbd448b2d4d8"
CALLER = (PROJECT, "pull_request_target", ENTRY)
RELEASE_CALLER = (PROJECT, "pull_request_target", RELEASE_ENTRY)


class EntryTest(unittest.TestCase):
    def setUp(self):
        self.verify_fixture = mock.Mock(return_value=True)
        self.pr = {"number": 32871, "state": "open", "draft": False, "labels": [{"name": "size/XL"}],
                   "base": {"repo": {"full_name": PROJECT}, "ref": "main"},
                   "head": {"repo": {"full_name": "example/matrixone", "archived": False}, "sha": "a"*40},
                   "user": {"login": "example"}}
        self.event = {"number": 32871, "action": "synchronize", "pull_request": copy.deepcopy(self.pr)}

    def test_fork_and_source_are_bound_to_the_event(self):
        out = route(CALLER, self.event, self.pr, 204, self.verify_fixture)
        self.assertEqual((out["head_sha"], out["head_repository"], out["route"]),
                         ("a"*40, "example/matrixone", "cache"))
        for target, key, value in [(self.pr["head"], "sha", "b"*40),
                                   (self.pr["head"]["repo"], "full_name", "other/matrixone"),
                                   (self.pr, "state", "closed"), (self.pr, "number", 1)]:
            old = target[key]; target[key] = value
            with self.assertRaises(ValueError):
                route(CALLER, self.event, self.pr, 204, self.verify_fixture)
            target[key] = old

    def test_unverified_requests_cannot_get_cache_runners(self):
        for status in (403, 401, 500):
            with self.assertRaises(ValueError):
                route(CALLER, self.event, self.pr, status, self.verify_fixture)
        self.assertEqual(route(CALLER, self.event, self.pr, 404, self.verify_fixture)["route"], "legacy")
        self.assertEqual(route(CALLER, self.event, self.pr, 302, self.verify_fixture)["route"], "legacy")
        for label in ("safe-to-test", "kind/test-ci"):
            self.pr["labels"] = [{"name": label}]
            self.assertEqual(route(CALLER, self.event, self.pr, 404, self.verify_fixture)["route"], "legacy")
        for ctx in [(PROJECT, "workflow_dispatch", ENTRY), (PROJECT, "pull_request", ENTRY),
                    ("example/matrixone", CALLER[1], ENTRY), (*CALLER[:2], ENTRY+"x")]:
            with self.assertRaises(ValueError):
                route(ctx, self.event, self.pr, 204, self.verify_fixture)

    def test_only_main_is_enabled_without_rollout_opt_in(self):
        for base, expected in (("main", "cache"), ("4.2-dev", "legacy"),
                               ("4.1-dev", "legacy"), ("4.2-dev-other", "legacy"),
                               ("v4.2.8-hotfix", "legacy"), ("3.0-dev", "legacy")):
            with self.subTest(base=base):
                self.event["pull_request"]["base"]["ref"] = self.pr["base"]["ref"] = base
                self.assertEqual(route(CALLER, self.event, self.pr, 204, self.verify_fixture)["route"], expected)
        self.event["pull_request"]["base"]["ref"] = self.pr["base"]["ref"] = "4.2-dev"
        self.assertEqual(route(CALLER, self.event, self.pr, 404, self.verify_fixture)["route"], "legacy")
        self.event["pull_request"]["base"]["ref"] = self.pr["base"]["ref"] = "main"
        for labels in ([], [{"name": "kind/refactor"}]):
            self.pr["labels"] = labels
            self.assertEqual(route(CALLER, self.event, self.pr, 204, self.verify_fixture)["route"], "cache")
        self.pr["head"]["repo"]["archived"] = True
        self.assertEqual(route(CALLER, self.event, self.pr, 204, self.verify_fixture)["route"], "legacy")
        self.pr["head"]["repo"]["archived"] = False
        self.pr["base"]["ref"] = "4.2-dev"
        with self.assertRaisesRegex(ValueError, "stale or invalid PR identity"):
            route(CALLER, self.event, self.pr, 204, self.verify_fixture)

    def test_release_requires_opt_in_membership_and_exact_fixture(self):
        self.event["pull_request"]["base"]["ref"] = self.pr["base"]["ref"] = RELEASE_BASE
        self.pr["draft"] = self.event["pull_request"]["draft"] = True
        self.pr["labels"] = self.event["pull_request"]["labels"] = []
        for caller in (RELEASE_CALLER, CALLER):
            for enabled, member, valid, expected in (
                    (False, 204, True, "legacy"), (True, 204, True, "cache"),
                    (True, 204, False, "legacy"), (True, 302, True, "legacy"),
                    (True, 404, True, "legacy")):
                with self.subTest(caller=caller, enabled=enabled, member=member, valid=valid):
                    fixture = mock.Mock(return_value=valid)
                    result = route(caller, self.event, self.pr, member, fixture, enable_4_2_dev=enabled)
                    self.assertEqual(result["route"], expected)
                    if enabled and member == 204:
                        fixture.assert_called_once_with("example/matrixone", "a"*40)
                    else:
                        fixture.assert_not_called()
        self.pr["head"]["sha"] = "b"*40
        with self.assertRaisesRegex(ValueError, "stale or invalid PR identity"):
            route(RELEASE_CALLER, self.event, self.pr, 204, self.verify_fixture, enable_4_2_dev=True)
        self.pr["head"]["sha"] = "a"*40
        self.event["pull_request"]["base"]["ref"] = self.pr["base"]["ref"] = "4.1-dev"
        with self.assertRaisesRegex(ValueError, "unexpected base"):
            route(RELEASE_CALLER, self.event, self.pr, 204, self.verify_fixture, enable_4_2_dev=True)
        self.assertEqual(route(CALLER, self.event, self.pr, 204, self.verify_fixture,
                               enable_4_2_dev=True)["route"], "legacy")

    def test_release_fixture_blobs_are_not_approved_for_main(self):
        # Snapshot from the pinned MatrixOne tree, independently checked by CI.
        snapshot = json.loads((ROOT / "scripts/testdata/coverage_4_2_fixture.json").read_text())
        release = {name: {sha} for name, sha in snapshot["files"].items()}
        self.assertEqual(RELEASE_S3_FIXTURE_BLOBS, release)
        cases = [(release, RELEASE_BASE, True), (release, "main", False),
                 (S3_FIXTURE_BLOBS, RELEASE_BASE, False)]
        for name in release:
            missing = release.copy()
            del missing[name]
            cases.append((missing, RELEASE_BASE, False))
            cases.append(({**release, name: {"b"*40}}, RELEASE_BASE, False))
        for blobs, base, expected in cases:
            with self.subTest(base=base, expected=expected), \
                 mock.patch("scripts.coverage_pr_entry.build_opener") as opener:
                files = [{"type": "file", "name": name, "sha": sorted(shas)[0]} for name, shas in blobs.items()]
                response = opener.return_value.open.return_value.__enter__.return_value
                response.getheader.return_value = None
                response.read.return_value = json.dumps(files).encode()
                self.assertEqual(has_s3_fixture(PROJECT, snapshot["commit"], "fixture-only", base=base), expected)
                request = opener.return_value.open.call_args.args[0]
                self.assertTrue(request.full_url.endswith("?ref=" + snapshot["commit"]))

    def test_drafts_use_the_same_routing_and_identity_checks(self):
        self.pr["draft"] = self.event["pull_request"]["draft"] = True
        for base, member, expected in (("main", 204, "cache"), ("4.2-dev", 204, "legacy"),
                                       ("main", 404, "legacy"), ("4.2-dev", 302, "legacy"),
                                       ("4.1-dev", 204, "legacy")):
            for action in ("opened", "synchronize"):
                for labels in ([], [{"name": "kind/test-ci"}]):
                    with self.subTest(base=base, member=member, action=action, labels=labels):
                        self.event["action"] = action
                        self.event["pull_request"]["base"]["ref"] = self.pr["base"]["ref"] = base
                        self.pr["labels"] = labels
                        self.assertEqual(route(CALLER, self.event, self.pr, member, self.verify_fixture)["route"], expected)
        self.pr["base"]["ref"] = self.event["pull_request"]["base"]["ref"] = "main"
        self.pr["head"]["repo"]["archived"] = True
        self.assertEqual(route(CALLER, self.event, self.pr, 204, self.verify_fixture)["route"], "legacy")
        self.pr["head"]["repo"]["archived"] = False
        self.pr["head"]["sha"] = "b"*40
        with self.assertRaisesRegex(ValueError, "stale or invalid PR identity"):
            route(CALLER, self.event, self.pr, 204, self.verify_fixture)

    def test_unlabelled_main_head_requires_reviewed_s3_fixture(self):
        self.pr["labels"] = self.event["pull_request"]["labels"] = []
        files = [{"type": "file", "name": name, "sha": sorted(shas)[0]}
                 for name, shas in S3_FIXTURE_BLOBS.items()]
        verify = lambda source, sha: has_s3_fixture(source, sha, "fixture-only")
        for listing, expected in ((files[1:], "legacy"), (files, "cache"),
                                  ([dict(files[0], sha="b"*40), *files[1:]], "legacy")):
            with self.subTest(expected=expected), mock.patch("scripts.coverage_pr_entry.build_opener") as opener:
                response = opener.return_value.open.return_value.__enter__.return_value
                response.getheader.return_value = None
                response.read.return_value = json.dumps(listing).encode()
                self.assertEqual(route(CALLER, self.event, self.pr, 204, verify)["route"], expected)
                request = opener.return_value.open.call_args.args[0]
                self.assertEqual(request.full_url,
                                 "https://api.github.com/repos/example/matrixone/contents/pkg/fileservice?ref=" + "a"*40)
        with mock.patch("scripts.coverage_pr_entry.build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError("https://api.github.com", 404, "missing", {}, None)
            self.assertEqual(route(CALLER, self.event, self.pr, 204, verify)["route"], "legacy")

    def test_fixture_transport_errors_keep_legacy_route(self):
        verify = lambda source, sha: has_s3_fixture(source, sha, "fixture-only")
        for error in (RemoteDisconnected("peer closed the connection"), ConnectionResetError(),
                      IncompleteRead(b"[", 10)):
            with self.subTest(error=type(error).__name__), \
                 mock.patch("scripts.coverage_pr_entry.build_opener") as opener:
                open_request = opener.return_value.open
                if isinstance(error, IncompleteRead):
                    response = open_request.return_value.__enter__.return_value
                    response.getheader.return_value = None
                    response.read.side_effect = error
                else:
                    open_request.side_effect = error
                self.assertEqual(route(CALLER, self.event, self.pr, 204, verify),
                                 {"route": "legacy", "allowed": "false"})

    def test_fixture_response_shorter_than_content_length_keeps_legacy_route(self):
        files = [{"type": "file", "name": name, "sha": sorted(shas)[0]}
                 for name, shas in S3_FIXTURE_BLOBS.items()]
        raw = json.dumps(files).encode()
        with mock.patch("scripts.coverage_pr_entry.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = raw
            response.getheader.return_value = str(len(raw) + 10)
            verify = lambda source, sha: has_s3_fixture(source, sha, "fixture-only")
            self.assertEqual(route(CALLER, self.event, self.pr, 204, verify),
                             {"route": "legacy", "allowed": "false"})

    def test_pr_number_does_not_pin_either_group(self):
        for i in range(1, 9):
            self.pr["number"] = self.event["number"] = self.event["pull_request"]["number"] = i
            self.assertEqual(route(CALLER, self.event, self.pr, 204, self.verify_fixture), {
                "route":"cache", "allowed":"true", "head_sha":"a"*40, "head_repository":"example/matrixone"})
        wf = (ROOT/".github/workflows/coverage-ut.yaml").read_text()
        self.assertIn("(steps.placement.outcome == 'success' && steps.placement.outputs.runner_labels) || '[\"\",\"\"]'", wf)
        self.assertIn("runner_label: ${{ fromJSON(needs.check_coverage_eligibility.outputs.runner_labels)[matrix.group] }}", wf)
        self.assertIn("uses: ./.github/workflows/coverage-queue-handoff.yaml", wf)
        self.assertNotIn("uses: ./.github/workflows/coverage-worker.yaml", wf)
        worker = (ROOT/".github/workflows/coverage-worker.yaml").read_text()
        self.assertLess(worker.index("scripts.coverage_standby admit"), worker.index("Checkout MatrixOne source"))

    def test_optional_preflight_cannot_start_tools_after_its_budget(self):
        workflow = (ROOT / ".github/workflows/coverage-ut.yaml").read_text()
        step = workflow.split("      - id: placement\n", 1)[1].split("\n  #", 1)[0]
        command = textwrap.dedent(step.split("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            probe = root / "entry/scripts/coverage_preflight_placement.sh"
            probe.parent.mkdir(parents=True)
            probe.write_text("touch started\n")
            for started_at, expected in (("$(date +%s)", True), ("$(($(date +%s) - 250))", False)):
                with self.subTest(started_at=started_at):
                    subprocess.run(["bash", "-ec", f"COVERAGE_PREFLIGHT_STARTED={started_at}\n{command}"], cwd=root, check=True)
                    self.assertEqual((root / "started").exists(), expected)
                    (root / "started").unlink(missing_ok=True)

    def test_actual_placement_guard(self):
        wf = (ROOT/".github/workflows/coverage-worker.yaml").read_text()
        block = wf.split("    - id: reader\n",1)[1].split("\n    - ",1)[0]
        script = textwrap.dedent(block.split("      run: |\n",1)[1])
        shared = "cs-node-cache-7c14g"
        for site, n, actual, expected, pool, label, ok in (
                ("mty",0,0,0,"mty",shared,True), ("ruh",2,2,2,"ruh","cs-ruh-nc-n2-pr-v1",True),
                ("mnl2",1,1,1,"mnl2",shared,True), ("jed",0,0,0,"jed","cs-jed-nc-n0-pr-v1",True),
                ("ruh",2,2,2,"ruh","cs-jed-nc-n0-pr-v1",False),
                ("mty",2,2,2,"mty",shared,False), ("jed",0,0,0,"ruh",shared,False),
                ("jed",0,1,1,"jed",shared,False), ("jed",0,0,1,"jed",shared,False),
                ("other",1,1,1,"other",shared,False)):
            with self.subTest(site=site, n=n, actual=actual, expected=expected, pool=pool), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)/"output"
                env = dict(PATH=os.environ["PATH"], ACTUAL_RUNNER=f"cs-{pool}-nc-n{n}-pr-v1-abc-runner-def",
                           CS_CACHE_ENV=site, CS_CACHE_NODE=f"mo-standard-{actual}",
                           CS_CACHE_EXPECTED_NODE=f"mo-standard-{expected}", GITHUB_OUTPUT=str(out),
                           REQUESTED_POOL=label)
                self.assertEqual(subprocess.run(["bash","-c",script],env=env).returncode == 0, ok)
                self.assertEqual(out.read_text() if out.exists() else "", f"site={site}\n" if ok else "")

    def test_shanghai_runner_requires_isolation_before_checkout(self):
        worker = (ROOT/".github/workflows/coverage-worker.yaml").read_text()
        guard = worker.split("    - id: reader\n", 1)[1].split("\n    - ", 1)[0]
        script = textwrap.dedent(guard.split("      run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            output = directory / "output"
            # The CI validation pod may itself mount a service-account token.
            # Exercise the workflow's real predicates against isolated paths.
            mounts = ("/var/run/secrets/kubernetes.io/serviceaccount/token",
                      "/var/run/docker.sock", "/run/containerd/containerd.sock")
            for mount in mounts:
                self.assertIn(mount, script)
                script = script.replace(mount, str(directory / Path(mount).name))
            for command, contents in {
                "uname": 'echo "$TEST_ARCH"',
                "id": 'echo "$TEST_UID"',
                "df": 'echo "filesystem 0 0 $TEST_FREE_KB"',
                "sudo": 'exit "$TEST_SUDO_EXIT"',
            }.items():
                executable = directory / command
                executable.write_text("#!/bin/bash\n" + contents + "\n")
                executable.chmod(0o755)
            base_env = {
                "PATH": f"{directory}:{os.environ['PATH']}",
                "GITHUB_OUTPUT": str(output),
                "GITHUB_WORKSPACE": str(directory),
                "ACTUAL_RUNNER": "amd64-mo-shanghai-ut-safe-abc-runner-def",
                "REQUESTED_POOL": "amd64-mo-shanghai-ut-safe",
                "TEST_ARCH": "x86_64", "TEST_UID": "1001",
                "TEST_FREE_KB": "62914560", "TEST_SUDO_EXIT": "1",
            }
            for label, extra, allowed in (
                    ("isolated", {}, True),
                    ("CS queue", {"REQUESTED_POOL": "cs-node-cache-7c14g"}, False),
                    ("different Shanghai pool", {"ACTUAL_RUNNER": "amd64-mo-shanghai-8c16g-abc-runner-def"}, False),
                    ("root", {"TEST_UID": "0"}, False),
                    ("wrong architecture", {"TEST_ARCH": "aarch64"}, False),
                    ("sudo access", {"TEST_SUDO_EXIT": "0"}, False),
                    ("small workspace", {"TEST_FREE_KB": "62914559"}, False)):
                with self.subTest(label=label):
                    output.write_text("")
                    result = subprocess.run(["bash", "-c", script], env={**base_env, **extra},
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, allowed, result.stdout + result.stderr)
                    self.assertEqual(output.read_text(), "site=shanghai\n" if allowed else "")
            for mount in mounts:
                with self.subTest(mount=mount):
                    output.write_text("")
                    path = directory / Path(mount).name
                    # A dangling socket link still indicates an unexpected mount.
                    if path.name == "token":
                        path.touch()
                    else:
                        path.symlink_to(directory / "unavailable")
                    result = subprocess.run(["bash", "-c", script], env=base_env, capture_output=True, text=True)
                    path.unlink()
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Coverage runner exposes", result.stdout)
                    self.assertEqual(output.read_text(), "")
        self.assertLess(worker.index("Verify assigned runner before checkout"),
                        worker.index("Checkout MatrixOne source"))

    def test_gate_exports_and_allowlisted_receipt(self):
        checks = [{"credential_role": "actions_read", "http_status": 204}]
        client = SimpleNamespace(read=lambda path, token: (200, self.pr), membership=lambda *args: (204, checks),
                                 c=SimpleNamespace(atomic_json=lambda path, obj: path.write_text(json.dumps(obj))))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"event").write_text(json.dumps(self.event))
            env = dict(zip(("GITHUB_REPOSITORY", "GITHUB_EVENT_NAME", "GITHUB_WORKFLOW_REF"), CALLER))
            env.update(GITHUB_EVENT_PATH=str(root/"event"), GITHUB_OUTPUT=str(root/"outputs"), RUNNER_TEMP=tmp,
                       CS_PR_METADATA_TOKEN="fixture-only", CS_CACHE_READ_TOKEN="fixture-only")
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.dict(sys.modules, node_cache_real_pr_gate=client), \
                 mock.patch("scripts.coverage_pr_entry.has_s3_fixture", self.verify_fixture):
                main()
            self.verify_fixture.assert_called_once_with("example/matrixone", "a"*40, "fixture-only")
            self.assertIn("route=cache\n", (root/"outputs").read_text())
            raw = (root/"real-pr-authorization.json").read_text()
            self.assertNotIn("fixture-only", raw)
            receipt = json.loads(raw)
            self.assertEqual(receipt["schema"], 2)
            self.assertEqual(receipt["head_sha"], self.pr["head"]["sha"])
            self.assertEqual(receipt["base_ref"], self.pr["base"]["ref"])
            self.assertEqual(receipt["membership_checks"], checks)

    def test_group_retry_uses_verified_head_and_rechecks_live_authorization(self):
        workflows = ROOT / ".github/workflows"
        caller = (workflows / "coverage-ut.yaml").read_text()
        selector = (workflows / "coverage-queue-handoff.yaml").read_text()
        self.assertIn("source: ${{ needs.check_coverage_eligibility.outputs.head_repository }}", caller)
        self.assertIn("head: ${{ needs.check_coverage_eligibility.outputs.head_sha }}", caller)
        self.assertIn("COVERAGE_ADMITTED_SOURCE: ${{ inputs.source }}", selector)
        self.assertIn("COVERAGE_ADMITTED_HEAD: ${{ inputs.head }}", selector)
        marker = "name: Verify retry eligibility and pinned source"
        check = selector.split(marker, 1)[1]
        gate = check.split("      run: ", 1)[1].splitlines()[0]
        self.assertLess(selector.index(marker), selector.index("scripts.coverage_standby choose"))
        source = self.pr["head"]["repo"]["full_name"]
        head = self.pr["head"]["sha"]
        for label, attempt, admitted_source, admitted_head, member, stale, allowed in (
                ("same verified head", "2", source, head, 204, False, True),
                ("different verified head", "2", source, "b"*40, 204, False, False),
                ("different verified source", "2", "another/matrixone", head, 204, False, False),
                ("missing verified source", "2", "", head, 204, False, False),
                ("unverified membership", "2", source, head, 404, False, False),
                ("first attempt", "1", source, head, 204, False, False),
                ("stale event", "2", source, head, 204, True, False)):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "event").write_text(json.dumps(self.event))
                live = copy.deepcopy(self.pr)
                if stale:
                    live["head"]["sha"] = "c"*40
                client = SimpleNamespace(
                    read=mock.Mock(return_value=(200, live)),
                    membership=mock.Mock(return_value=(member, [])),
                    c=SimpleNamespace(atomic_json=lambda path, obj: path.write_text(json.dumps(obj))),
                )
                env = dict(zip(("GITHUB_REPOSITORY", "GITHUB_EVENT_NAME", "GITHUB_WORKFLOW_REF"), CALLER))
                env.update(GITHUB_EVENT_PATH=str(root / "event"), GITHUB_OUTPUT=str(root / "outputs"),
                           RUNNER_TEMP=tmp, GITHUB_RUN_ATTEMPT=attempt, CS_PR_METADATA_TOKEN="fixture-only",
                           CS_CACHE_READ_TOKEN="fixture-only", COVERAGE_ADMITTED_SOURCE=admitted_source,
                           COVERAGE_ADMITTED_HEAD=admitted_head)
                with mock.patch.dict(os.environ, env, clear=True), \
                     mock.patch.dict(sys.modules, node_cache_real_pr_gate=client), \
                     mock.patch("scripts.coverage_pr_entry.has_s3_fixture", return_value=False) as lookup:
                    if stale:
                        with self.assertRaisesRegex(ValueError, "stale or invalid PR identity"):
                            main()
                    else:
                        main()
                    lookup.assert_not_called()
                client.read.assert_called_once()
                client.membership.assert_called_once()
                self.assertEqual((root / "real-pr-authorization.json").exists(), allowed)
                if stale:
                    self.assertFalse((root / "outputs").exists())
                    continue
                outputs = dict(line.split("=", 1) for line in (root / "outputs").read_text().splitlines())
                gate_env = dict(os.environ, ALLOWED=outputs["allowed"], LIVE_HEAD=outputs.get("head_sha", ""),
                                LIVE_SOURCE=outputs.get("head_repository", ""), HEAD=admitted_head,
                                SOURCE=admitted_source)
                self.assertEqual(subprocess.run(["bash", "-c", gate], env=gate_env).returncode,
                                 0 if allowed else 1)

    def test_release_opt_in_reaches_the_selector_and_retry(self):
        workflows = ROOT / ".github/workflows"
        caller = (workflows / "coverage-ut.yaml").read_text()
        selector = (workflows / "coverage-queue-handoff.yaml").read_text()
        self.assertIn("COVERAGE_ENABLE_4_2_DEV: ${{ inputs.enable_4_2_dev }}", caller)
        self.assertIn("enable_4_2_dev: ${{ inputs.enable_4_2_dev }}", caller)
        self.assertIn("COVERAGE_ENABLE_4_2_DEV: ${{ inputs.enable_4_2_dev }}", selector)
        self.assertIn(RELEASE_ENTRY, selector)
        self.assertIn("inputs.enable_4_2_dev && github.event.pull_request.base.ref == '4.2-dev'", selector)

    def test_release_retry_checks_fixture_again_and_emits_exact_base(self):
        self.event["pull_request"]["base"]["ref"] = self.pr["base"]["ref"] = RELEASE_BASE
        client = SimpleNamespace(
            read=lambda *_: (200, self.pr), membership=lambda *_: (204, []),
            c=SimpleNamespace(atomic_json=lambda path, obj: path.write_text(json.dumps(obj))),
        )
        for enabled, verified, admitted_head, expected in (
                ("true", True, "a"*40, "cache"), ("true", False, "a"*40, "legacy"),
                ("true", True, "b"*40, "legacy"), ("false", True, "a"*40, "legacy")):
            with self.subTest(enabled=enabled, verified=verified, admitted_head=admitted_head), \
                 tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "event").write_text(json.dumps(self.event))
                env = dict(zip(("GITHUB_REPOSITORY", "GITHUB_EVENT_NAME", "GITHUB_WORKFLOW_REF"), RELEASE_CALLER))
                env.update(GITHUB_EVENT_PATH=str(root / "event"), GITHUB_OUTPUT=str(root / "outputs"),
                           RUNNER_TEMP=tmp, GITHUB_RUN_ATTEMPT="2", CS_PR_METADATA_TOKEN="fixture-only",
                           CS_CACHE_READ_TOKEN="fixture-only", COVERAGE_ENABLE_4_2_DEV=enabled,
                           COVERAGE_ADMITTED_SOURCE="example/matrixone", COVERAGE_ADMITTED_HEAD=admitted_head)
                with mock.patch.dict(os.environ, env, clear=True), \
                     mock.patch.dict(sys.modules, node_cache_real_pr_gate=client), \
                     mock.patch("scripts.coverage_pr_entry.has_s3_fixture", return_value=verified) as fixture:
                    main()
                if enabled == "true" and admitted_head == "a"*40:
                    fixture.assert_called_once_with("example/matrixone", "a"*40, "fixture-only", base=RELEASE_BASE)
                else:
                    fixture.assert_not_called()
                self.assertIn(f"route={expected}\n", (root / "outputs").read_text())
                receipt = root / "real-pr-authorization.json"
                if expected == "cache":
                    proof = json.loads(receipt.read_text())
                    self.assertEqual((proof["schema"], proof["base_ref"], proof["head_sha"]),
                                     (2, RELEASE_BASE, "a"*40))
                else:
                    self.assertFalse(receipt.exists())

    def test_cs_go_selection_uses_the_reviewed_cache_only_for_matching_source(self):
        worker = (ROOT/".github/workflows/coverage-worker.yaml").read_text()
        check = "    - name: Check the restored Go version against go.mod\n"
        setup = "    - name: Set up the Go version declared by the source\n"
        export = "    - name: Export the selected Go root for the build and cache\n"
        gate = "if: steps.reader.outputs.site != 'shanghai' && steps.go_toolchain.outputs.matches != 'true'"
        comparison = worker.split(check, 1)[1].split(setup, 1)[0]
        installer = worker.split(setup, 1)[1].split(export, 1)[0]
        exporter = worker.split(export, 1)[1].split("    - ", 1)[0]
        self.assertIn(gate, installer)
        self.assertIn("go-version-file: go.mod", installer)
        self.assertIn("GOROOT: ''", installer)
        self.assertIn(gate, exporter)
        self.assertLess(worker.index(export), worker.index("    - id: node_cache\n"))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            go = root/"go"
            go.write_text(
                "#!/bin/bash\nset -eu\n"
                "test \"$GOTOOLCHAIN\" = local\n"
                "case \"$2\" in\n"
                "  GOVERSION) echo go1.27.1 ;;\n"
                "  GOROOT) test -z \"${GOROOT+x}\"; echo /official/go ;;\n"
                "  *) exit 1 ;;\n"
                "esac\n"
            )
            go.chmod(0o755)
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}",
                       GITHUB_OUTPUT=str(root/"outputs"), GITHUB_ENV=str(root/"env"), GOROOT="/pvc/go")
            for version, expected in (("1.27.1", "matches=true\n"), ("1.26.4", "")):
                with self.subTest(version=version):
                    (root/"go.mod").write_text(f"module example.com/test\n\ngo {version}\n")
                    (root/"outputs").write_text("")
                    subprocess.run(["bash", "-c", textwrap.dedent(comparison.split("run: |\n", 1)[1])],
                                   cwd=root, env=env, check=True)
                    self.assertEqual((root/"outputs").read_text(), expected)
            subprocess.run(["bash", "-c", textwrap.dedent(exporter.split("run: |\n", 1)[1])],
                           cwd=root, env=env, check=True)
            self.assertEqual((root/"env").read_text(), "GOROOT=/official/go\n")

    def test_native_scheduling_preserves_the_measured_test_suite(self):
        worker = (ROOT/".github/workflows/coverage-worker.yaml").read_text()
        # The command, package scope, negative storage checks, execution
        # budgets and profile compaction are shared by both sites.
        measured = worker.split('        phase_start discover_packages\n', 1)[1].split('    - name: Print failed coverage UT packages and tests\n', 1)[0]
        self.assertEqual(hashlib.sha256(('        phase_start discover_packages\n' + measured).encode()).hexdigest(),
                         "246b1f9fdc0a690de3afe511b62c90e24b2d2f6c3040faac2e083505b9232ea4")
        caller = (ROOT/".github/workflows/coverage-ut.yaml").read_text()
        for output in ("coverage_ready:", "coverage_status:", "bvt_generation:"):
            self.assertIn(output, caller.split("jobs:\n", 1)[0])
        self.assertIn("python3 scripts/coverage_two_groups_merge.py", caller)

    def test_fallback_keeps_the_legacy_body_with_updated_runner_and_storage_policy(self):
        s = (ROOT/".github/workflows/coverage-ut-pre-cutover.yaml").read_text()
        checkout = "repository: matrixorigin/CI\n          ref: "+LEGACY_HELPER_SHA
        self.assertEqual(s.count(checkout), 1)
        runner = ("    # Keep both routes for main and 4.2-dev on the shared CS and Shanghai pools.\n"
                  "    runs-on: ${{ (github.base_ref == 'main' || github.base_ref == '4.2-dev') && "
                  "'amd64-mo-shanghai-ut-safe' || 'amd64-mo-guangzhou-2xlarge16' }}")
        original_runner = ("    # Preserve the Guangzhou network path and capacity used by main's\n"
                           "    # external Aliyun/QCloud coverage UT. This is intentionally larger than\n"
                           "    # the UT-only minimum while we validate the external-storage timeout fix.\n"
                           "    runs-on: amd64-mo-guangzhou-2xlarge16")
        self.assertEqual(s.count(runner), 1)
        b = s.replace(checkout, "repository: ${{ job.workflow_repository }}\n          ref: ${{ job.workflow_sha }}").replace(
            runner, original_runner).encode()
        self.assertEqual(hashlib.sha1(b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest(),
                         "5432058725db3ffb471a798dd7c2f19ef343390f")
