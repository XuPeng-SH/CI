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

    def test_shanghai_admission_is_bound_to_the_protected_pr_event(self):
        head = "a"*40
        env = dict(IN_ORG="0", SAFE_LABEL="0", SECRETS_READY="true", APPROVED_HEAD=head, EVENT_HEAD=head,
                   EVENT_ACTION="synchronize",
                   GITHUB_EVENT_NAME="pull_request_target", GITHUB_BASE_REF="main", GITHUB_OUTPUT="/dev/stdout",
                   GITHUB_WORKFLOW_REF="matrixorigin/matrixone/.github/workflows/entrypoint.yaml@refs/heads/main")
        relay = dict(env, EVENT_ACTION="labeled", EVENT_LABEL="ci:run-approved",
                     GITHUB_ACTOR_ID="37929162", GITHUB_ACTOR="mergify[bot]",
                     GITHUB_WORKFLOW_REF="matrixorigin/matrixone/.github/workflows/approved-pr-ci.yml@refs/heads/main")
        invalid = [{"EVENT_HEAD": "b"*40}, {"GITHUB_BASE_REF": "4.2-dev"},
                   {"GITHUB_EVENT_NAME": "issue_comment"}, {"GITHUB_WORKFLOW_REF": "other"},
                   {"SECRETS_READY": "false"}]
        for caller, extra in [(env, [{"EVENT_ACTION": "labeled"}]),
                              (relay, [{"EVENT_ACTION": "synchronize"}, {"EVENT_LABEL": "size/M"},
                                       {"GITHUB_ACTOR_ID": "7"}, {"GITHUB_ACTOR": "other"},
                                       {"GITHUB_WORKFLOW_REF": env["GITHUB_WORKFLOW_REF"]}])]:
            for changes in [{}, *invalid, *extra]:
                with self.subTest(caller=caller["EVENT_ACTION"], changes=changes):
                    result = subprocess.run(["bash", "-c", step_script("eligibility")], capture_output=True,
                                            text=True, env={**caller, **changes})
                    self.assertEqual(result.returncode == 0 and "allowed=true" in result.stdout, not changes)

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

    def test_native_coverage_does_not_inject_live_storage_secrets(self):
        for name in ("CS_S3_MTY_CONFIG", "CS_S3_MNL2_CONFIG", "CS_S3_JED_CONFIG",
                     "CS_S3_RUH_CONFIG", "S3ENDPOINT", "S3REGION", "S3BUCKET", "S3APIKEY", "S3APISECRET"):
            with self.subTest(name=name):
                self.assertNotIn("secrets." + name, WORKFLOW)
        self.assertNotIn("idc_coverage_s3.sh", WORKFLOW)

    def test_native_runtime_drops_runner_storage_config_for_both_groups(self):
        script = step_script("coverage_ut").split('coverage_profile="', 1)[0]
        external = dict(TEST_S3FS_CS="fixture", TEST_S3FS_FUTURE="fixture", TEST_S3FS_QCLOUD="fixture",
                        endpoint="fixture", region="fixture", apikey="fixture", apisecret="fixture",
                        bucket="fixture", MO_CI_S3_PREFIX="fixture",
                        IDC_ENDPOINT="fixture", IDC_REGION="fixture", IDC_BUCKET="fixture",
                        IDC_KEY="fixture", IDC_SECRET="fixture")
        for site in (*STACKS, "shanghai"):
            for group in ("0", "1"):
                for inherited_env in ({}, external):
                    with self.subTest(site=site, group=group, inherited=bool(inherited_env)), tempfile.TemporaryDirectory() as t:
                        summary = Path(t) / "summary"
                        env = dict(PATH=os.environ["PATH"], RUNNER_TEMP=t, GITHUB_WORKSPACE=t,
                                   GITHUB_STEP_SUMMARY=str(summary), COVERAGE_SITE=site,
                                   CS_CACHE_ENV=site, COVERAGE_GROUP=group, **inherited_env)
                        scrubbed = '\n'.join('test -z "${' + key + '+x}"' for key in external)
                        result = subprocess.run(["bash", "-c", script + "\n" + scrubbed],
                                                env=env, capture_output=True, text=True)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn("real S3 runs in the post-commit workflow", summary.read_text())
                        self.assertNotIn("fixture", result.stdout + result.stderr + summary.read_text())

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

    def test_legacy_main_and_42_do_not_require_object_storage_secrets(self):
        legacy = (DIRECTORY / "coverage-ut-pre-cutover.yaml").read_text()
        script = step_script("check_coverage_secrets", legacy)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            env = dict(PATH=os.environ["PATH"], GITHUB_OUTPUT=str(output))
            provider = dict(S3ENDPOINT="idc", S3REGION="test", S3APIKEY="key", S3APISECRET="secret",
                            S3BUCKET="bucket", TEST_S3FS_ALIYUN="oss", TEST_S3FS_QCLOUD="cos")
            for branch, secrets, ready in (
                ("main", {}, True), ("4.2-dev", {}, True),
                ("v4.2.8-hotfix", {}, False), ("v4.2.8-hotfix", provider, True),
                ("v4.2.8-hotfix", {**provider, "S3BUCKET": ""}, False),
            ):
                with self.subTest(branch=branch, ready=ready):
                    output.write_text("")
                    subprocess.run(["bash", "-c", script], check=True, capture_output=True,
                                   env={**env, **secrets, "GITHUB_BASE_REF": branch})
                    self.assertEqual(output.read_text(), f"ready={str(ready).lower()}\n")
        for field in ("S3ENDPOINT", "S3REGION", "S3APIKEY", "S3APISECRET", "S3BUCKET"):
            self.assertIn(f"github.base_ref != '4.2-dev' && secrets.{field} || ''", legacy)

    def test_shanghai_legacy_uses_local_fixtures_only_for_main_and_42(self):
        legacy = (DIRECTORY / "coverage-ut-pre-cutover.yaml").read_text()
        self.assertNotIn('idc_coverage_s3.sh', legacy)
        self.assertNotIn('require_idc_coverage_s3_tests', legacy)
        script = step_script("coverage_ut", legacy).split('coverage_profile="', 1)[0]
        external = dict(IDC_ENDPOINT="idc", IDC_REGION="test", IDC_BUCKET="bucket", IDC_KEY="key",
                        IDC_SECRET="secret", TEST_S3FS_CS="fixture", TEST_S3FS_ALIYUN="oss",
                        TEST_S3FS_CUSTOM="fixture", MO_CI_S3_PREFIX="legacy")
        for branch in ("main", "4.2-dev", "v4.2.8-hotfix"):
            with self.subTest(branch=branch), tempfile.TemporaryDirectory() as tmp:
                env = dict(PATH=os.environ["PATH"], GITHUB_WORKSPACE=tmp, GITHUB_STEP_SUMMARY=tmp + "/summary",
                           GITHUB_BASE_REF=branch, **external)
                if branch == "v4.2.8-hotfix":
                    assertions = '\n[[ "$endpoint" == idc && "$TEST_S3FS_ALIYUN" == oss ]]'
                else:
                    names = (*external, "endpoint", "region", "apikey", "apisecret", "bucket")
                    assertions = '\n'.join('test -z "${' + key + '+x}"' for key in names)
                result = subprocess.run(["bash", "-c", script + "\n" + assertions],
                                        env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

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

    def test_native_coverage_keeps_profiles_without_live_smoke_or_pass_gates(self):
        script = step_script("coverage_ut")
        self.assertNotIn("cs_s3_smoke", script)
        self.assertNotIn("TestObjectStorages/cs-s3", script)
        self.assertNotIn("TestS3FSFromSpecs/cs-s3", script)
        self.assertIn('test -s "${coverage_report}"', script)
        self.assertIn('test -s "${coverage_profile}"', script)
        self.assertIn("phase_start compact_profile", script)
        self.assertIn("STORAGE_MODE: local-only", WORKFLOW)

    def test_race_ut_keeps_its_existing_storage_setup_without_the_live_s3_migration(self):
        race = (DIRECTORY / "ci.yaml").read_text()
        for variable, secret in (("endpoint", "S3ENDPOINT"), ("region", "S3REGION"), ("bucket", "S3BUCKET"),
                                 ("apikey", "S3APIKEY"), ("apisecret", "S3APISECRET")):
            with self.subTest(variable=variable):
                self.assertIn(f'{variable}=${{{{ secrets.{secret} }}}}', race)
        self.assertNotIn("ut_live_s3", race)
        self.assertNotIn("RUN_LIVE_S3", race)

    def test_skip_manifest_uploaded_for_success_and_failure(self):
        block = WORKFLOW.split("- id: skip_manifest\n", 1)[1].split("- id: upload_coverage_report\n", 1)[0]
        self.assertIn("always() && !cancelled()", block)
        self.assertIn("steps.coverage_ut.outcome == 'success' || steps.coverage_ut.outcome == 'failure'", block)
        self.assertIn("steps.skip_manifest.outputs.available == 'true'", block)
        self.assertIn("coverage_skip_manifest.py", block)
        self.assertIn("ut-coverage-skip-manifest.json", block)


if __name__ == "__main__":
    unittest.main()
