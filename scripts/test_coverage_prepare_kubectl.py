import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("coverage_prepare_kubectl.sh")


class PrepareKubectlTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.runner_temp = root / "runner-temp"
        self.runner_temp.mkdir()
        for command in ("mktemp", "rm"):
            (self.bin / command).symlink_to(shutil.which(command))
        self.env = {"PATH": str(self.bin), "RUNNER_TEMP": str(self.runner_temp)}

    def command(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\nset -eu\n" + body + "\n")
        path.chmod(0o755)

    def prepare(self):
        return subprocess.run(["/bin/bash", str(SCRIPT)], env=self.env,
                              text=True, capture_output=True)

    def test_existing_client_or_no_kubeconfig_needs_no_download(self):
        self.command("curl", "exit 99")
        self.assertEqual(self.prepare().returncode, 0)
        self.command("kubectl", "exit 99")
        self.env["CS_COVERAGE_CAPACITY_KUBECONFIG_JED"] = "present"
        result = self.prepare()
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        self.assertEqual(list(self.runner_temp.iterdir()), [])

    def test_checksum_failure_removes_the_incomplete_install(self):
        self.env["CS_COVERAGE_CAPACITY_KUBECONFIG_JED"] = "present"
        self.env["CHECKSUM_REACHED"] = str(self.runner_temp.parent / "checksum-reached")
        self.command("dpkg", "echo amd64")
        self.command("curl", 'while [[ "$1" != "-o" ]]; do shift; done; printf corrupted > "$2"')
        self.command("sha256sum", 'printf checked > "$CHECKSUM_REACHED"; exit 1')
        result = self.prepare()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(Path(self.env["CHECKSUM_REACHED"]).read_text(), "checked")
        self.assertEqual(list(self.runner_temp.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
