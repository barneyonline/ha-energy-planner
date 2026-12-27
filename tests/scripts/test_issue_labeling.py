"""Issue edits should only change labels owned by the form."""

from scripts.issue_labeling import changes


def test_bug_label_changes():
    issue = {
        "title": "[Bug]: example",
        "labels": ["area/ev", "area/custom", "priority/high", {"name": "status/needs-triage"}],
        "body": "### Primary affected area\r\n\r\n- Documentation\n### Installation method\nDevelopment checkout\n"
        "### Diagnostics attached?\nI cannot capture diagnostics",
    }
    result = changes(issue)
    assert result["add"] == ["area/docs", "source/dev-checkout", "status/needs-diagnostics"]
    assert result["remove"] == ["area/ev"]
    issue["labels"] = result["desired"]
    assert changes(issue)["add"] == changes(issue)["remove"] == []
    issue.update(title="[Feature]: request", body="### Area\nDocumentation")
    assert changes(issue)["remove"] == ["source/dev-checkout", "status/needs-diagnostics"]
    issue["labels"].append("automation/hal")
    assert changes(issue) is None
    assert changes({"title": "Other", "labels": []}) is None
