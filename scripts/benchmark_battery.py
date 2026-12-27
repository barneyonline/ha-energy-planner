"""Exercise long forecast paths with divergent demand, PV and tariff spikes."""

import resource
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.ha_energy_planner.battery_export import recommendation  # noqa: E402
from custom_components.ha_energy_planner.const import DEFAULT_OPTIONS  # noqa: E402
from custom_components.ha_energy_planner.models import (  # noqa: E402
    DecisionContext,
    DecisionSlot,
    InputHealth,
    OccupancyState,
)


def benchmark(hours: int) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    slots = []
    for i in range(hours * 12):
        hour = (i // 12) % 24
        pv = 3.5 if 9 <= hour <= 15 else 0.0
        slots.append(DecisionSlot(now + timedelta(minutes=5*i), -.1 if hour < 4 else .5,
                                  1.5 if hour == 18 else .08, pv, 1.2,
                                  pv_forecast_lower_kw=pv * .7, baseline_load_forecast_upper_kw=1.5))
    home = DecisionContext(now, "benchmark", slots, 50, None, OccupancyState.OCCUPIED,
                           InputHealth.HEALTHY, current_enphase_profile="Self", enphase_self_consumption_profile="Self")
    started = perf_counter()
    result = recommendation(home, {**DEFAULT_OPTIONS, "planning_horizon_hours": hours,
                                   "enphase_battery_import_control_enabled": True,
                                   "enphase_battery_export_control_enabled": True}, [])
    print(hours, "hours", round(perf_counter()-started, 3), "seconds",
          resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, "peak RSS (KiB on Linux)",
          len(result["windows"]), "windows", flush=True)


if __name__ == "__main__":
    for length in (24, 48):
        benchmark(length)
