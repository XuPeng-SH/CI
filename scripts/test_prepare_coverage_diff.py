from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from scripts.parse_coverage import parse_diff


SCRIPT = Path(__file__).with_name("prepare_coverage_diff.sh")


class PrepareCoverageDiffTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "source"
        self.git("init", "-q", self.repo)
        self.git("config", "user.name", "Coverage test", cwd=self.repo)
        self.git("config", "user.email", "ci@example.invalid", cwd=self.repo)
        self.write_go("func original() {}")
        last_line = self.repo / "last.go"
        last_line.write_bytes(b"package sample\n\nfunc last() int { return 1 }")
        ancestor = self.commit("ancestor")
        self.git("switch", "-qc", "target", cwd=self.repo)
        self.write_go("func targetOnly() {}")
        base = self.commit("target")
        self.git("switch", "-qc", "candidate", ancestor, cwd=self.repo)
        self.write_go("func original() {}\n\nfunc candidateOnly() {}")
        (self.repo / ".gitattributes").write_text("*.go -diff\n")
        (self.repo / "new.go").write_text("package sample\n")
        (self.repo / "binary-fixture.in").write_bytes(b"input\n\xf8\x80\n")
        (self.repo / "testdata").mkdir()
        (self.repo / "testdata/input.go").write_bytes(b"input\x00\xf8\rdata\n")
        last_line.write_text("package sample\n\nfunc last() int { return 2 }\n")
        head = self.commit("candidate")

        repos = self.root / "remotes"
        upstream = repos / "team" / "repo.git"
        upstream.parent.mkdir(parents=True)
        self.git("clone", "-q", "--bare", self.repo, upstream)
        self.git("config", "uploadpack.allowFilter", "true", cwd=upstream)
        self.git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=upstream)
        self.worktree = self.root / "checkout"
        self.git("clone", "-q", "--depth=1", "--branch=candidate", upstream.as_uri(), self.worktree)

        self.answers = {
            "pulls/42": {"head": {"sha": head}},
            f"compare/{base}...{head}?page=2&per_page=1": {
                "base_commit": {"sha": base},
                "merge_base_commit": {"sha": ancestor},
            },
        }
        self.ancestor, self.base, self.head = ancestor, base, head
        self.calls = self.root / "calls"
        self.output = self.root / "coverage.diff"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        curl = bin_dir / "curl"
        curl.write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
call = sys.argv[-1].split('/repos/team/repo/', 1)[1]
with Path(os.environ['CURL_CALLS']).open('a') as out:
    print(call, file=out)
answer = json.loads(os.environ['CURL_ANSWERS']).get(call)
if answer is None:
    sys.exit(22)
print(json.dumps(answer))
""")
        curl.chmod(0o755)
        self.env = dict(os.environ,
                        PATH=f"{bin_dir}:{os.environ['PATH']}",
                        CURL_CALLS=str(self.calls), PR_REPOSITORY="team/repo",
                        PR_NUMBER="42", PR_BASE_SHA=base, PR_HEAD_SHA=head,
                        GITHUB_API_URL="https://api.example.invalid",
                        GITHUB_SERVER_URL=repos.as_uri(), GH_TOKEN="test-token")

    def git(self, *args, cwd=None):
        proc = subprocess.run(["git", *args], cwd=cwd, check=True,
                              capture_output=True, text=True, timeout=15)
        return proc.stdout.strip()

    def write_go(self, body):
        (self.repo / "means.go").write_text(f"package sample\n\n{body}\n")

    def commit(self, message):
        self.git("add", ".", cwd=self.repo)
        self.git("commit", "-qm", message, cwd=self.repo)
        return self.git("rev-parse", "HEAD", cwd=self.repo)

    def prepare(self):
        return subprocess.run(["bash", str(SCRIPT), str(self.worktree), str(self.output)],
                              env=dict(self.env, CURL_ANSWERS=json.dumps(self.answers)),
                              capture_output=True, text=True, timeout=20)

    def test_shallow_fork_checkout_uses_fixed_merge_base_and_only_go_lines(self):
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository", cwd=self.worktree), "true")
        result = self.prepare()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), list(self.answers))
        patch = self.output.read_bytes()
        self.assertIn(b"+func candidateOnly() {}", patch)
        self.assertNotIn(b"targetOnly", patch)
        self.assertNotIn(b"binary-fixture", patch)
        self.assertIn(b"input\x00\xf8\rdata", patch)
        ignore = self.root / ".ignore"
        ignore.write_text("!*.go\n")
        modified = parse_diff(str(self.output), str(ignore))
        self.assertEqual({name: [row[0] for row in lines] for name, lines in modified.items()},
                         {"last.go": [3], "means.go": [5], "new.go": [1], "testdata/input.go": [1]})
        self.assertEqual(self.git("cat-file", "-t", self.ancestor, cwd=self.worktree), "commit")
        self.assertNotIn("test-token", (self.worktree / ".git/config").read_text())

    def test_stalled_git_connection_cannot_publish_a_diff(self):
        release = threading.Event()

        class StalledGit(BaseHTTPRequestHandler):
            def do_GET(self):
                # End the request at cleanup even if the client has aborted it.
                release.wait(8)

        with ThreadingHTTPServer(("127.0.0.1", 0), StalledGit) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                self.env.update(
                    GITHUB_SERVER_URL=f"http://127.0.0.1:{server.server_port}",
                    GIT_HTTP_LOW_SPEED_TIME="1",
                    no_proxy="127.0.0.1",
                    NO_PROXY="127.0.0.1",
                    LC_ALL="C",
                )
                result = self.prepare()
            finally:
                release.set()
                server.shutdown()
                thread.join()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Operation too slow", result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), list(self.answers))
        self.assertFalse(self.output.exists())

    def test_changed_head_does_not_publish_a_diff(self):
        self.answers["pulls/42"]["head"]["sha"] = self.base
        result = self.prepare()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("live PR head could not be verified", result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["pulls/42"])
        self.assertFalse(self.output.exists())

    def test_wrong_comparison_base_cannot_publish_a_diff(self):
        self.answers[next(key for key in self.answers if key.startswith("compare/"))]["base_commit"]["sha"] = self.head
        self.assertNotEqual(self.prepare().returncode, 0)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
