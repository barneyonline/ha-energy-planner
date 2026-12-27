"""Battery policy shared by the optimiser, schedules and presentation."""

from collections.abc import Mapping
from typing import Any

from .const import (
    CONF_BATTERY_CHARGE,
    CONF_BATTERY_DISCHARGE,
    CONF_BATTERY_PRESERVE,
    CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED,
    CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_GRID_HEADROOM,
    CONF_GRID_IMPORT_LIMIT_KW,
)

MIN_GAIN = 0.05
LABEL = {"cfg": "Battery import", "rbd": "Battery preservation", "dtg": "Battery export"}
PLANNED = {"cfg": "import_planned", "rbd": "preservation_planned", "dtg": "export_planned"}
OBSERVED = {"cfg": "importing", "rbd": "preserving", "dtg": "exporting"}
SWITCH = {
    "cfg": "charge_from_grid_schedule",
    "dtg": "discharge_to_grid_schedule",
    "rbd": "restrict_battery_discharge_schedule",
}
POWER = {"cfg": "battery_power_from_grid", "dtg": "battery_power_to_grid", "rbd": "battery_power_to_home"}


def enabled(options: Mapping[str, Any]) -> bool:
    return (options.get(CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED) is True
            or options.get(CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED) is True)


def strategies(options: Mapping[str, Any], *, execute: bool) -> set[str]:
    allowed = set()
    if options.get(CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED) is True:
        if not execute or options.get(CONF_BATTERY_CHARGE) is True:
            allowed.add("cfg")
        if not execute or options.get(CONF_BATTERY_PRESERVE) is True:
            allowed.add("rbd")
    if options.get(CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED) is True and (
        not execute or (options.get(CONF_BATTERY_DISCHARGE) is True
                        and options.get(CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED) is True)
    ):
        allowed.add("dtg")
    return allowed


def joint_planning(options: Mapping[str, Any], evidence: Mapping[str, Any]) -> bool:
    """Joint pricing assumes Self-Consumption for imports or managed schedules."""
    return "cfg" in strategies(options, execute=False) or bool(evidence.get("schedule_ready"))


def planning_limit(options: Mapping[str, Any], shared: float | None = None) -> float:
    """Apply the buffer once, after choosing the strictest physical limit."""
    limit = float(options.get(CONF_GRID_IMPORT_LIMIT_KW, 0))
    if shared is not None:
        limit = min(shared, limit)
    if enabled(options):
        limit *= max(0.0, min(1.0, 1 - float(options.get(CONF_GRID_HEADROOM, 10)) / 100))
    return limit


def keep_profitable(incumbent_gain: float, proposed_gain: float) -> bool:
    """Replace a profitable schedule only when the additional gain clears the margin."""
    return incumbent_gain > 1e-10 and proposed_gain < incumbent_gain + MIN_GAIN - 1e-10
