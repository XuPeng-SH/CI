import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).with_name("run_coverage_ut.py")
sys.path.insert(0, str(SCRIPT.parent))
import run_coverage_ut


class RunCoverageUTTest(unittest.TestCase):
    def run_wrapper(self, child_source: str, timeout: int = 5, extra_env=None, pid_file=None, package_idle=None):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        root = Path(directory)
        report = root / "report.json"
        progress = root / "progress.txt"
        status = root / "status.json"
        timeout_diagnostics = root / "timeout.txt"
        timing = root / "timing.txt"
        pid_file = pid_file or root / "runner.pid.json"
        command = [
            sys.executable,
            "-u",
            "-c",
            textwrap.dedent(child_source),
        ]
        env = os.environ.copy()
        env.update(extra_env or {})
        idle_args = [] if package_idle is None else ["--package-idle-timeout-seconds", str(package_idle)]
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--report",
                str(report),
                "--progress",
                str(progress),
                "--status",
                str(status),
                "--timeout-diagnostics",
                str(timeout_diagnostics),
                "--phase-timing",
                str(timing),
                "--pid-file",
                str(pid_file),
                "--timeout-seconds",
                str(timeout),
                "--heartbeat-seconds",
                "0.05",
                *idle_args,
                "--",
                *command,
            ],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        return result, report, progress, status, timeout_diagnostics, timing, pid_file

    def test_package_progress_ignores_output_and_forgets_finished_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report"
            progress = run_coverage_ut.Progress()

            def write(events, now):
                with report.open("a") as target:
                    for event in events:
                        target.write(json.dumps(event) + "\n")
                progress.consume(report, now)

            write([{"Action": "start", "Package": "stuck"},
                   {"Action": "run", "Package": "stuck", "Test": "TestStuck"}], 10)
            write([None, [], {"Action": "start", "Package": "active"},
                   {"Action": "output", "Package": "stuck", "Test": "TestStuck"}], 15)
            self.assertEqual(progress.stalled_package(21, 10)["package"], "stuck")
            write([{"Action": "pass", "Package": "stuck", "Test": "TestStuck"},
                   {"Action": "pass", "Package": "stuck"},
                   {"Action": "run", "Package": "active", "Test": "TestNext"}], 21)
            self.assertEqual(progress.active_packages.keys(), {"active"})
            self.assertIsNone(progress.stalled_package(30, 10))
            self.assertEqual(progress.stalled_package(31, 10)["last_test"], "TestNext")

    def test_sequential_test_progress_can_exceed_the_idle_limit(self):
        result, _report, _progress, status, _diagnostics, _timing, _pid_file = self.run_wrapper(
            """
            import json, time
            print(json.dumps({'Action': 'start', 'Package': 'pkg/active'}), flush=True)
            for n in range(5):
                print(json.dumps({'Action': 'run', 'Package': 'pkg/active', 'Test': f'Test{n}'}), flush=True)
                time.sleep(0.5)
                print(json.dumps({'Action': 'pass', 'Package': 'pkg/active', 'Test': f'Test{n}'}), flush=True)
            print(json.dumps({'Action': 'pass', 'Package': 'pkg/active'}), flush=True)
            """, timeout=8, package_idle=2,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(status.read_text())["result"], "passed")

    def test_noisy_stalled_package_is_not_hidden_by_other_package_progress(self):
        result, _report, _progress, status, diagnostics, _timing, pid_file = self.run_wrapper(
            """
            import json, signal, sys, time
            signal.signal(signal.SIGQUIT, lambda *_: sys.exit(0))
            print(json.dumps({'Action': 'run', 'Package': 'pkg/stuck', 'Test': 'TestStuck'}), flush=True)
            for n in range(100):
                print(json.dumps({'Action': 'output', 'Package': 'pkg/stuck', 'Test': 'TestStuck'}), flush=True)
                print(json.dumps({'Action': 'run', 'Package': 'pkg/active', 'Test': f'Test{n}'}), flush=True)
                time.sleep(0.1)
            """, timeout=5, package_idle=1,
        )
        self.assertEqual(result.returncode, 124, result.stderr)
        data = json.loads(status.read_text())
        self.assertEqual(data["reason"], "package_no_progress")
        self.assertEqual(data["stalled_package"]["package"], "pkg/stuck")
        self.assertEqual(data["stalled_package"]["last_test"], "TestStuck")
        self.assertIn("stalled_package=pkg/stuck", diagnostics.read_text())
        self.assertFalse(pid_file.exists())

    def test_overall_deadline_still_bounds_continuously_progressing_tests(self):
        result, _report, _progress, status, _diagnostics, _timing, _pid_file = self.run_wrapper(
            """
            import json, signal, sys, time
            signal.signal(signal.SIGQUIT, lambda *_: sys.exit(0))
            for n in range(100):
                print(json.dumps({'Action': 'run', 'Package': 'pkg/active', 'Test': f'Test{n}'}), flush=True)
                time.sleep(0.1)
            """, timeout=1, package_idle=2,
        )
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertEqual(json.loads(status.read_text())["reason"], "internal_deadline")

    def test_pid_file_failure_cleans_started_process_group(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        root = Path(directory)
        blocked_pid_file = Path("/proc") / f"codex-coverage-pid-{os.getpid()}"
        grandchild_pid_file = root / "grandchild.pid"
        child_source = textwrap.dedent(
            """
            import json
            import os
            import signal
            import subprocess
            import sys
            import time
            grandchild = subprocess.Popen([
                sys.executable,
                '-c',
                'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)',
            ])
            with open(os.environ['GRANDCHILD_PID_FILE'], 'w') as stream:
                stream.write(str(grandchild.pid))
            print(json.dumps({'Action': 'run', 'Package': 'pkg/leak', 'Test': 'TestLeak'}), flush=True)
            time.sleep(30)
            """
        )
        report = root / "report.json"
        progress = root / "progress.txt"
        status = root / "status.json"
        timeout_diagnostics = root / "timeout.txt"
        timing = root / "timing.txt"
        args = run_coverage_ut.parse_args(
            [
                "--report",
                str(report),
                "--progress",
                str(progress),
                "--status",
                str(status),
                "--timeout-diagnostics",
                str(timeout_diagnostics),
                "--phase-timing",
                str(timing),
                "--pid-file",
                str(blocked_pid_file),
                "--timeout-seconds",
                "5",
                "--",
                sys.executable,
                "-u",
                "-c",
                child_source,
            ]
        )
        original_write_json = run_coverage_ut.write_json

        def fail_pid_publication(path, value):
            if path == args.pid_file:
                # Let the child publish its grandchild PID before simulating
                # the disk/permission failure in the ownership record.
                time.sleep(0.2)
                raise OSError("simulated pid-file I/O failure")
            return original_write_json(path, value)

        run_coverage_ut.write_json = fail_pid_publication
        old_grandchild_pid_file = os.environ.get("GRANDCHILD_PID_FILE")
        os.environ["GRANDCHILD_PID_FILE"] = str(grandchild_pid_file)
        try:
            with self.assertRaises(OSError):
                run_coverage_ut.run(args)
        finally:
            run_coverage_ut.write_json = original_write_json
            if old_grandchild_pid_file is None:
                os.environ.pop("GRANDCHILD_PID_FILE", None)
            else:
                os.environ["GRANDCHILD_PID_FILE"] = old_grandchild_pid_file
        grandchild_pid = int(grandchild_pid_file.read_text())
        for _ in range(100):
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                break
            try:
                state = Path(f"/proc/{grandchild_pid}/stat").read_text().split()[2]
            except FileNotFoundError:
                break
            if state == "Z":
                break
            time.sleep(0.05)
        else:
            self.fail(f"grandchild {grandchild_pid} survived pid-file failure cleanup")
        try:
            os.kill(grandchild_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def test_timeout_diagnostic_failure_cleans_the_running_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child_pid = root / "child.pid"
            pid_file = root / "runner.pid.json"
            child = (
                "import json,os,pathlib,sys,time; "
                "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
                "print(json.dumps({'Action':'run','Package':'p','Test':'TestStuck'}),flush=True); "
                "time.sleep(30)"
            )
            args = run_coverage_ut.parse_args([
                "--report", str(root / "report"), "--progress", str(root / "progress"),
                "--status", str(root / "status"), "--timeout-diagnostics", str(root / "diagnostics"),
                "--pid-file", str(pid_file), "--timeout-seconds", "1", "--heartbeat-seconds", "0.05",
                "--", sys.executable, "-u", "-c", child, str(child_pid),
            ])
            with patch.object(run_coverage_ut, "dump_timeout_diagnostics", side_effect=OSError("diagnostic write failed")):
                with self.assertRaisesRegex(OSError, "diagnostic write failed"):
                    run_coverage_ut.run(args)
            self.assertFalse(pid_file.exists())
            with self.assertRaises(ProcessLookupError):
                os.kill(int(child_pid.read_text()), 0)

    def test_cleanup_failure_keeps_process_group_record_for_parent_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "runner.pid.json"
            pid_file.write_text('{"process_group_id": 123}')
            process = Mock()
            process.poll.return_value = None
            process.wait.side_effect = subprocess.TimeoutExpired("coverage", 5)
            with patch.object(run_coverage_ut, "signal_group"), \
                    patch.object(run_coverage_ut, "process_group_exists", return_value=False):
                with self.assertRaisesRegex(OSError, "did not exit"):
                    run_coverage_ut.cleanup_process_group(process, 123, pid_file)
            self.assertTrue(pid_file.exists())

    def test_success_records_last_test_and_status(self):
        result, report, progress, status, timeout_diagnostics, timing, pid_file = self.run_wrapper(
            """
            import json
            print(json.dumps({'Action': 'run', 'Package': 'pkg/a', 'Test': 'TestFast'}), flush=True)
            print(json.dumps({'Action': 'pass', 'Package': 'pkg/a', 'Test': 'TestFast', 'Elapsed': 0.2}), flush=True)
            """
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(status.read_text())["result"], "passed")
        self.assertIn("test=TestFast", progress.read_text())
        self.assertIn("phase=coverage_ut status=passed", timing.read_text())
        self.assertFalse(timeout_diagnostics.exists())
        self.assertFalse(pid_file.exists())
        self.assertTrue(report.exists())

    def test_timeout_saves_reason_and_progress_before_killing_group(self):
        result, report, progress, status, timeout_diagnostics, timing, pid_file = self.run_wrapper(
            """
            import json
            import time
            print(json.dumps({'Action': 'run', 'Package': 'pkg/stuck', 'Test': 'TestWait'}), flush=True)
            time.sleep(30)
            """,
            timeout=1,
        )
        self.assertEqual(result.returncode, 124, result.stderr)
        status_data = json.loads(status.read_text())
        self.assertEqual(status_data["result"], "timeout")
        self.assertEqual(status_data["reason"], "internal_deadline")
        self.assertIn("package=pkg/stuck", progress.read_text())
        timeout_text = timeout_diagnostics.read_text()
        self.assertIn("TestWait", timeout_text)
        self.assertIn("coverage_process_pid=", timeout_text)
        self.assertIn("phase=coverage_ut status=timeout", timing.read_text())
        self.assertFalse(pid_file.exists())
        self.assertTrue(report.exists())

    def test_failed_command_keeps_exit_reason_distinct_from_timeout(self):
        result, _report, _progress, status, _timeout_diagnostics, timing, pid_file = self.run_wrapper(
            """
            import json
            print(json.dumps({'Action': 'fail', 'Package': 'pkg/fail', 'Test': 'TestBroken'}), flush=True)
            raise SystemExit(17)
            """
        )
        self.assertEqual(result.returncode, 17, result.stderr)
        status_data = json.loads(status.read_text())
        self.assertEqual(status_data["result"], "failed")
        self.assertEqual(status_data["reason"], "command_exit")
        self.assertIn("phase=coverage_ut status=failed", timing.read_text())
        self.assertFalse(pid_file.exists())

    def test_failed_command_cleans_grandchild_after_group_leader_exits(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        grandchild_pid_file = Path(directory) / "grandchild.pid"
        result, _report, _progress, status, _timeout_diagnostics, _timing, runner_pid_file = self.run_wrapper(
            """
            import json
            import os
            import subprocess
            import sys
            grandchild = subprocess.Popen([
                sys.executable,
                '-c',
                'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)',
            ])
            with open(os.environ['GRANDCHILD_PID_FILE'], 'w') as stream:
                stream.write(str(grandchild.pid))
            print(json.dumps({'Action': 'fail', 'Package': 'pkg/child', 'Test': 'TestChild'}), flush=True)
            raise SystemExit(17)
            """,
            extra_env={"GRANDCHILD_PID_FILE": str(grandchild_pid_file)},
        )
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(json.loads(status.read_text())["result"], "failed")
        self.assertFalse(runner_pid_file.exists())
        grandchild_pid = int(grandchild_pid_file.read_text())
        for _ in range(100):
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                break
            try:
                state = Path(f"/proc/{grandchild_pid}/stat").read_text().split()[2]
            except FileNotFoundError:
                break
            if state == "Z":
                break
            time.sleep(0.05)
        else:
            self.fail(f"grandchild {grandchild_pid} survived failed-command cleanup")
        try:
            os.kill(grandchild_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def test_timeout_kills_grandchild_after_group_leader_exits(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        grandchild_pid_file = Path(directory) / "grandchild.pid"
        result, _report, _progress, status, _timeout_diagnostics, _timing, runner_pid_file = self.run_wrapper(
            """
            import json
            import os
            import signal
            import subprocess
            import sys
            import time
            grandchild = subprocess.Popen([
                sys.executable,
                '-c',
                'import signal,time; signal.signal(signal.SIGQUIT, signal.SIG_IGN); signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)',
            ])
            with open(os.environ['GRANDCHILD_PID_FILE'], 'w') as stream:
                stream.write(str(grandchild.pid))
            print(json.dumps({'Action': 'run', 'Package': 'pkg/child', 'Test': 'TestChild'}), flush=True)
            time.sleep(30)
            """,
            timeout=1,
            extra_env={"GRANDCHILD_PID_FILE": str(grandchild_pid_file)},
        )
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertEqual(json.loads(status.read_text())["result"], "timeout")
        self.assertFalse(runner_pid_file.exists())
        grandchild_pid = int(grandchild_pid_file.read_text())
        for _ in range(100):
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                break
            try:
                state = Path(f"/proc/{grandchild_pid}/stat").read_text().split()[2]
            except FileNotFoundError:
                break
            if state == "Z":
                break
            time.sleep(0.05)
        else:
            self.fail(f"grandchild {grandchild_pid} survived process-group cleanup")
        try:
            os.kill(grandchild_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


if __name__ == "__main__":
    unittest.main()
