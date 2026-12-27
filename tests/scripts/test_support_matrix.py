"""Check dispatch arguments before they become matrix entries."""

import json
import subprocess
import sys


def test_extra_compatibility_version():
    command = [sys.executable, "scripts/support_policy.py", "matrix"]
    matrix = json.loads(subprocess.check_output(command))
    assert "stable" in matrix
    assert json.loads(subprocess.check_output([*command, "--extra", "2027.1.0b1"])) == [*matrix, "2027.1.0b1"]
    assert subprocess.run([*command, "--extra", "stable; exit 0"]).returncode != 0
