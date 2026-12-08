import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

from scripts.coverage_failure import status_details


ROOT = Path(__file__).resolve().parents[1]


class CoverageFailureDisplayTest(unittest.TestCase):
    def run_reporting_step(self, start, end, temp, env, preamble=""):
        (temp / "coverage_failure.py").unlink(missing_ok=True)
        (temp / "coverage_failure.py").symlink_to(ROOT / "scripts/coverage_failure.py")
        workflow = (ROOT / ".github/workflows/coverage-worker.yaml").read_text()
        block = workflow.split(start, 1)[1].split(end, 1)[0]
        script = textwrap.dedent(block.split("      run: |\n", 1)[1])
        return subprocess.run(
            ["bash", "-e", "-c", preamble + script],
            env={**os.environ, "RUNNER_TEMP": str(temp), "GITHUB_OUTPUT": str(temp / "output"),
                 "GITHUB_STEP_SUMMARY": str(temp / "summary"), **env}, text=True, capture_output=True,
        )

    def run_failure_step(self, temp):
        (temp / "coverage_failure.py").unlink(missing_ok=True)
        (temp / "coverage_failure.py").symlink_to(ROOT / "scripts/coverage_failure.py")
        workflow = (ROOT / ".github/workflows/coverage-worker.yaml").read_text()
        step = workflow.split("    - name: Fail on coverage UT failure\n", 1)[1]
        step = step.split("    - name: Upload persistent tool recovery evidence\n", 1)[0]
        script = textwrap.dedent(step.split("      run: |\n", 1)[1])
        return subprocess.run(["bash", "-e", "-c", script],
                              env={**os.environ, "RUNNER_TEMP": str(temp), "GITHUB_STEP_SUMMARY": str(temp / "summary")},
                              text=True, capture_output=True, check=False)

    def test_red_step_prints_failed_test_and_reason_from_summary(self):
        package = "github.com/matrixorigin/matrixone/pkg/vm/engine/tae/db/test"
        events = [
            {"Action": "output", "Package": package, "Test": "TestDelete3", "Output":
             "\x1b[31mpanic: runtime error: invalid memory address or nil pointer dereference\n"},
            {"Action": "fail", "Package": package, "Test": "TestDelete3"},
            {"Action": "fail", "Package": package},
            {"Action": "output", "Package": "another/package", "Test": "TestAssert",
             "Output": "    a_test.go:56: Expected: committed; Actual: rolled back\n"},
            {"Action": "fail", "Package": "another/package", "Test": "TestAssert"},
        ]
        events.append({"Action": "output", "Package": "timeout/pkg", "Test": "TestSlow",
                       "Output": "panic: test timed out after 1s\n"})
        events.extend({"Action": "output", "Package": "timeout/pkg", "Output": f"stack line {i}\n"}
                      for i in range(100))
        events.append({"Action": "fail", "Package": "timeout/pkg"})
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            report = temp / "report.json"
            report.write_text("\n".join(map(json.dumps, events)) + "\n")
            (temp / "ut-coverage-status.json").write_text('{"result":"failed","reason":"command_exit"}')
            subprocess.run([sys.executable, str(ROOT / "scripts/summarize_ut_report.py"), str(report),
                            "--compact-output", str(temp / "ut-failure-compact.txt")],
                           check=True, capture_output=True, text=True)
            result = self.run_failure_step(temp)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"FAILED {package} / TestDelete3", result.stdout)
        self.assertIn("panic: runtime error: invalid memory address or nil pointer dereference", result.stdout)
        self.assertIn("a_test.go:56: Expected: committed; Actual: rolled back", result.stdout)
        self.assertNotIn(f"FAILED {package} / <package>", result.stdout)
        self.assertIn("FAILED timeout/pkg / TestSlow", result.stdout)
        self.assertIn("panic: test timed out after 1s", result.stdout)
        self.assertNotIn("\x1b", result.stdout)

    def test_red_step_preserves_named_failure_and_separate_package_panic(self):
        package = "example/pkg"
        events = [
            {"Action": "output", "Package": package, "Test": "TestAssert",
             "Output": "a_test.go:56: Expected: committed\n"},
            {"Action": "fail", "Package": package, "Test": "TestAssert"},
            {"Action": "output", "Package": package, "Output": "panic: teardown failed\n"},
            {"Action": "fail", "Package": package},
        ]
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            report = temp / "report.json"
            report.write_text("\n".join(map(json.dumps, events)) + "\n")
            subprocess.run([sys.executable, str(ROOT / "scripts/summarize_ut_report.py"), str(report),
                            "--compact-output", str(temp / "ut-failure-compact.txt")],
                           check=True, capture_output=True, text=True)
            result = self.run_failure_step(temp)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"FAILED {package} / TestAssert", result.stdout)
        self.assertIn("Expected: committed", result.stdout)
        self.assertIn(f"FAILED {package} / <package>", result.stdout)
        self.assertIn("panic: teardown failed", result.stdout)

    def test_red_step_reports_a_preparation_failure_without_a_test_report(self):
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            (temp / "ut-coverage-status.json").write_text('{"result":"failed","reason":"coverage_phase_failure"}')
            (temp / "ut-coverage-phase-failure.txt").write_text("phase=prepare_cgo status=2\nnot for the console\n")
            result = self.run_failure_step(temp)
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error title=Coverage failure::CGo build (exit 2)", result.stdout)
        self.assertNotIn("not for the console", result.stdout)

    def test_status_and_worker_annotation_use_the_same_sanitized_phase(self):
        cases = (
            (["phase=cs_s3_smoke status=1", "smoke_failed_test=TestS3FSFromSpecs/cs-s3/streaming_write",
              "smoke_location=file_service_test.go:943", "smoke_signal=deadline_exceeded"], None, False,
             "CS S3 smoke (Coverage UT did not start) (exit 1) · TestS3FSFromSpecs/cs-s3/streaming_write · "
             "file_service_test.go:943 · deadline exceeded"),
            (["phase=discover_packages status=124"], None, True,
             "Go package discovery (exit 124) · Coverage phase timed out"),
            ([], "producer_timeout", False, "Coverage UT timed out"),
            ([], {"result": "timeout", "reason": "package_no_progress"}, False,
             "Coverage package made no test progress before its deadline"),
        )
        for phase, status, timeout, expected in cases:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as folder:
                temp = Path(folder)
                if phase:
                    (temp / "ut-coverage-phase-failure.txt").write_text(
                        "\n".join(phase + ["credential-marker=secret", "smoke_location=https://secret.test"]) + "\n")
                if status == "producer_timeout":
                    child = ("import signal,sys,time; signal.signal(signal.SIGQUIT, lambda *_: sys.exit(0)); "
                             "print('{\"Action\":\"run\",\"Test\":\"TestSlow\"}', flush=True); time.sleep(30)")
                    producer = subprocess.run([
                        sys.executable, str(ROOT / "scripts/run_coverage_ut.py"),
                        "--report", str(temp / "ut-coverage-report.json"), "--progress", str(temp / "progress"),
                        "--status", str(temp / "ut-coverage-status.json"),
                        "--timeout-diagnostics", str(temp / "ut-coverage-timeout.txt"),
                        "--cwd", folder, "--timeout-seconds", "1", "--heartbeat-seconds", "1",
                        "--console-heartbeat-seconds", "1", "--", sys.executable, "-c", child,
                    ], text=True, capture_output=True, timeout=30)
                    self.assertEqual(producer.returncode, 124, producer.stderr)
                elif status:
                    (temp / "ut-coverage-status.json").write_text(json.dumps(status))
                if timeout:
                    (temp / "ut-coverage-timeout.txt").write_text("deadline")
                proc = self.run_reporting_step(
                    "    - id: coverage_status\n", "    - id: render_coverage_report\n", temp,
                    dict(COVERAGE_SITE="ruh", COVERAGE_OUTCOME="failure", BUILD_TOOLS_OUTCOME="success",
                         NODE_CACHE_OUTCOME="success", PROFILE_UPLOAD_OUTCOME="skipped", CACHE_ACCEPTANCE_OUTCOME="success"))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                payload = json.loads((temp / "ut-coverage-status.json").read_text())
                if phase:
                    self.assertEqual(payload["phase_failure"], phase)
                self.assertEqual(status_details(payload), expected)
                red = self.run_failure_step(temp)
                self.assertEqual(red.returncode, 1)
                self.assertIn(f"::error title=Coverage failure::{expected}", red.stdout)
                self.assertNotIn("credential-marker", red.stdout)

    def test_worker_annotation_falls_back_to_phase_when_status_is_unreadable(self):
        for kind in ("missing", "invalid", "oversized", "symlink"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as folder:
                temp = Path(folder)
                (temp / "ut-coverage-phase-failure.txt").write_text("phase=prepare_cgo status=2\n")
                status = temp / "ut-coverage-status.json"
                if kind == "invalid":
                    status.write_text("{")
                elif kind == "oversized":
                    status.write_text("x" * 32769)
                elif kind == "symlink":
                    target = temp / "secret"
                    target.write_text('{"result":"failed","reason":"credential-marker"}')
                    status.symlink_to(target)
                red = self.run_failure_step(temp)
                self.assertEqual(red.returncode, 1)
                self.assertIn("CGo build (exit 2)", red.stdout)
                self.assertNotIn("credential-marker", red.stdout)

        with tempfile.TemporaryDirectory() as folder:
            temp = Path(folder)
            (temp / "ut-coverage-phase-failure.txt").write_text("incomplete\n")
            (temp / "ut-coverage-status.json").write_text(json.dumps({
                "result": "timeout", "reason": "coverage_phase_deadline",
                "phase_failure": ["phase=prepare_cgo status=124"],
            }))
            red = self.run_failure_step(temp)
            self.assertEqual(red.returncode, 1)
            self.assertIn("CGo build (exit 124) · Coverage phase timed out", red.stdout)

    @unittest.skipUnless(shutil.which("jq"), "requires jq, installed on coverage runners")
    def test_status_keeps_the_first_failed_phase_and_fails_closed_on_its_own_checks(self):
        defaults = dict(COVERAGE_SITE="jed", BUILD_TOOLS_OUTCOME="success", NODE_CACHE_OUTCOME="success",
                        COVERAGE_OUTCOME="success", PROFILE_UPLOAD_OUTCOME="success", CACHE_ACCEPTANCE_OUTCOME="success")
        cases = (
            (dict(COVERAGE_SITE="shanghai", BUILD_TOOLS_OUTCOME="skipped", NODE_CACHE_OUTCOME="skipped",
                  CACHE_ACCEPTANCE_OUTCOME="skipped"),
             None, "passed", "command_exit"),
            (dict(COVERAGE_SITE="", COVERAGE_OUTCOME="skipped", BUILD_TOOLS_OUTCOME="skipped",
                  NODE_CACHE_OUTCOME="skipped", CACHE_ACCEPTANCE_OUTCOME="skipped"),
             {"result": "passed", "reason": "old_data"}, "failed", "coverage_setup_failed"),
            (dict(BUILD_TOOLS_OUTCOME="failure", COVERAGE_OUTCOME="skipped"),
             None, "failed", "runner_build_dependencies_failure"),
            (dict(NODE_CACHE_OUTCOME="failure", COVERAGE_OUTCOME="skipped", CACHE_ACCEPTANCE_OUTCOME="skipped"),
             {"result": "passed", "reason": "old_data", "elapsed_seconds": 99}, "failed", "node_cache_configuration_failure"),
            (dict(COVERAGE_OUTCOME="failure", CACHE_ACCEPTANCE_OUTCOME="skipped"),
             {"result": "failed", "reason": "command_exit"}, "failed", "command_exit"),
            (dict(COVERAGE_OUTCOME="failure", CACHE_ACCEPTANCE_OUTCOME="failure"),
             {"result": "timeout", "reason": "coverage_phase_deadline"}, "timeout", "coverage_phase_deadline"),
            (dict(COVERAGE_OUTCOME="failure"), {"result": "passed"}, "failed", "post_test_phase_failure"),
            (dict(PROFILE_UPLOAD_OUTCOME="failure", CACHE_ACCEPTANCE_OUTCOME="skipped"),
             None, "failed", "coverage_profile_artifact_upload_failure"),
            (dict(CACHE_ACCEPTANCE_OUTCOME="failure"), None, "failed", "incremental_cache_validation_failure"),
            (dict(CACHE_ACCEPTANCE_OUTCOME="skipped"), None, "failed", "incremental_cache_validation_failure"),
            ({}, {"result": "passed", "reason": "command_exit"}, "passed", "command_exit"),
        )
        for overrides, input_status, result, reason in cases:
            with self.subTest(overrides=overrides, result=result, reason=reason), tempfile.TemporaryDirectory() as folder:
                temp = Path(folder)
                path = temp / "ut-coverage-status.json"
                if input_status is not None:
                    path.write_text(json.dumps(input_status))
                proc = self.run_reporting_step("    - id: coverage_status\n", "    - id: render_coverage_report\n",
                                               temp, {**defaults, **overrides})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(path.read_text()), {"result": result, "reason": reason})
                self.assertEqual((temp / "output").read_text(), f"status={result}\n")

    def test_skip_manifest_not_built_from_missing_report_on_failed_ut(self):
        for outcome in ("failure", "success"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as folder:
                temp = Path(folder)
                proc = self.run_reporting_step("    - id: skip_manifest\n", "    - name: Upload skip comparison evidence\n",
                                               temp, dict(COVERAGE_OUTCOME=outcome),
                                               preamble="python3() { exit 86; }\n")
                self.assertEqual(proc.returncode, 0 if outcome == "failure" else 1, proc.stderr)
                self.assertFalse((temp / "output").exists())
                self.assertIn("No per-test skip evidence" if outcome == "failure" else "::error::", proc.stdout)

    def test_skip_manifest_is_still_required_and_uploaded_after_a_valid_report(self):
        workflow = (ROOT / ".github/workflows/coverage-worker.yaml").read_text()
        upload = workflow.split("    - name: Upload skip comparison evidence\n", 1)[1].split("    - id:", 1)[0]
        self.assertIn("steps.skip_manifest.outputs.available == 'true'", upload)
        self.assertIn("if-no-files-found: error", upload)
        with tempfile.TemporaryDirectory() as folder:
            temp = Path(folder)
            (temp / "ut-coverage-report.json").write_text('{"Action":"pass"}\n')
            env = dict(COVERAGE_OUTCOME="success", ACTUAL_RUNNER="test", STORAGE_MODE="cs-s3", GITHUB_WORKSPACE=folder)
            proc = self.run_reporting_step("    - id: skip_manifest\n", "    - name: Upload skip comparison evidence\n",
                                           temp, env, preamble="git() { echo test-sha; }\npython3() { return 0; }\n")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual((temp / "output").read_text(), "available=true\n")
            (temp / "output").unlink()
            proc = self.run_reporting_step("    - id: skip_manifest\n", "    - name: Upload skip comparison evidence\n",
                                           temp, env, preamble="git() { echo test-sha; }\npython3() { return 9; }\n")
            self.assertEqual(proc.returncode, 9)
            self.assertFalse((temp / "output").exists())

    def test_compact_failure_is_ready_when_optional_tool_is_interrupted(self):
        workflow = (ROOT / ".github/workflows/coverage-worker.yaml").read_text()
        step = workflow.split("    - name: Analyze and summarize failed coverage UT\n", 1)[1]
        step = step.split("    - name: Collect coverage UT runner diagnostics\n", 1)[0]
        script = textwrap.dedent(step.split("      run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            workspace = temp / "workspace"
            (workspace / ".coverage-worker").mkdir(parents=True)
            (workspace / ".coverage-worker/scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
            copy_step = "    - name: Preserve trusted Coverage helpers outside the PR workspace\n"
            source_step = "    - name: Checkout MatrixOne source\n"
            self.assertLess(workflow.index(copy_step), workflow.index(source_step))
            copy_block = workflow.split(copy_step, 1)[1].split("\n    - ", 1)[0]
            copy_cmd = textwrap.dedent(copy_block.split("      run: |\n", 1)[1].split("      env:", 1)[0])
            subprocess.run(["bash", "-ec", copy_cmd], cwd=workspace,
                           env={**os.environ, "RUNNER_TEMP": str(temp), "COVERAGE_SITE": "jed"}, check=True)
            # actions/checkout clears the root here because it has no root .git.
            shutil.rmtree(workspace)
            workspace.mkdir()
            (temp / "ut-coverage-status.json").write_text('{"result":"failed"}')
            (temp / "ut-coverage-report.json").write_text(json.dumps({
                "Action": "fail", "Package": "example/pkg", "Test": "TestFailed"
            }) + "\n")
            # Simulate termination while attempting the optional install.
            go_stub = 'go() { [[ -s "$RUNNER_TEMP/ut-failure-compact.txt" ]] || exit 97; exit 124; }\n'
            interrupted = subprocess.run(
                ["bash", "-e", "-c", go_stub + script],
                env={**os.environ, "RUNNER_TEMP": str(temp), "GITHUB_WORKSPACE": str(workspace),
                     "GITHUB_STEP_SUMMARY": str(temp / "summary.md")},
                text=True, capture_output=True, check=False,
            )
            result = self.run_failure_step(temp)
        self.assertEqual(interrupted.returncode, 124, interrupted.stderr)
        self.assertEqual(result.returncode, 1)
        self.assertIn("FAILED example/pkg / TestFailed", result.stdout)

    def test_actual_phase_producer_reports_timeouts_and_pre_report_failures(self):
        workflow = (ROOT / ".github/workflows/coverage-worker.yaml").read_text()
        step = workflow.split("    - id: coverage_ut\n", 1)[1]
        script = textwrap.dedent(step.split("      run: |\n", 1)[1].split("    - name: Print failed coverage UT", 1)[0])
        setup = script.split('cd "$GITHUB_WORKSPACE"', 1)[0]
        phases = "phase_start() {" + script.split("phase_start() {", 1)[1].split("\nphase_start discover_packages", 1)[0]
        for phase, code, display, command in (
                ("cs_s3_smoke", 7, "CS S3 smoke (Coverage UT did not start)", "phase_start cs_s3_smoke; phase_end 7; exit 7"),
                ("discover_packages", 1, "Go package discovery", "phase_start discover_packages; phase_end 1; exit 1"),
                ("prepare_cgo", 2, "CGo build", "phase_start prepare_cgo; phase_end 2; exit 2"),
                ("prepare_cgo", 124, "CGo build", "phase_start prepare_cgo; phase_end 124 30; exit 124"),
                ("cs_s3_smoke", 1, "CS S3 smoke (Coverage UT did not start)", "phase_start cs_s3_smoke; phase_end 0; exit 1"),
                ("configure_coverage", 1, "Coverage setup", "exit 1")):
            with self.subTest(phase=phase, code=code), tempfile.TemporaryDirectory() as directory:
                temp = Path(directory)
                (temp / "packages").write_text("private package error\n" * 45)
                (temp / "cgo").write_text("private linker error " + "x" * 500 + "\n")
                fixtures = ('phase_timing="$RUNNER_TEMP/timing"\n'
                            'timeout_diagnostics="$RUNNER_TEMP/timeout"\n'
                            'cgo_log="$RUNNER_TEMP/cgo"\npackage_error="$RUNNER_TEMP/packages"\n')
                failure = subprocess.run(["bash", "-ec", setup+fixtures+phases+command],
                                         env={**os.environ, "RUNNER_TEMP": str(temp)},
                                         capture_output=True, text=True, check=False)
                self.assertEqual(failure.returncode, code, failure.stderr)
                record = (temp / "ut-coverage-phase-failure.txt").read_text()
                self.assertTrue(record.startswith(f"phase={phase} status={code}\n"), record)
                red = self.run_failure_step(temp)
                self.assertEqual(red.returncode, 1)
                self.assertIn(f"::error title=Coverage failure::{display} (exit {code})", red.stdout)
                self.assertNotIn("private", red.stdout)

    def test_red_step_prefixes_and_bounds_log_output(self):
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            (temp / "ut-failure-compact.txt").write_text("::error::inert\r\n" * 30)
            result = self.run_failure_step(temp)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.count("Coverage UT: ::error::inert"), 16)
        self.assertNotIn("\r", result.stdout)
        self.assertFalse(any(line.startswith("::") for line in result.stdout.splitlines()))
