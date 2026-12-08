import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from scripts import run_coverage_packages


ROOT = Path(__file__).resolve().parents[1]


class CoveragePackagesTest(unittest.TestCase):
    @staticmethod
    def make_go_fixture(root):
        (root / "go.mod").write_text("module example.local/fixture\n\ngo 1.20\n")
        (root / "fixture.go").write_text("package fixture\nfunc Value() int { return 1 }\n")
        (root / "fixture_test.go").write_text(
            'package fixture\nimport ("testing"; "time")\n'
            'func TestA(t *testing.T) { time.Sleep(time.Second); if Value() != 1 { t.Fatal("bad") } }\n'
            'func TestB(t *testing.T) { time.Sleep(time.Second) }\n'
            'func TestC(t *testing.T) { time.Sleep(time.Second) }\n'
            'func TestD(t *testing.T) { time.Sleep(time.Second) }\n'
            'func TestE(t *testing.T) { time.Sleep(time.Second) }\n'
        )

    def test_scheduler_preserves_scope_diagnostics_profile_and_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "coverage.out"
            commands = []

            def execute(command, *, stderr):
                commands.append(command)
                stderr.write(b"compiler diagnostic\n")
                part = next(arg.split("=", 1)[1] for arg in command if arg.startswith("-coverprofile="))
                Path(part).write_text("mode: set\nexample/a.go:1.1,1.2 1 1\n")
                return subprocess.CompletedProcess(command, 1)

            with patch.dict(os.environ, {"COVERAGE_UT_TEST_TIMEOUT_SECONDS": "42"}):
                status = run_coverage_packages.run(["example/a", "example/b"], profile, "example/...", 7, execute)
            self.assertEqual(status, 1)
            self.assertEqual(commands[0][-2:], ["example/a", "example/b"])
            self.assertIn("-timeout=42s", commands[0])
            self.assertEqual(profile.read_text(), "mode: set\nexample/a.go:1.1,1.2 1 1\n")
            self.assertIn("compiler diagnostic", profile.with_suffix(".stderr.log").read_text())

    def test_invalid_scope_timeout_and_existing_profile_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "coverage.out"
            for packages in ([], ["p", "p"]):
                with self.subTest(packages=packages), self.assertRaises(ValueError):
                    run_coverage_packages.run(packages, profile, "p", 1)
            with patch.dict(os.environ, {"COVERAGE_UT_TEST_TIMEOUT_SECONDS": "0"}):
                with self.assertRaises(ValueError):
                    run_coverage_packages.run(["p"], profile, "p", 1)
            profile.write_text("existing")
            with self.assertRaises(ValueError):
                run_coverage_packages.run(["p"], profile, "p", 1)
            self.assertEqual(profile.read_text(), "existing")

    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_worker_launch_runs_real_go_package_past_its_idle_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            root = temp / "workspace"
            root.mkdir()
            runner = temp / "runner"
            runner.mkdir()
            self.make_go_fixture(root)
            (root / ".coverage-worker").mkdir()
            (root / ".coverage-worker/scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
            pinned = root / ".ci-workflow/scripts"
            pinned.mkdir(parents=True)
            # The actual fixed-revision wrapper delegates to this scheduler;
            # its separate compiler instrumentation is exercised with the
            # real pinned helper in the integration check.
            (pinned / "run_measured_coverage_packages.py").write_text(
                "import argparse\nfrom pathlib import Path\nfrom run_coverage_packages import run\n"
                "p=argparse.ArgumentParser()\n"
                "p.add_argument('--parallel',type=int,required=True)\n"
                "p.add_argument('--profile',type=Path,required=True)\n"
                "p.add_argument('--coverpkg',required=True)\n"
                "p.add_argument('packages',nargs='+')\n"
                "a=p.parse_args()\nraise SystemExit(run(a.packages,a.profile,a.coverpkg,a.parallel))\n")
            (pinned / "go_rebuild_metrics.py").write_text("")
            workflow = (ROOT / ".github/workflows/coverage-worker.yaml").read_text()
            preserve = workflow.split("    - name: Preserve trusted Coverage helpers outside the PR workspace\n", 1)[1]
            preserve = textwrap.dedent(preserve.split("      run: |\n", 1)[1].split("\n    - ", 1)[0])
            pinned_preserve = workflow.split("    - name: Preserve pinned Coverage measurement helpers\n", 1)[1]
            pinned_preserve = textwrap.dedent(pinned_preserve.split("      run: |\n", 1)[1].split("\n    - ", 1)[0])
            marker = '        python "$RUNNER_TEMP/coverage-workflow/run_coverage_ut.py" \\\n'
            self.assertEqual(workflow.count(marker), 1)
            launch = marker + workflow.split(marker, 1)[1].split("        coverage_runner_pid=$!\n", 1)[0]
            launch = textwrap.dedent(launch)
            self.assertEqual(launch.count("--package-idle-timeout-seconds 1200"), 1)
            launch = launch.replace("--package-idle-timeout-seconds 1200", "--package-idle-timeout-seconds 4")
            variables = '''
coverage_report="$RUNNER_TEMP/report.json"
coverage_progress="$RUNNER_TEMP/progress"
coverage_status="$RUNNER_TEMP/status.json"
timeout_diagnostics="$RUNNER_TEMP/diagnostics"
phase_timing="$RUNNER_TEMP/timing"
runner_pid_file="$RUNNER_TEMP/pid"
coverage_profile="$RUNNER_TEMP/coverage.out"
cover_pkgs=example.local/fixture
test_scope=example.local/fixture
cgo_cflags= cgo_ldflags=
COVERAGE_UT_PACKAGE_PARALLELISM=1
COVERAGE_UT_HEARTBEAT_SECONDS=0.1
COVERAGE_UT_CONSOLE_HEARTBEAT_SECONDS=60
'''
            command = preserve + "\n" + pinned_preserve + "\n" + variables + "\n" + launch + "\nwait $!\n"
            result = subprocess.run(["bash", "-ec", command], cwd=root,
                                    env={**os.environ, "GITHUB_WORKSPACE": str(root), "RUNNER_TEMP": str(runner),
                                         "CGO_ENABLED": "0", "GOPROXY": "off", "GOTOOLCHAIN": "local",
                                         "COVERAGE_UT_TEST_TIMEOUT_SECONDS": "90"},
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            status = runner / "status.json"
            report = runner / "report.json"
            profile = runner / "coverage.out"
            self.assertEqual(json.loads(status.read_text())["result"], "passed")
            events = [json.loads(line) for line in report.read_text().splitlines()]
            self.assertEqual({event.get("Test") for event in events if event.get("Action") == "pass"},
                             {None, "TestA", "TestB", "TestC", "TestD", "TestE"})
            self.assertIn("fixture.go:", profile.read_text())

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("go"), "requires Linux and Go")
    def test_legacy_launch_runs_real_go_package_past_its_idle_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            root = temp / "workspace"
            root.mkdir()
            runner = temp / "runner"
            runner.mkdir()
            self.make_go_fixture(root)
            for target in (root / ".coverage-supervisor", root / ".ci-workflow"):
                target.mkdir()
                (target / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
            scope = runner / "scope"
            scope.write_text("example.local/fixture\n")
            (runner / "embedded").write_text("")
            workflow = (ROOT / ".github/workflows/coverage-ut-pre-cutover.yaml").read_text()
            preserve = workflow.split("      - name: Preserve trusted Coverage supervisor\n", 1)[1]
            preserve = textwrap.dedent(preserve.split("        run: |\n", 1)[1].split("\n      # Import completed", 1)[0])
            marker = '          python "$RUNNER_TEMP/coverage-supervisor.py" \\\n'
            self.assertEqual(workflow.count(marker), 1)
            launch = marker + workflow.split(marker, 1)[1].split("          coverage_runner_pid=$!\n", 1)[0]
            launch = textwrap.dedent(launch)
            self.assertEqual(launch.count("--package-idle-timeout-seconds 1200"), 1)
            launch = launch.replace("--package-idle-timeout-seconds 1200", "--package-idle-timeout-seconds 4")
            variables = '''
coverage_report="$RUNNER_TEMP/report.json"
coverage_progress="$RUNNER_TEMP/progress"
coverage_status="$RUNNER_TEMP/status.json"
timeout_diagnostics="$RUNNER_TEMP/diagnostics"
phase_timing="$RUNNER_TEMP/timing"
runner_pid_file="$RUNNER_TEMP/pid"
coverage_profile="$RUNNER_TEMP/coverage.out"
scope_file="$RUNNER_TEMP/scope"
embedded_file="$RUNNER_TEMP/embedded"
cover_pkgs=example.local/fixture
cgo_cflags= cgo_ldflags=
COVERAGE_UT_PACKAGE_PARALLELISM=1
COVERAGE_UT_EMBEDDED_PACKAGE_PARALLELISM=1
COVERAGE_UT_HEARTBEAT_SECONDS=0.1
COVERAGE_UT_CONSOLE_HEARTBEAT_SECONDS=60
'''
            result = subprocess.run(["bash", "-ec", preserve + "\n" + variables + "\n" + launch + "\nwait $!\n"], cwd=root,
                                    env={**os.environ, "GITHUB_WORKSPACE": str(root), "RUNNER_TEMP": str(runner),
                                         "CGO_ENABLED": "0", "GOPROXY": "off", "GOTOOLCHAIN": "local",
                                         "COVERAGE_UT_TEST_TIMEOUT_SECONDS": "90"},
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads((runner / "status.json").read_text())["result"], "passed")
            events = [json.loads(line) for line in (runner / "report.json").read_text().splitlines()]
            self.assertEqual({e.get("Test") for e in events if e.get("Action") == "pass"},
                             {None, "TestA", "TestB", "TestC", "TestD", "TestE"})
            self.assertIn("fixture.go:", (runner / "coverage.out").read_text())


if __name__ == "__main__":
    unittest.main()
