"""Summarise changed modules from the same branch-instrumented CI report."""

import json
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path


def summary(report: dict, paths: Iterable[str]) -> Iterator[str]:
    for path in sorted(set(paths)):
        if path.startswith("custom_components/ha_energy_planner/") and path.endswith(".py"):
            stats = report["files"][path]["summary"]
            yield (
                f"{path}: {stats['covered_lines']}/{stats['num_statements']} statements, "
                f"{stats['covered_branches']}/{stats['num_branches']} branches"
            )


if __name__ == "__main__":
    for message in summary(json.loads(Path("coverage.json").read_text()), sys.stdin.read().splitlines()):
        print(message)
