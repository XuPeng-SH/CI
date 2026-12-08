#!/usr/bin/env python3
"""Run the selected coverage packages in one bounded parallel group.

The outer run_coverage_ut.py owns the suite and package-progress deadlines.
"""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def run(packages, profile, coverpkg, parallel, execute=subprocess.run):
    if not packages or len(packages) != len(set(packages)):
        raise ValueError("coverage package scope must be nonempty and unique")
    if profile.exists():
        raise ValueError("refusing to overwrite an existing coverage profile")

    # The supervisor enforces this same overall deadline. Keep Go's own
    # deadline as a backstop, rather than aborting a package that is still
    # progressing after 20 minutes.
    timeout_seconds = int(os.environ.get("COVERAGE_UT_TEST_TIMEOUT_SECONDS", "3600"))
    if timeout_seconds <= 0:
        raise ValueError("coverage suite timeout must be positive")

    # Keep Go's compiler diagnostics out of the test JSON stream. The
    # scheduler, go test and descendants inherit the supervisor's process group.
    with tempfile.TemporaryDirectory(prefix="coverage-groups-", dir=profile.parent) as directory, \
            profile.with_suffix(".stderr.log").open("xb") as diagnostics:
        part = Path(directory) / "0.out"
        command = ["go", "test", "-mod=readonly", "-count=1", "-json", "-short", "-v",
                   "-tags", "matrixone_test", f"-timeout={timeout_seconds}s", "-p", str(parallel),
                   "-covermode=set", f"-coverprofile={part}", f"-coverpkg={coverpkg}", *packages]
        diagnostics.write(f"group=0 package_count={len(packages)}\n".encode())
        diagnostics.flush()
        result = execute(command, stderr=diagnostics)
        status = int(result.returncode != 0)
        with profile.open("xb") as output:
            output.write(b"mode: set\n")
            if not part.is_file():
                return 1
            with part.open("rb") as source:
                if source.readline() != b"mode: set\n":
                    return 1
                shutil.copyfileobj(source, output)
    return status
