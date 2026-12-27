"""Compute label changes from an issue form without network access."""

import json
import sys

AREAS = {
    "Configuration, setup, or entities": "area/configuration",
    "Energy tariffs, load, battery, or core planning": "area/energy",
    "Solar forecast, weather, or forecast confidence": "area/solar-forecast",
    "EV charging or trip history": "area/ev",
    "Climate control, presence, or thermal model": "area/climate",
    "Enphase profile or battery mode control": "area/enphase",
    "AI advisory service": "area/ai",
    "HAEO optimizer integration": "area/haeo",
    "Diagnostics, repairs, or logs": "area/diagnostics",
    "Documentation": "area/docs",
    "Developer workflow / repository tooling": "area/tooling",
}
SOURCES = {
    "Manual install in custom_components": "source/manual-install",
    "Development checkout": "source/dev-checkout",
}


def fields(body: str) -> dict[str, str]:
    result = {}
    heading = None
    for raw in body.splitlines():
        if raw.startswith("### "):
            heading = raw[4:].strip()
            continue
        value = raw.strip().removeprefix("- ").strip()
        if heading and value and value != "_No response_" and not value.startswith("<!--"):
            result.setdefault(heading, value)
            heading = None
    return result


def changes(issue: dict) -> dict[str, list[str]] | None:
    existing = {item if isinstance(item, str) else item["name"] for item in issue["labels"]}
    title = issue.get("title") or ""
    if "automation/hal" in existing or not title.startswith(("[Bug]:", "[Feature]:")):
        return None
    answers = fields(issue.get("body") or "")
    bug = title.startswith("[Bug]:")
    desired = {"status/needs-triage"}
    area = answers.get("Primary affected area" if bug else "Area")
    if area in AREAS:
        desired.add(AREAS[area])
    if bug:
        source = answers.get("Installation method")
        if source in SOURCES:
            desired.add(SOURCES[source])
        if answers.get("Diagnostics attached?") in {"Not yet, but I can upload them", "I cannot capture diagnostics"}:
            desired.add("status/needs-diagnostics")
    managed = {*AREAS.values(), *SOURCES.values(), "status/needs-triage", "status/needs-diagnostics"}
    return {
        "desired": sorted(desired),
        "add": sorted(desired - existing),
        "remove": sorted((existing & managed) - desired),
    }


if __name__ == "__main__":
    print(json.dumps(changes(json.load(sys.stdin))))
