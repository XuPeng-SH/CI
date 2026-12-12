import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from scripts import coverage_cs_capacity as capacity


class PrepareKubectlTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.bin = Path(temp.name) / "bin"
        self.bin.mkdir()
        self.runner_temp = Path(temp.name) / "runner-temp"
        self.runner_temp.mkdir()
        for command in ("mktemp", "rm", "mkdir", "chmod"):
            (self.bin / command).symlink_to(shutil.which(command))
        env = patch.dict(os.environ, PATH=str(self.bin), RUNNER_TEMP=str(self.runner_temp), clear=True)
        env.start()
        self.addCleanup(env.stop)

    def command(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\nset -eu\n" + body + "\n")
        path.chmod(0o755)

    def test_existing_client_or_no_kubeconfig_needs_no_download(self):
        with patch.object(capacity.subprocess, "run") as run:
            self.assertEqual(capacity.placement_configs(), {})
            self.command("kubectl", "exit 99")
            os.environ["CS_COVERAGE_CAPACITY_KUBECONFIG_JED"] = "present"
            self.assertIn("jed", capacity.placement_configs())
            run.assert_not_called()

    def test_only_verified_client_is_used_and_failed_download_preserves_direct_sites(self):
        os.environ.update(CS_COVERAGE_CAPACITY_KUBECONFIG_JED="fixture",
                          CS_COVERAGE_CAPACITY_READ='{"mty":{"server":"https://example.invalid"}}')
        self.command("dpkg", "echo amd64")
        self.command("dpkg-deb", 'mkdir -p "$3/usr/bin"; printf client > "$3/usr/bin/kubectl"; chmod +x "$3/usr/bin/kubectl"')
        for failure in ("timeout", "checksum", None):
            with self.subTest(failure=failure):
                self.command("curl", 'exit 28' if failure == "timeout" else
                             'while [[ "$1" != "-o" ]]; do shift; done; printf package > "$2"')
                self.command("sha256sum", "exit 1" if failure == "checksum" else "read -r hash file; test -s \"$file\"")
                configs = capacity.placement_configs()
                self.assertIn("mty", configs)
                if failure:
                    self.assertNotIn("jed", configs)
                    self.assertEqual(os.environ["PATH"], str(self.bin))
                    self.assertEqual(list(self.runner_temp.iterdir()), [])
                else:
                    self.assertIn("jed", configs)
                    self.assertEqual((Path(os.environ["PATH"].split(os.pathsep)[0]) / "kubectl").read_text(), "client")
