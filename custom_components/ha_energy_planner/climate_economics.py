"""Pure paired site-energy simulation; no battery commands or vendor assumptions."""

from __future__ import annotations

from typing import Any

from .climate_inputs import finite
from .climate_models import SiteCost
from .const import CONF_GRID_EXPORT_LIMIT_KW, CONF_GRID_IMPORT_LIMIT_KW, CONF_PLANNING_INTERVAL_MINUTES
from .export_limit_policy import assumed_export_limit_watts
from .models import DecisionContext
from .planner_battery import _battery_model, self_consumption_step
from .planning_grid import slot_end


def site_cost(
    context: DecisionContext, powers: tuple[float, ...], options: dict[str, Any], *, conservative: bool = False
) -> SiteCost | None:
    """Value the same external loads and physical battery policy for each candidate."""
    if len(powers) != len(context.slots) or not context.climate_inputs.get("load_excludes_hvac"):
        return None
    if context.climate_inputs.get("battery_configured") and context.current_battery_soc_percent is None:
        return None
    battery = _battery_model(context, options)
    has_battery = context.current_battery_soc_percent is not None
    self_consumption = context.enphase_self_consumption_profile
    if has_battery and battery["capacity_kwh"] <= 0:
        return None
    stored = battery["capacity_kwh"] * float(context.current_battery_soc_percent or 0) / 100
    other_ev_kw = float(context.ev_evidence.get("ai_other_ev_kw", 0))
    total = imported = exported = hvac = 0.0
    for index, (slot, power) in enumerate(zip(context.slots, powers, strict=True)):
        end = slot.end_at or (context.slots[index + 1].valid_at if index + 1 < len(context.slots)
                              else slot_end(slot, float(options[CONF_PLANNING_INTERVAL_MINUTES])))
        duration = (end - slot.valid_at).total_seconds() / 3600
        if (duration <= 0 or duration - float(options[CONF_PLANNING_INTERVAL_MINUTES]) / 60 > 1e-6
                or index + 1 < len(context.slots) and end != context.slots[index + 1].valid_at):
            return None
        pv = (
            slot.pv_forecast_lower_kw if conservative and slot.pv_forecast_lower_kw is not None else slot.pv_forecast_kw
        )
        load = (
            slot.baseline_load_forecast_upper_kw
            if conservative and slot.baseline_load_forecast_upper_kw is not None
            else slot.baseline_load_forecast_kw
        )
        if any(finite(value) is None for value in (pv, load, slot.import_price, slot.export_price, power)):
            return None
        assert pv is not None and load is not None and slot.import_price is not None and slot.export_price is not None
        if min(pv, load, power) < 0:
            return None
        net = (load + slot.projected_ev_load_kw + other_ev_kw + power - pv) * duration
        if has_battery:
            profile = slot.planned_battery_profile or context.current_enphase_profile
            if not profile or profile not in {self_consumption, context.enphase_full_backup_profile}:
                return None
            stored, net = self_consumption_step(
                battery, stored, net, duration, discharge=profile == self_consumption,
            )
        if net / duration > float(options[CONF_GRID_IMPORT_LIMIT_KW]) or -net / duration > float(
            options[CONF_GRID_EXPORT_LIMIT_KW]
        ):
            return None
        imported += max(net, 0)
        exported_in_slot = max(-net, 0)
        if "scheduled_blocks" in context.export_limit:
            if (watts := assumed_export_limit_watts(context, slot.valid_at)) is not None:
                exported_in_slot = min(exported_in_slot, watts / 1000 * duration)
        exported += exported_in_slot
        hvac += power * duration
        total += max(net, 0) * slot.import_price - exported_in_slot * slot.export_price
    return SiteCost(total, imported, exported, hvac, stored)
