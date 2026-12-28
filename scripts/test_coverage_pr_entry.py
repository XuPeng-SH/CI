"""Coverage admission, worker placement and coverage profile contracts."""
import copy
import hashlib
from http.client import IncompleteRead, RemoteDisconnected
import json
import os
import re
import subprocess
import textwrap
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from scripts.coverage_pr_entry import (
    APPROVAL_ENTRY, ENTRY, PROJECT, RELEASE_BASE, RELEASE_ENTRY, RELEASE_FIXTURES,
    main, matches_target_fixture, route,
)
from scripts.test_cs_s3_coverage import step_script

ROOT = Path(__file__).resolve().parents[1]
CALLER = (PROJECT, "pull_request_target", ENTRY)
APPROVAL_CALLER = (PROJECT, "pull_request_target", APPROVAL_ENTRY)
RELEASE_CALLER = (PROJECT, "pull_request_target", RELEASE_ENTRY)


def storage_files():
    paths = ("cs_s3_fixture_test", "object_storage_arguments_test", "object_storage_test", "s3_fs_test")
    return {name: {"mode": 0o100644, "oid": f"{i:040x}"} for i, name in enumerate(paths, 1)}


def github_response(payload):
    raw = json.dumps(payload).encode()
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = raw
    response.getheader.return_value = str(len(raw))
    return response



# MatrixOne after matrixone#34495 builds no libmo; both coverage sites link it
# only when the checked-out generation has it. The snapshots below normalize
# that intentional change back to the unconditional -lmo they were taken with.
LIBMO_REQUIRED = '{indent}cgo_ldflags="-L${{GITHUB_WORKSPACE}}/cgo -lmo -Wl,-rpath,${{GITHUB_WORKSPACE}}/cgo '
LIBMO_OPTIONAL = (
    '{indent}# libmo only in MatrixOne generations that still build it.\n'
    '{indent}libmo_ldflags=$( [ -f "${{GITHUB_WORKSPACE}}/cgo/libmo.so" ] && '
    'echo "-L${{GITHUB_WORKSPACE}}/cgo -lmo -Wl,-rpath,${{GITHUB_WORKSPACE}}/cgo" || true )\n'
    '{indent}cgo_ldflags="${{libmo_ldflags}} '
)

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

    def test_admitted_revisions_use_the_original_coverage_pools(self):
        head = self.pr["head"]["sha"]
        for kind, status, expected in (("writer", 204, "cache"), ("writer", 302, "legacy"),
                                       ("writer", 404, "legacy"), ("external", 204, "legacy"),
                                       ("external", 404, "legacy")):
            with self.subTest(kind=kind, status=status):
                result = route(CALLER, self.event, self.pr, status, self.verify_fixture,
                               admission=f"{kind}:{head}")
                self.assertEqual(result["route"], expected)
                self.assertEqual(result.get("approved_head"), head if expected == "legacy" else None)
        self.verify_fixture.assert_called_once()

    def test_only_the_protected_relay_can_wake_an_approved_head(self):
        head = self.pr["head"]["sha"]
        wake = dict(self.event, action="labeled", label={"name": "ci:run-approved"},
                    sender={"id": 37929162, "type": "Bot", "login": "mergify[bot]"})
        def check(event=wake, admission="external:" + head, caller=APPROVAL_CALLER):
            return route(caller, event, self.pr, 404, self.verify_fixture, admission=admission)

        self.assertEqual(check(), {"route": "legacy", "allowed": "false", "approved_head": head})
        for change in (dict(caller=CALLER), dict(admission=""), dict(admission="writer:" + head),
                       dict(caller=(*CALLER[:2], APPROVAL_ENTRY+"x")),
                       dict(caller=(PROJECT, "workflow_dispatch", APPROVAL_ENTRY)),
                       dict(event=self.event), dict(event=self.event, admission=""),
                       dict(admission="external:" + "c"*40), dict(caller=RELEASE_CALLER),
                       dict(event=dict(wake, label={"name": "safe-to-test"})),
                       dict(event=dict(wake, sender={"type": "User", "id": 7})),
                       dict(event=dict(wake, action="opened"))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check(**change)
        self.pr["head"]["sha"] = "c"*40
        with self.assertRaises(ValueError):
            check()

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

    def test_compares_storage_tests_with_the_protected_merge_base(self):
        files = storage_files()
        revision = dict(files["object_storage_arguments_test"], oid="f"*40)
        updated = dict(files, object_storage_arguments_test=revision)
        missing = dict(files, s3_fs_test=None)
        symlink = dict(files, s3_fs_test=dict(files["s3_fs_test"], mode=0o120000))
        executable = dict(files, s3_fs_test=dict(files["s3_fs_test"], mode=0o100755))
        cases = [
            ("main", files, files, "cache"),
            (RELEASE_BASE, updated, updated, "cache"),
            (RELEASE_BASE, updated, files, "legacy"),
            ("main", files, missing, "legacy"),
            ("main", missing, missing, "legacy"),
            ("main", files, symlink, "legacy"),
            ("main", symlink, symlink, "legacy"),
            ("main", files, executable, "cache"),
        ]
        for name in files:
            cases.append(("main", files, {**files, name: revision}, "legacy"))

        for base, target, head, expected in cases:
            with self.subTest(base=base, head=head, expected=expected), \
                 mock.patch("scripts.coverage_pr_entry.build_opener") as opener:
                self.event["pull_request"]["base"]["ref"] = self.pr["base"]["ref"] = base
                fixtures = {name: {"mode": 0o100644, "oid": "e"*40} for name in RELEASE_FIXTURES}
                data = {"target": {"object": target}, "source": {"object": head}}
                if base == RELEASE_BASE:
                    data["source"] = {"object": dict(head, **fixtures)}
                    data["current"] = {"object": fixtures}
                payload = {"data": data}
                comparison = {"base_commit": {"sha": "c"*40}, "merge_base_commit": {"sha": "b"*40}}
                opener.return_value.open.side_effect = [github_response(comparison), github_response(payload)]
                verify = lambda source, sha: matches_target_fixture(source, sha, base, "fixture-only")
                result = route(CALLER, self.event, self.pr, 204, verify, enable_4_2_dev=True)
                self.assertEqual(result["route"], expected)
                compare, fixture = [call.args[0] for call in opener.return_value.open.call_args_list]
                self.assertEqual(compare.full_url,
                                 f"https://api.github.com/repos/{PROJECT}/compare/{base}...{'a'*40}?page=2&per_page=1")
                self.assertEqual(json.loads(fixture.data)["variables"],
                                 {"ancestor": "b"*40, "base": ("c" if base == RELEASE_BASE else "b")*40,
                                  "owner": "example", "name": "matrixone", "head": "a"*40,
                                  "release": base == RELEASE_BASE})

    def test_release_stale_admission_fixtures_use_single_slot_route(self):
        self.event["pull_request"]["base"]["ref"] = self.pr["base"]["ref"] = RELEASE_BASE
        files = storage_files()
        valid = {"mode": 0o100644, "oid": "e"*40}
        fixtures = {name: valid for name in RELEASE_FIXTURES}
        cases = (
            (valid, valid, "cache"),
            (valid, {"mode": 0o100644, "oid": "f"*40}, "legacy"),
            (valid, {"mode": 0o120000, "oid": "e"*40}, "legacy"),
            (valid, None, "legacy"),
            (None, valid, "legacy"),
            ({"mode": 0o120000, "oid": "e"*40}, valid, "legacy"),
            ({"mode": 0o100644, "oid": "invalid"}, valid, "legacy"),
        )
        for name in RELEASE_FIXTURES:
            for current, head, expected in cases:
                with self.subTest(name=name, current=current, head=head), \
                     mock.patch("scripts.coverage_pr_entry.build_opener") as opener:
                    comparison = {"base_commit": {"sha": "c"*40}, "merge_base_commit": {"sha": "b"*40}}
                    payload = {"data": {"target": {"object": files},
                                        "source": {"object": {**files, **fixtures, name: head}},
                                        "current": {"object": {**fixtures, name: current}}}}
                    opener.return_value.open.side_effect = [github_response(comparison), github_response(payload)]
                    verify = lambda source, sha: matches_target_fixture(source, sha, RELEASE_BASE, "fixture-only")
                    result = route(RELEASE_CALLER, self.event, self.pr, 204, verify, enable_4_2_dev=True)
                    self.assertEqual(result["route"], expected)

    def test_release_missing_current_base_uses_single_slot_route(self):
        self.event["pull_request"]["base"]["ref"] = self.pr["base"]["ref"] = RELEASE_BASE
        for current in (None, {}, {"sha": "invalid"}):
            with self.subTest(current=current), mock.patch("scripts.coverage_pr_entry.build_opener") as opener:
                comparison = {"base_commit": current, "merge_base_commit": {"sha": "b"*40}}
                opener.return_value.open.return_value = github_response(comparison)
                verify = lambda source, sha: matches_target_fixture(source, sha, RELEASE_BASE, "fixture-only")
                result = route(RELEASE_CALLER, self.event, self.pr, 204, verify, enable_4_2_dev=True)
                self.assertEqual(result["route"], "legacy")

    def test_fixture_transport_errors_keep_legacy_route(self):
        verify = lambda source, sha: matches_target_fixture(source, sha, "main", "fixture-only")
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

    def test_incomplete_github_response_keeps_legacy_route(self):
        files = storage_files()
        data = {key: {"object": files} for key in ("target", "source")}
        comparison = {"merge_base_commit": {"sha": "b"*40}}
        for ancestor, payload, incomplete in (
                ({"merge_base_commit": None}, {}, False),
                (comparison, {"data": data}, True),
                (comparison, {"data": data, "errors": [{}]}, False),
                (comparison, {"data": {"target": {"object": files}, "source": None}}, False)):
            with self.subTest(ancestor=ancestor, incomplete=incomplete, payload=payload), \
                 mock.patch("scripts.coverage_pr_entry.build_opener") as opener:
                fixture = github_response(payload)
                if incomplete:
                    fixture.getheader.return_value = str(len(fixture.read.return_value) + 1)
                opener.return_value.open.side_effect = [github_response(ancestor), fixture]
                self.assertFalse(matches_target_fixture("example/matrixone", "a"*40, "main", "fixture-only"))

    def test_coverage_command_passes_admission_to_the_driver(self):
        keys = ("MO_TEST_CLUSTER_ADMISSION_POOL_SIZE", "MO_TEST_CLUSTER_ADMISSION_SLOTS")
        for name, driver, slots in (
            ("coverage-worker.yaml", "run_measured_coverage_packages.py", "1"),
            ("coverage-worker.yaml", "run_measured_coverage_packages.py", "2"),
            ("coverage-ut-pre-cutover.yaml", "run_coverage_ut_phases.sh", "1"),
        ):
            workflow = (ROOT / ".github" / "workflows" / name).read_text()
            header = workflow.split("- id: coverage_ut\n", 1)[1].split("run: |\n", 1)[0]
            values = {}
            for key in keys:
                if key == keys[1] and name == "coverage-worker.yaml":
                    self.assertIn("MO_TEST_CLUSTER_ADMISSION_SLOTS: ${{ steps.admission.outputs.release_admission_slots || '1' }}", header)
                    values[key] = slots
                    continue
                match = re.search(rf"(?m)^[ \t]+{key}:[ \t]*['\"]([^'\"]+)['\"][ \t]*$", header)
                self.assertIsNotNone(match, f"{name}: missing {key}")
                values[key] = match.group(1)
            self.assertEqual(values, {keys[0]: "2", keys[1]: slots})
            script = step_script("coverage_ut", workflow)
            self.assertEqual(script.count("-- env CGO_CFLAGS="), 1)
            launch = script.split("-- env ", 1)[1].split(" &\n", 1)[0]
            self.assertEqual(launch.count(driver), 1)
            # Exercise the configured child command independently of the supervisor.
            command = "env " + launch
            for remove_slot in (False, True):
                with self.subTest(workflow=name, remove_slot=remove_slot), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    # Capture the environment at the configured driver's entrypoint.
                    probe_source = textwrap.dedent('''\
                        #!/usr/bin/env python3
                        import json, os
                        keys = ("MO_TEST_CLUSTER_ADMISSION_POOL_SIZE", "MO_TEST_CLUSTER_ADMISSION_SLOTS")
                        with open(os.environ["ADMISSION_CAPTURE"], "w") as stream:
                            json.dump({key: os.environ.get(key) for key in keys}, stream)
                        print('{"Action":"pass","Package":"fixture"}')
                    ''')
                    for scripts in (root / ".ci-workflow" / "scripts", root / "runner" / "coverage-workflow"):
                        scripts.mkdir(parents=True)
                        probe = scripts / driver
                        probe.write_text(probe_source)
                        probe.chmod(0o755)
                    env = dict(os.environ, **values, GITHUB_WORKSPACE=directory,
                               RUNNER_TEMP=str(root / "runner"), COVERAGE_UT_TEST_TIMEOUT_SECONDS="3600",
                               ADMISSION_CAPTURE=str(root / "capture.json"),
                               COVERAGE_UT_PACKAGE_PARALLELISM="2",
                               COVERAGE_UT_EMBEDDED_PACKAGE_PARALLELISM="2", cgo_cflags="", cgo_ldflags="",
                               test_scope="./fixture", cover_pkgs="./fixture")
                    for variable in ("phase_timing", "coverage_profile", "ordinary_file", "embedded_file"):
                        env[variable] = str(root / variable)
                    child = command.replace("env ", "env -u MO_TEST_CLUSTER_ADMISSION_SLOTS ", 1) if remove_slot else command
                    result = subprocess.run(["bash", "-c", child], env=env, capture_output=True, text=True, timeout=40)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    observed = json.loads((root / "capture.json").read_text())
                    expected = dict(values)
                    if remove_slot:
                        expected[keys[1]] = None
                    self.assertEqual(observed, expected)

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
                 mock.patch("scripts.coverage_pr_entry.matches_target_fixture", self.verify_fixture):
                main()
            self.verify_fixture.assert_called_once_with("example/matrixone", "a"*40, "main", "fixture-only")
            self.assertIn("route=cache\n", (root/"outputs").read_text())
            raw = (root/"real-pr-authorization.json").read_text()
            self.assertNotIn("fixture-only", raw)
            receipt = json.loads(raw)
            self.assertEqual(receipt["schema"], 2)
            self.assertEqual(receipt["head_sha"], self.pr["head"]["sha"])
            self.assertEqual(receipt["base_ref"], self.pr["base"]["ref"])
            self.assertEqual(receipt["membership_checks"], checks)
            self.assertNotIn("release_admission_slots", receipt)

    def test_release_receipt_requires_successful_fixture_verification(self):
        self.pr["base"]["ref"] = self.event["pull_request"]["base"]["ref"] = RELEASE_BASE
        client = SimpleNamespace(read=lambda path, token: (200, self.pr), membership=lambda *args: (204, []),
                                 c=SimpleNamespace(atomic_json=lambda path, obj: path.write_text(json.dumps(obj))))
        for verified in (True, False):
            with self.subTest(verified=verified), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root/"event").write_text(json.dumps(self.event))
                env = dict(zip(("GITHUB_REPOSITORY", "GITHUB_EVENT_NAME", "GITHUB_WORKFLOW_REF"), RELEASE_CALLER))
                env.update(GITHUB_EVENT_PATH=str(root/"event"), GITHUB_OUTPUT=str(root/"outputs"), RUNNER_TEMP=tmp,
                           CS_PR_METADATA_TOKEN="fixture-only", CS_CACHE_READ_TOKEN="fixture-only",
                           COVERAGE_ENABLE_4_2_DEV="true")
                with mock.patch.dict(os.environ, env, clear=True), mock.patch.dict(sys.modules, node_cache_real_pr_gate=client), \
                     mock.patch("scripts.coverage_pr_entry.matches_target_fixture", return_value=verified):
                    main()
                path = root/"real-pr-authorization.json"
                if verified:
                    self.assertEqual(json.loads(path.read_text())["release_admission_slots"], 2)
                else:
                    self.assertFalse(path.exists())
                    self.assertIn("route=legacy\n", (root/"outputs").read_text())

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
        for base, attempt, admitted_source, admitted_head, member, stale, matches, allowed in (
                ("main", "2", source, head, 204, False, True, True),
                (RELEASE_BASE, "2", source, head, 204, False, True, True),
                (RELEASE_BASE, "2", source, head, 204, False, False, False),
                ("main", "2", source, head, 204, False, False, False),
                ("main", "2", source, "b"*40, 204, False, None, False),
                ("main", "2", "another/matrixone", head, 204, False, None, False),
                ("main", "2", "", head, 204, False, None, False),
                ("main", "2", source, head, 404, False, None, False),
                ("main", "1", source, head, 204, False, None, False),
                ("main", "2", source, head, 204, True, None, False)):
            self.event["pull_request"]["base"]["ref"] = self.pr["base"]["ref"] = base
            with self.subTest(base=base, attempt=attempt, matches=matches, allowed=allowed), tempfile.TemporaryDirectory() as tmp:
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
                           COVERAGE_ADMITTED_HEAD=admitted_head, COVERAGE_ENABLE_4_2_DEV="true")
                with mock.patch.dict(os.environ, env, clear=True), \
                     mock.patch.dict(sys.modules, node_cache_real_pr_gate=client), \
                     mock.patch("scripts.coverage_pr_entry.matches_target_fixture", return_value=matches) as lookup:
                    if stale:
                        with self.assertRaisesRegex(ValueError, "stale or invalid PR identity"):
                            main()
                    else:
                        main()
                    if matches is None:
                        lookup.assert_not_called()
                    else:
                        lookup.assert_called_once_with(source, head, base, "fixture-only")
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

    def test_cs_go_selection_uses_the_reviewed_cache_only_for_matching_source(self):
        worker = (ROOT/".github/workflows/coverage-worker.yaml").read_text()
        select = "    - id: go_toolchain\n"
        restore = "    - name: Restore verified persistent tools from read-only node PVC (no network)\n"
        setup = "    - name: Set up the Go version declared by the source\n"
        export = "    - name: Export the selected Go root for the build and cache\n"
        self.assertLess(worker.index(select), worker.index(restore))
        restore_step = worker.split(restore, 1)[1].split(setup, 1)[0]
        self.assertIn("if: steps.go_toolchain.outputs.source == 'node'", restore_step)
        installer = worker.split(setup, 1)[1].split(export, 1)[0]
        exporter = worker.split(export, 1)[1].split("    - ", 1)[0]
        self.assertIn("if: steps.reader.outputs.site != 'shanghai'", worker.split(select, 1)[1].split(restore, 1)[0])
        self.assertIn("if: steps.go_toolchain.outputs.source == 'setup-go'", installer)
        self.assertIn("go-version-file: go.mod", installer)
        self.assertIn("GOROOT: ''", installer)
        self.assertIn("if: steps.setup_go.outcome == 'success'", exporter)
        self.assertLess(worker.index(export), worker.index("    - id: node_cache\n"))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lock = root/".ci-workflow/config/node-toolchain-lock.json"
            lock.parent.mkdir(parents=True)
            lock.write_text(json.dumps({"versions": {"go": "1.27.1"}}))
            baked = root/"image/go1.26.4"
            go = baked/"bin/go"
            go.parent.mkdir(parents=True)
            go.write_text(
                "#!/bin/bash\nset -eu\n"
                "test \"$GOTOOLCHAIN\" = local\n"
                "test -z \"${GOROOT+x}\"\n"
                "test \"$*\" = 'env GOVERSION'\n"
                "test -n \"$IMAGE_GO_VERSION\"\n"
                "printf '%s\\n' \"$IMAGE_GO_VERSION\"\n"
            )
            go.chmod(0o755)
            env = dict(os.environ, GITHUB_OUTPUT=str(root/"outputs"), GITHUB_ENV=str(root/"github-env"),
                       GITHUB_PATH=str(root/"path"), GOROOT="/pvc/go")
            for version, image, image_version, source in (
                ("1.27.1", True, "go1.26.4", "node"),
                ("1.26.4", True, "go1.26.4", "image"),
                ("1.26.4", False, "", "setup-go"),
                ("1.26.4", True, "go1.27.1", "setup-go"),
                ("1.26.4", True, "", "setup-go"),
                ("1.26.5", True, "go1.26.4", "setup-go"),
            ):
                with self.subTest(version=version, image=image, image_version=image_version):
                    (root/"go.mod").write_text(f"module example.com/test\n\ngo {version}\n")
                    for output in ("github-env", "path", "outputs"):
                        (root/output).write_text("")
                    subprocess.run(
                        ["bash", "-c", step_script("go_toolchain")], cwd=root, check=True,
                        env=dict(env, CS_COVERAGE_GO_CACHE=str(baked.parent) if image else "",
                                 IMAGE_GO_VERSION=image_version), capture_output=True,
                    )
                    self.assertEqual((root/"outputs").read_text(), f"source={source}\n")
                    selected = source == "image"
                    self.assertEqual((root/"github-env").read_text(), f"GOROOT={baked}\n" if selected else "")
                    self.assertEqual((root/"path").read_text(), f"{baked}/bin\n" if selected else "")
            go = root/"go"
            go.write_text("#!/bin/bash\nset -eu\ntest -z \"${GOROOT+x}\"\necho /official/go\n")
            go.chmod(0o755)
            env["PATH"] = f"{root}:{os.environ['PATH']}"
            subprocess.run(["bash", "-c", textwrap.dedent(exporter.split("run: |\n", 1)[1])],
                           cwd=root, env=env, check=True)
            self.assertEqual((root/"github-env").read_text(), "GOROOT=/official/go\n")

    def test_native_scheduling_preserves_the_measured_test_suite(self):
        worker = (ROOT/".github/workflows/coverage-worker.yaml").read_text()
        # The command, package scope, execution budgets and profile compaction
        # are shared by both sites. Real S3 is covered separately post-commit.
        measured = worker.split('        phase_start discover_packages\n', 1)[1].split('    - name: Print failed coverage UT packages and tests\n', 1)[0]
        # Normalize only the intentional supervisor/scheduler handoff; keep
        # the existing guard over discovery, scope, profile and other budgets.
        substitutions = (
            ('python "$RUNNER_TEMP/coverage-workflow/run_coverage_ut.py"',
             'python "$GITHUB_WORKSPACE/.ci-workflow/scripts/run_coverage_ut.py"'),
            ('python "$RUNNER_TEMP/coverage-workflow/run_measured_coverage_packages.py"',
             'python "$GITHUB_WORKSPACE/.ci-workflow/scripts/run_measured_coverage_packages.py"'),
            ('          --package-idle-timeout-seconds 1200 \\\n', ''),
            (LIBMO_OPTIONAL.format(indent="        "), LIBMO_REQUIRED.format(indent="        ")),
        )
        for new, old in substitutions:
            self.assertEqual(measured.count(new), 1)
            measured = measured.replace(new, old)
        self.assertEqual(hashlib.sha256(('        phase_start discover_packages\n' + measured).encode()).hexdigest(),
                         "d404810dddde5a4b25f28a15f28c8d467497efa85a4866109516c2626daa2399")
        caller = (ROOT/".github/workflows/coverage-ut.yaml").read_text()
        for output in ("coverage_ready:", "coverage_status:", "ut_group_runs:", "bvt_generation:"):
            self.assertIn(output, caller.split("jobs:\n", 1)[0])
        final = (ROOT/".github/workflows/coverage-merge.yaml").read_text()
        self.assertNotIn("merge-coverage-groups:", caller)
        self.assertIn("coverage_two_groups_merge.py", final)
        self.assertIn("ut_group_runs:", final.split("jobs:\n", 1)[0])

    def test_legacy_coverage_uses_one_reviewed_helper_revision(self):
        workflow = (ROOT / ".github/workflows/coverage-ut-pre-cutover.yaml").read_text()
        checkout = workflow.split("      - name: Checkout CI coverage helper", 1)[1].split("      - name:", 1)[0]
        self.assertIn("repository: matrixorigin/CI\n          ref: ${{ job.workflow_sha }}", checkout)
        self.assertIn("persist-credentials: false", checkout)
        for helper in ("run_coverage_ut.py", "run_coverage_ut_phases.sh", "compact_coverage_profile.go"):
            self.assertIn("scripts/" + helper, checkout)
        # Guard the complete reviewed legacy workflow, including storage,
        # eligibility, runner selection, deadlines and artifact publication.
        self.assertEqual(hashlib.sha256(workflow.encode()).hexdigest(),
                         "633bf6971cfcc8b4f4178455b71b21ce6e6f845eb234ee244155350e164cd036")
