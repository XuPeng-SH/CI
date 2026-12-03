"""Production CS Coverage contracts; no network or real credentials."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import unittest


DIRECTORY = Path(__file__).parents[1] / ".github/workflows"
ENTRY = (DIRECTORY / "coverage-ut.yaml").read_text()
WORKFLOW = (DIRECTORY / "coverage-worker.yaml").read_text()
OSS_COS = (DIRECTORY / "oss-cos-check.yaml").read_text()
STACKS = ("mty", "mnl2", "jed", "ruh")


def step_script(step, source=None):
    if source is None:
        source = WORKFLOW
        if step == "eligibility":
            source = (DIRECTORY / "coverage-ut-pre-cutover.yaml").read_text()
    marker = re.search(rf"^( +)- id: {step}$", source, re.M)
    block = re.split(rf"\n(?:{marker[1]}- |  [\w-]+:)", source[marker.end():], maxsplit=1)[0]
    return textwrap.dedent(re.split(r"\n +run: \|\n", block, maxsplit=1)[1])


class CSS3CoverageTest(unittest.TestCase):
    def test_normal_pr_trust_gate_preserved(self):
        for member, label, ready, allowed in (("0", "0", "true", False), ("1", "0", "true", True),
                                             ("0", "1", "true", True), ("1", "0", "false", False)):
            with self.subTest(member=member, label=label, ready=ready), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "output"
                result = subprocess.run(["bash", "-c", step_script("eligibility")], capture_output=True,
                                        env=dict(PATH=os.environ["PATH"], GITHUB_OUTPUT=str(output),
                                                 IN_ORG=member, SAFE_LABEL=label, SECRETS_READY=ready))
                self.assertEqual(result.returncode, 0)
                self.assertEqual(output.read_text(), f"allowed={str(allowed).lower()}\n")

    def test_native_placement_and_pr_source_without_experiment_inputs(self):
        self.assertIn("steps.entry.outputs.allowed == 'true' && github.run_attempt == 1", ENTRY)
        self.assertIn("runner_label: {type: string, default: 'cs-node-cache-7c14g'}", WORKFLOW)
        self.assertNotIn("CS_COVERAGE_CAPACITY_KUBECONFIG", WORKFLOW)
        self.assertIn("source: ${{ needs.check_coverage_eligibility.outputs.head_repository }}", ENTRY)
        self.assertIn("repository: ${{ inputs.source }}", WORKFLOW)
        self.assertIn("head: ${{ needs.check_coverage_eligibility.outputs.head_sha }}", ENTRY)
        self.assertIn("ref: ${{ inputs.head }}", WORKFLOW)
        self.assertNotRegex(WORKFLOW, r"inputs\.canary_\w+|weilu-runner-test|pulls/325\d+|minio-source")
        consumer = WORKFLOW
        self.assertNotRegex(consumer, r"secrets\.TEST_S3FS_(ALIYUN|QCLOUD)")
        self.assertIn("COVERAGE_UT_PACKAGE_PARALLELISM: '7'", WORKFLOW)
        self.assertIn('COVERAGE_GROUP: ${{ inputs.group }}', WORKFLOW)

    def test_preinstalled_python_links_only_completed_versions_in_job_tool_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_cache = root / "work" / "_tool"
            go = job_cache / "go" / "1.27.1"
            go.mkdir(parents=True)
            env = {"PATH": os.environ["PATH"], "RUNNER_TOOL_CACHE": str(job_cache)}
            command = ["bash", "-c", step_script("python_udf_image_cache")]
            subprocess.run(command, env=env, check=True, capture_output=True)
            self.assertEqual(list(job_cache.iterdir()), [job_cache / "go"])

            image_cache = root / "image"
            baked = image_cache / "Python" / "3.12.16"
            existing = job_cache / "Python" / "3.12.15"
            for version in (baked, image_cache / "Python" / existing.name):
                version.mkdir(parents=True)
                (version / "x64.complete").touch()
            (image_cache / "Python" / "3.12.17").mkdir()
            wheels = image_cache / "python-udf-wheels"
            wheels.mkdir()
            existing.mkdir(parents=True)

            env["CS_COVERAGE_PYTHON_CACHE"] = str(image_cache)
            for _ in range(2):
                subprocess.run(command, env=env, check=True, capture_output=True)
            self.assertEqual((job_cache / "Python" / baked.name).readlink(), baked)
            self.assertEqual((job_cache / wheels.name).readlink(), wheels)
            self.assertFalse((job_cache / "Python" / "3.12.17").exists())
            self.assertFalse(existing.is_symlink())
            self.assertTrue(go.is_dir())

    def test_runner_selects_only_its_own_storage(self):
        fields = {"TEST_S3FS_CS": STACKS}
        fields.update({name: ("shanghai",) for name in
                       ("IDC_ENDPOINT", "IDC_REGION", "IDC_BUCKET", "IDC_KEY", "IDC_SECRET")})
        for provider in (*STACKS, "shanghai", "unexpected"):
            for field, sites in fields.items():
                with self.subTest(provider=provider, field=field):
                    expression = re.search(rf"{field}: \$\{{\{{(.*?)\}}\}}", WORKFLOW, re.S)[1]
                    secret_selector = re.findall(
                        r"steps\.reader\.outputs\.site == '([^']+)'\s*&&\s*secrets\.(\w+)", expression
                    )
                    self.assertEqual(tuple(site for site, _ in secret_selector), sites)
                    self.assertEqual(expression.count("secrets."), len(secret_selector))
                    configured = re.sub(r"secrets\.\w+", repr("local-storage"), expression)
                    selected = (" ".join(configured.split())
                                .replace("steps.reader.outputs.site", repr(provider))
                                .replace("&&", " and ").replace("||", " or "))
                    self.assertEqual(eval(selected, {"__builtins__": {}}),
                                     "local-storage" if provider in sites else "")

    def test_runtime_rejects_missing_config_and_isolates_attempts(self):
        script = step_script("coverage_ut").split('coverage_profile="', 1)[0]
        for stack, config, ok in [(s, "opaque-test-value", True) for s in STACKS] + [("jed", "", False)]:
            for attempt in ("1", "2"):
                with self.subTest(stack=stack, config=bool(config), attempt=attempt), tempfile.TemporaryDirectory() as directory:
                    summary = Path(directory) / "summary"
                    env = dict(PATH=os.environ["PATH"], RUNNER_TEMP=directory,
                               GITHUB_WORKSPACE=directory, GITHUB_STEP_SUMMARY=str(summary),
                               GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT=attempt, CS_CACHE_ENV=stack, COVERAGE_SITE=stack, TEST_S3FS_CS=config,
                               COVERAGE_GROUP="0", GOMAXPROCS="7", COVERAGE_UT_PACKAGE_PARALLELISM="7",
                               endpoint="legacy", TEST_S3FS_ALIYUN="legacy", TEST_S3FS_QCLOUD="legacy")
                    result = subprocess.run(["bash", "-c", script + '\ntest -z "${endpoint+x}${TEST_S3FS_ALIYUN+x}${TEST_S3FS_QCLOUD+x}"'],
                                            env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, ok)
                    if ok:
                        self.assertIn(f"ci-ut/123-{attempt}", summary.read_text())
                        self.assertNotIn(config, summary.read_text() + result.stdout + result.stderr)

    def test_cs_module_proxy_uses_only_the_published_generation(self):
        script = step_script("coverage_ut").split('coverage_profile="', 1)[0]
        script = script.replace("module_proxy=/ci-cache/go-module-proxy", 'module_proxy="$MODULE_PROXY_FIXTURE"')
        generation = "a" * 64
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proxy = root / "proxy"
            (proxy / ".pending").mkdir(parents=True)
            (proxy / ("b" * 64)).mkdir()
            snapshot = proxy / generation
            snapshot.mkdir()
            (snapshot / ".readers.lock").touch()
            env = dict(PATH=os.environ["PATH"], RUNNER_TEMP=directory, GITHUB_WORKSPACE=directory,
                       GITHUB_STEP_SUMMARY=str(root / "summary"), GITHUB_RUN_ID="123",
                       GITHUB_RUN_ATTEMPT="1", CS_CACHE_ENV="ruh", COVERAGE_SITE="ruh",
                       TEST_S3FS_CS="opaque-test-value", COVERAGE_GROUP="1", MODULE_PROXY_FIXTURE=str(proxy),
                       GOPROXY="https://example.com/proxy")
            manifest = proxy / "active.json"
            for active in (None, "../.pending", "b" * 64, generation):
                with self.subTest(active=active):
                    manifest.write_text(json.dumps({"active": active, "previous": None}))
                    result = subprocess.run(
                        ["bash", "-c", script + '''
if [[ "$GOPROXY" == file://* ]] && flock -xn "$lease" true; then exit 1; fi
printf "%s\\n" "$GOPROXY"
'''],
                        env=env, capture_output=True, text=True, check=True,
                    )
                    prefix = f"file://{proxy}/{generation}|" if active == generation else ""
                    self.assertEqual(result.stdout.splitlines()[-1], prefix + env["GOPROXY"])

    def test_oss_cos_workflow_is_manual_and_uses_the_release_branch(self):
        self.assertIn("github.event_name == 'workflow_dispatch'", OSS_COS)
        self.assertIn("/oss-cos-check.yaml@refs/heads/main", OSS_COS)
        self.assertIn("runs-on: amd64-mo-shanghai-ut-safe", OSS_COS)
        self.assertIn("ref: refs/heads/4.2-dev", OSS_COS)
        self.assertLess(OSS_COS.index("Verify Shanghai runner isolation"), OSS_COS.index("Checkout 4.2-dev"))

    def test_manual_provider_config_is_checked_before_checkout(self):
        self.assertLess(OSS_COS.index("Verify Shanghai runner isolation"), OSS_COS.index("- id: check_provider_config"))
        self.assertLess(OSS_COS.index("- id: check_provider_config"), OSS_COS.index("Checkout 4.2-dev"))
        script = step_script("check_provider_config", OSS_COS)
        configs = dict(TEST_S3FS_ALIYUN="opaque_oss", TEST_S3FS_QCLOUD="opaque_cos")
        for missing in ((), ("TEST_S3FS_ALIYUN",), ("TEST_S3FS_QCLOUD",), tuple(configs)):
            with self.subTest(missing=missing):
                env = dict(PATH=os.environ["PATH"], **{key: value for key, value in configs.items() if key not in missing})
                result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, int(bool(missing)), result.stderr)
                diagnostic = f"::error::Missing provider test configuration: {' '.join(missing)}\n" if missing else ""
                self.assertEqual(result.stdout, diagnostic)

    def test_shanghai_legacy_coverage_requires_only_idc_s3(self):
        source = (DIRECTORY / "coverage-ut-pre-cutover.yaml").read_text()
        script = step_script("check_coverage_secrets", source)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            env = dict(PATH=os.environ["PATH"], GITHUB_OUTPUT=str(output), S3ENDPOINT="idc",
                       S3REGION="test", S3APIKEY="key", S3APISECRET="secret", S3BUCKET="bucket")
            for branch in ("main", "4.2-dev", "v4.2.8-hotfix"):
                with self.subTest(branch=branch):
                    output.write_text("")
                    subprocess.run(["bash", "-c", script], check=True, capture_output=True,
                                   env={**env, "GITHUB_BASE_REF": branch})
                    self.assertEqual(output.read_text(), "ready=true\n" if branch in ("main", "4.2-dev") else "ready=false\n")
            output.write_text("")
            subprocess.run(["bash", "-c", script], check=True, capture_output=True,
                           env={**env, "GITHUB_BASE_REF": "4.2-dev", "S3BUCKET": ""})
            self.assertEqual(output.read_text(), "ready=false\n")

    def test_legacy_and_native_shanghai_coverage_share_the_scoped_fixture(self):
        legacy = (DIRECTORY / "coverage-ut-pre-cutover.yaml").read_text()
        self.assertIn('source "$RUNNER_TEMP/idc_coverage_s3.sh"', legacy)
        self.assertIn('require_idc_coverage_s3_tests "$coverage_report"', legacy)
        self.assertIn('source "$RUNNER_TEMP/idc_coverage_s3.sh"', WORKFLOW)
        self.assertLess(WORKFLOW.index("Preserve trusted Coverage helpers"),
                        WORKFLOW.index("Checkout MatrixOne source"))
        helper = DIRECTORY.parents[1] / "scripts/idc_coverage_s3.sh"
        command = 'source "$1"; configure_idc_coverage_s3 group-0; printf "%s\n" "$MO_CI_S3_PREFIX"; ' \
                  '[[ "$TEST_S3FS_CS" == name=cs,is-minio=true,endpoint=http://idc,* && ! -v IDC_SECRET && ! -v TEST_S3FS_ALIYUN ]]'
        values = dict(PATH=os.environ["PATH"], IDC_ENDPOINT="http://idc", IDC_REGION="test",
                      IDC_BUCKET="bucket", IDC_KEY="key", IDC_SECRET="opaque-value", TEST_S3FS_ALIYUN="old",
                      GITHUB_RUN_ID="12", GITHUB_RUN_ATTEMPT="2")
        result = subprocess.run(["bash", "-ec", command, "bash", helper],
                                env=values, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "ci-ut/12-2/group-0\n")
        result = subprocess.run(["bash", "-ec", command, "bash", helper],
                                env={**values, "IDC_BUCKET": ""}, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("opaque-value", result.stdout + result.stderr)
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "report.json"
            tests = ["TestObjectStorages/cs-s3/minio/basic", "TestS3FSFromSpecs/cs-s3/streaming_write"]
            command = 'source "$1"; require_idc_coverage_s3_tests "$2"'
            for result_name in ("pass", "skip"):
                events = [dict(Action="pass" if i == 0 else result_name, Test=name,
                               Package="github.com/matrixorigin/matrixone/pkg/fileservice")
                          for i, name in enumerate(tests)]
                report.write_text("\n".join(map(json.dumps, events)))
                result = subprocess.run(["bash", "-ec", command, "bash", helper, report],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, result_name == "pass")
                if result_name == "skip":
                    self.assertIn("update the PR branch", result.stdout)

    def test_oss_cos_check_requires_actual_provider_passes(self):
        script = step_script("test_storage_providers", OSS_COS)
        package = "github.com/matrixorigin/matrixone/pkg/fileservice"
        passed = [dict(Action="pass", Package=package, Test=name) for name in (
            "TestObjectStorages/oss_eu/storage/aliyun/basic",
            "TestObjectStorages/TencentCOS/qcloud/basic",
            "TestS3FSFromSpecs/oss_eu/storage/streaming_write",
            "TestS3FSFromSpecs/TencentCOS/streaming_write",
        )]
        oss_spec = "name=oss eu/storage,endpoint=https://oss.aliyuncs.invalid,bucket=fixture\r\n"
        cos_spec = "name=TencentCOS,endpoint=https://cos.myqcloud.invalid,bucket=fixture"
        disk_only = [dict(Action="pass", Package=package, Test="TestObjectStorages/test/disk/basic")]
        cos_skipped = passed[:-1] + [dict(passed[-1], Action="skip")]
        wrong_fixture = passed[:-1] + [dict(passed[-1], Test="TestS3FSFromSpecs/test/streaming_write")]
        for name, test_exit, events, expected, diagnostics in (
                ("both providers passed", 0, passed, 0, ()),
                ("OSS SDK failed", 7, [dict(passed[0], Action="fail")], 7, ("aliyun/basic",)),
                ("COS stream failed", 7, [
                    passed[1], dict(passed[3], Action="fail"),
                    dict(Action="fail", Test="TestS3FSFromSpecs/TencentCOS"),
                ], 7, ("qcloud/streaming_write",)),
                ("OSS tree failed", 7, [
                    passed[0], dict(Action="output", Output="private SDK data marker containing panic: test timed out after 20m"),
                    dict(Action="fail", Test="TestS3FSFromSpecs/oss_eu/storage/tree"),
                    dict(Action="fail", Test="TestS3FSFromSpecs/oss_eu/storage"),
                ], 7, ("aliyun/s3fs",)),
                ("nested test with overlapping fixture names", 7, [
                    passed[0],
                    dict(Action="fail", Test="TestS3FSFromSpecs/oss_eu/storage/cos/tree/nested"),
                    dict(Action="fail", Test="TestS3FSFromSpecs/oss_eu/storages/tree"),
                    dict(passed[1], Test="TestObjectStorages/oss_eu/storage/cos/qcloud/basic"),
                ], 7, ("qcloud/s3fs",)),
                ("COS fixture failed before children ran", 7, [
                    passed[1], dict(Action="fail", Test="TestS3FSFromSpecs/TencentCOS"),
                ], 7, ("qcloud/s3fs",)),
                ("Go test timed out", 1, [
                    passed[0], dict(Action="output", Test=passed[2]["Test"],
                                    Output="panic: test timed out after 20m\nprivate SDK data marker"),
                ], 1, ()),
                ("disk only", 0, disk_only, 1, ()),
                ("only COS passed", 0, passed[1::2], 1, ()),
                ("unrelated streaming fixture passed", 0, wrong_fixture, 1, ()),
                ("COS streaming skipped", 0, cos_skipped, 1, ())):
            with self.subTest(name=name), \
                 tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "events").write_text("\n".join(json.dumps(event) for event in events))
                go = root / "go"
                go.write_text("#!/bin/bash\n"
                              '[[ "$TEST_S3FS_ALIYUN" == "$OSS_SPEC" && "$TEST_S3FS_QCLOUD" == "$COS_SPEC" ]] || exit 8\n'
                              '[[ -z "${TEST_S3FS_CS+x}${endpoint+x}" ]] || exit 9\n'
                              'printf "%s\\n" "$@" > "$RUNNER_TEMP/args"\n'
                              'cat "$RUNNER_TEMP/events"\n'
                              'exit "$TEST_EXIT"\n')
                go.chmod(0o755)
                env = dict(PATH=f"{root}:{os.environ['PATH']}", RUNNER_TEMP=tmp,
                           TEST_S3FS_ALIYUN=oss_spec, TEST_S3FS_QCLOUD=cos_spec,
                           OSS_SPEC=oss_spec, COS_SPEC=cos_spec, TEST_EXIT=str(test_exit),
                           TEST_S3FS_CS="unexpected", endpoint="unexpected")
                result = subprocess.run(["bash", "-c", script], cwd=tmp, env=env, capture_output=True)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                reported = tuple(line.removeprefix("OSS/COS failed case: ") for line in result.stdout.decode().splitlines()
                                 if line.startswith("OSS/COS failed case: "))
                self.assertEqual(reported, diagnostics)
                self.assertEqual(b"OSS/COS failure signal: go_test_timeout" in result.stdout, name == "Go test timed out")
                for private in (b"oss_eu/storage", b"TencentCOS", b"private SDK data marker"):
                    self.assertNotIn(private, result.stdout + result.stderr)
                args = (root / "args").read_text().splitlines()
                self.assertEqual(args[-1], "./pkg/fileservice")
                self.assertEqual(args[-2], "^(TestObjectStorages|TestS3FSFromSpecs|TestQCloudSDK)$")
                self.assertFalse(any(arg.startswith("-cover") for arg in args))

    def test_coverage_checks_required_artifact_ids_before_downloading(self):
        source = (DIRECTORY / "coverage-merge.yaml").read_text()
        validate = step_script("coverage_inputs", source)
        cases = (
            ("older caller", "", "", "true", ""),
            ("legacy UT", '["10","20","30"]', "", "true", "10,20,30"),
            ("native UT", '["10","20",""]', '["40","50"]', "true", "10,20"),
            ("native UT without IDs", "", '["40","50"]', "true", None),
            ("missing legacy UT", '["10","20",""]', "", "true", None),
            ("missing BVT", '["10","",""]', '["40","50"]', "true", None),
            ("duplicate IDs", '["10","10",""]', '["40","50"]', "true", None),
            ("unsuccessful producer", '["10","20","30"]', "", "false", None),
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "outputs"
            summary = Path(tmp) / "summary"
            for name, ids, workers, ready, expected in cases:
                with self.subTest(name=name):
                    output.write_text("")
                    result = subprocess.run(
                        ["bash", "-c", validate],
                        env=dict(os.environ, GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(summary),
                                 COVERAGE_ARTIFACT_IDS=ids, UT_GROUP_RUNS=workers, PREREQUISITES_READY=ready),
                        capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode == 0, expected is not None, result.stdout + result.stderr)
                    self.assertEqual(output.read_text(), f"artifact_ids={expected}\n" if expected else "")

    def test_coverage_merge_uses_both_group_profiles(self):
        merge = step_script("native_ut", (DIRECTORY / "coverage-merge.yaml").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "CI").symlink_to(DIRECTORY.parents[1], target_is_directory=True)
            env = dict(os.environ, RUNNER_TEMP=tmp, GITHUB_WORKSPACE=tmp,
                       EXPECTED_HEAD_SHA="a"*40, GENERATION="123-1")
            groups = [["pkg/a"], ["pkg/b"]]
            for i in (0, 1):
                profile = root / "coverage-workers/profiles" / str(i) / "ut-coverage.out"
                profile.parent.mkdir(parents=True)
                evidence = root / "coverage-workers/groups" / str(i)
                evidence.mkdir(parents=True)
                plan = dict(groups=groups, selected_group=i, scope_sha256="plan", scope_count=2)
                result = dict(schema=1, source_sha=env["EXPECTED_HEAD_SHA"], producer_status="passed",
                              producer_reason="command_exit", malformed_events=0, note="fixture",
                              runner=f"runner-{i}", storage_mode=("cs-s3", "idc-s3")[i], elapsed_seconds=(8, 12)[i],
                              event_counts=({"start": 1, "skip": 3}, {"start": 1, "pause": 2})[i],
                              started_packages=groups[i], skipped_tests=[], packages_without_tests=[],
                              failed=[], package_timeouts=[])
                (evidence / "coverage-group-plan.json").write_text(json.dumps(plan))
                (evidence / "ut-coverage-skip-manifest.json").write_text(json.dumps(result))
                profile.write_text(f"mode: set\na:1.1,1.2 1 {i}\nb:2.1,2.2 1 {1-i}\ngroup{i}:1.1,1.2 1 0\n")
            attempt = 0

            def collect():
                nonlocal attempt
                attempt += 1
                return subprocess.run(["bash", "-c", merge], cwd=tmp, capture_output=True,
                                      env=dict(env, GITHUB_RUN_ATTEMPT=str(attempt)))

            success = collect()
            self.assertEqual(success.returncode, 0, success.stderr)
            merged = root / "coverage-artifacts/ut-coverage-generation-123-1-attempt-1/ut-coverage.out"
            self.assertEqual(merged.read_text(),
                             "mode: set\na:1.1,1.2 1 1\nb:2.1,2.2 1 1\ngroup0:1.1,1.2 1 0\ngroup1:1.1,1.2 1 0\n")
            manifest = json.loads((root / "combined-skip-manifest.json").read_text())
            self.assertEqual(manifest["started_packages"], sum(groups, []))
            self.assertEqual(manifest["event_counts"], {"start": 2, "skip": 3, "pause": 2})
            self.assertEqual(manifest["storage_mode"], "mixed")
            self.assertIsNone(manifest["elapsed_seconds"])
            self.assertEqual(manifest["workers"], [
                {"group": 0, "runner": "runner-0", "storage_mode": "cs-s3", "elapsed_seconds": 8},
                {"group": 1, "runner": "runner-1", "storage_mode": "idc-s3", "elapsed_seconds": 12},
            ])
            manifest_path = evidence / "ut-coverage-skip-manifest.json"
            manifest_path.write_text(json.dumps(dict(result, event_counts={"pause": -1})))
            self.assertNotEqual(collect().returncode, 0)
            manifest_path.write_text(json.dumps(result))
            env["EXPECTED_HEAD_SHA"] = "b"*40
            self.assertNotEqual(collect().returncode, 0)
            env["EXPECTED_HEAD_SHA"] = "a"*40
            profile.unlink()
            self.assertNotEqual(collect().returncode, 0)
            profile.symlink_to(root / "coverage-workers/profiles/0/ut-coverage.out")
            self.assertNotEqual(collect().returncode, 0)
            profile.unlink()
            for corrupt in ("mode: atomic\n", "mode: set\n", "mode: set\na 1 2\n", "mode: set\na 1 0",
                            "mode: set\na 1 0\na 1 1\n", "mode: set\nb 1 1\na 1 0\n", "mode: set\npkg/pb/x 1 0\n"):
                with self.subTest(corrupt=corrupt):
                    profile.write_text(corrupt)
                    self.assertNotEqual(collect().returncode, 0)

    def test_smoke_requires_pass_events_and_preserves_safe_failure_details(self):
        script = step_script("coverage_ut").split("\nphase_start cs_s3_smoke\n", 1)[1]
        script = script.split("\nphase_name=launch_coverage_suite", 1)[0]
        script = """set -euo pipefail
cgo_cflags= cgo_ldflags=
phase_failure="$RUNNER_TEMP/failure"
phase_end() { printf 'phase=cs_s3_smoke status=%s\\n' "$1" > "$phase_failure"; }
""" + script
        names = ("TestCSStoragePrefixScopedInitialization", "TestObjectStorages/cs-s3/minio/basic",
                 "TestS3FSFromSpecs/cs-s3/streaming_write")
        passes = [dict(Action="pass", Test=name) for name in names]
        fixture_test = "TestS3FSFromSpecs/cs-s3"
        cleanup_output = ("    object_storage_arguments_test.go:111: "
                          "CS S3 remove fixture object failed (HTTP 0, code DeadlineExceeded, type *url.Error)\n")
        cases = (
            ("success", passes, 0, 0, []),
            ("missing", passes[:-1], 0, 1, [f"smoke_missing_test_pass={names[-1]}"]),
            ("assertion", [
                dict(Action="output", Test=names[1], Output="assertion failed: credential-marker"),
                dict(Action="fail", Test=names[1]),
                dict(Action="fail", Test=names[1]),
                dict(Action="fail", Test="TestObjectStorages/cs-s3/minio"),
                dict(Action="fail", Test=names[1] + "/credential-marker"),
                dict(Action="fail", Test="TestCITestS3FixtureSafety"),
                dict(Action="fail"),
            ], 7, 7, [f"smoke_failed_test={names[1]}", "smoke_failed_test=TestCITestS3FixtureSafety"]),
            ("cleanup_deadline", [
                dict(Action="output", Test=names[-1], Output="PUT credential-marker: context deadline exceeded"),
                dict(Action="fail", Test=names[-1]),
                dict(Action="output", Test=fixture_test, Output=cleanup_output),
                dict(Action="output", Output="panic: test timed out after 5m0s\n"),
            ], 7, 7, [f"smoke_failed_test={names[-1]}"]),
            ("streaming_write_timeout", [
                dict(Action="output", Test=names[-1], Output="    file_service_test.go:943: \n"),
                dict(Action="output", Test=names[-1], Output="        Error: Received unexpected error:\n"),
                dict(Action="output", Test=names[-1], Output="                context.deadlineExceededError{} credential-marker\n"),
                dict(Action="output", Test=names[-1], Output="    file_service_test.go:956: \n"),
                dict(Action="output", Test=names[-1], Output="        Error: connection refused"),
                dict(Action="fail", Test=names[-1]),
            ], 1, 1, [f"smoke_failed_test={names[-1]}", "smoke_location=file_service_test.go:943",
                      "smoke_signal=deadline_exceeded"]),
            ("missing_bucket", [dict(Action="output", Test=fixture_test, Output=
                "CS S3 list fixture prefix failed (HTTP 404, code NoSuchBucket, type minio.ErrorResponse)\n")],
             7, 7, ["smoke_operation=list_fixture_prefix smoke_http_status=404 smoke_error_code=NoSuchBucket"]),
            ("go_timeout", [dict(Action="output", Output="panic: test timed out after 5m0s\n")],
             7, 7, ["smoke_signal=go_test_timeout"]),
            ("untrusted_output", [
                dict(Action="output", Test=names[0], Output=cleanup_output),
                dict(Action="output", Test=fixture_test, Output=cleanup_output.rstrip() + " credential-marker"),
            ], 7, 7, ["smoke_signal=unknown"]),
        )
        for mode, events, go_exit, expected_exit, diagnostics in cases:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "coverage_failure.py").symlink_to(DIRECTORY.parents[1] / "scripts/coverage_failure.py")
                (root / "events").write_text("\n".join(map(json.dumps, events)) + "\n")
                go = root / "go"
                go.write_text('#!/bin/sh\ncat "$RUNNER_TEMP/events"\nexit "$TEST_EXIT"\n')
                go.chmod(0o755)
                env = dict(PATH=f"{root}:{os.environ['PATH']}", RUNNER_TEMP=directory,
                           TEST_EXIT=str(go_exit), GITHUB_STEP_SUMMARY=str(root / "summary"))
                result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, expected_exit, result.stderr)
                self.assertNotIn("credential-marker", result.stdout + result.stderr)
                if diagnostics:
                    self.assertEqual((root / "failure").read_text().splitlines(),
                                     [f"phase=cs_s3_smoke status={expected_exit}", *diagnostics])
                if mode == "missing":
                    self.assertIn(f"Required CS S3 smoke test did not pass: {names[-1]}", result.stdout)
                elif expected_exit:
                    self.assertEqual(result.stdout.splitlines(), ["CS S3 smoke failure", *diagnostics])

    def test_required_s3_tests_cannot_be_missing_skipped_or_failed(self):
        script = step_script("coverage_ut")
        script = 'if [[ "${COVERAGE_GROUP}" == \'0\' ]]; then' + script.split('if [[ "${COVERAGE_GROUP}" == \'0\' ]]; then', 1)[1].split("phase_start compact_profile", 1)[0]
        names = ("TestObjectStorages/cs-s3/minio/basic", "TestS3FSFromSpecs/cs-s3/streaming_write")
        for action in ("pass", "skip", "fail", "missing"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                report = Path(directory) / "report.json"
                report.write_text("\n".join(json.dumps(dict(Action=action if i else "pass", Test=name,
                                                          Package="github.com/matrixorigin/matrixone/pkg/fileservice"))
                                           for i, name in enumerate(names) if not (i and action == "missing")))
                result = subprocess.run(["bash", "-c", script], capture_output=True,
                                        env=dict(PATH=os.environ["PATH"], coverage_report=str(report), COVERAGE_GROUP="0"))
                self.assertEqual(result.returncode == 0, action == "pass")

    def test_skip_manifest_uploaded_for_success_and_failure(self):
        block = WORKFLOW.split("- id: skip_manifest\n", 1)[1].split("- id: upload_coverage_report\n", 1)[0]
        self.assertIn("always() && !cancelled()", block)
        self.assertIn("steps.coverage_ut.outcome == 'success' || steps.coverage_ut.outcome == 'failure'", block)
        self.assertIn("steps.skip_manifest.outputs.available == 'true'", block)
        self.assertIn("coverage_skip_manifest.py", block)
        self.assertIn("ut-coverage-skip-manifest.json", block)


if __name__ == "__main__":
    unittest.main()
