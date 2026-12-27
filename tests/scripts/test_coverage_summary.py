import pytest

from scripts.coverage_summary import summary


def test_summary_requires_changed_modules():
    path = "custom_components/ha_energy_planner/planner.py"
    stats = dict(covered_lines=3, num_statements=3, covered_branches=2, num_branches=2)
    report = {"files": {path: {"summary": stats}}}
    assert list(summary(report, [path, "test.py", path])) == [f"{path}: 3/3 statements, 2/2 branches"]
    with pytest.raises(KeyError):
        list(summary(report, [path.replace("planner.py", "missing.py")]))
