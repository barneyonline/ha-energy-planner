#!/usr/bin/env python3
"""Resolve release validation versions from hacs.json and pyproject.toml."""

from __future__ import annotations

import argparse
import json
import re
import tomllib
from pathlib import Path


def support_policy(root: Path) -> dict[str, object]:
    minimum = json.loads((root / "hacs.json").read_text())["homeassistant"]
    policy = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["energy-planner"]["support"]
    baseline = policy["baseline"]
    versions = list(dict.fromkeys([minimum, *policy["previous"], baseline]))
    return {
        **policy,
        "minimum": minimum,
        "matrix": [*versions, "stable"],
        "versions": versions,
        "image": f"ghcr.io/home-assistant/home-assistant:{minimum}",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("field", choices=["minimum", "baseline", "matrix", "versions", "image", "mypy", "ruff"])
    parser.add_argument("--extra", default="")
    args = parser.parse_args()
    if args.extra and not re.fullmatch(r"20[0-9]{2}\.[0-9]{1,2}\.[0-9]+(?:b[0-9]+)?", args.extra):
        parser.error("Expected a Home Assistant release or beta version")
    value = support_policy(Path(__file__).resolve().parents[1])[args.field]
    if isinstance(value, list) and args.extra and args.extra not in value:
        value.append(args.extra)
    print(json.dumps(value) if isinstance(value, list) else value)
