"""Bounded battery search over common decisions under three demand scenarios."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import pairwise
from math import ceil, floor

from .battery_export import Flow, Model, Period
from .battery_policy import MIN_GAIN, keep_profitable
from .battery_schedules import Record, ceil_minute
from .models import BatteryExportAdvice, BatteryExportWindow


@dataclass(slots=True)
class Path:
    energy: tuple[float, ...]
    cost: tuple[float, ...]
    parent: Path | None = None
    kind: str = ""
    minutes: float = 0
    purchased: bool = False
    changes: int = 0
    target: int = 0
    runs: tuple[float, ...] = ()


def _step(m: Model, p: Period, stored: float, kind: str, minutes: float) -> Flow:
    if kind != "cfg" and kind != "rbd":
        return m.flow(p, stored, minutes)
    hours = minutes / 60
    # In preservation mode solar still charges normally. Only issue a restriction
    # when the household would otherwise draw from storage.
    charge = m.charge_kw(p) if kind == "cfg" else 0.0
    after = stored + charge * hours * m.efficiency
    rest = m.flow(replace(p, hours=max(0.0, p.hours - hours)), after, 0)
    purchase = (p.net + charge) * hours * p.buy
    return rest._replace(imports=rest.imports + purchase,
                         credit_risk=rest.credit_risk + max(0, -purchase) * (1 - m.confidence))


def _choices(m: Model, ps: tuple[Period, ...], path: Path, allowed: set[str],
             detailed: bool) -> Iterator[tuple[str, int]]:
    yield "", 0
    minutes = floor(ps[0].hours * 60 + 1e-8)
    if not minutes or ps[0].wait:
        return
    power = m.charge_kw(ps[0])
    if "cfg" in allowed and power > 0 and all(
        0 < p.net + power and p.net + m.battery["max_charge_kw"] <= m.import_limit for p in ps
    ):
        room = m.battery["capacity_kwh"] - max(path.energy)
        run = min(minutes, floor(room * 60 / (power * m.efficiency) + 1e-8))
        for duration in range(run, 0 if detailed else max(0, run - 1), -1):
            yield "cfg", duration
    if ("rbd" in allowed and min(path.energy) > m.floor and
            all(0 < p.net <= m.import_limit for p in ps)):
        yield "rbd", minutes
    if "dtg" in allowed:
        run = floor(min(m.available_minutes(p, e) for p, e in zip(ps, path.energy, strict=True)) + 1e-8)
        for duration in range(run, 0 if detailed else max(0, run - 1), -1):
            yield "dtg", duration


def _gain(m: Model, baseline: Path, candidate: Path) -> tuple[float, ...]:
    # Residual inventory may carry a debit, never speculative purchase income.
    return tuple(
        ordinary_cost - cost - max(0, ordinary_energy - energy) * m.terminal
        for ordinary_cost, cost, ordinary_energy, energy in zip(
            baseline.cost, candidate.cost, baseline.energy, candidate.energy, strict=True
        )
    )


def _advance(m: Model, ps: tuple[Period, ...], path: Path, kind: str, minutes: float,
             normal: tuple[Flow, ...], target: int = 0) -> Path | None:
    """Apply identical constraints and charges during search and SOC-limited replay."""
    energy, costs, runs = [], [], []
    for p, stored, prior, base in zip(ps, path.energy, path.cost, normal, strict=True):
        run = float(minutes)
        if target:
            limit = target * m.battery["capacity_kwh"] / 100
            if kind == "cfg":
                charge = m.charge_kw(p)
                run = min(run, max(0., limit - stored) * 60 / (charge * m.efficiency))
            elif kind == "dtg":
                power = m.discharge_kw(p)
                run = min(run, max(0., stored - limit) * 60 * m.efficiency / power)
        flow = _step(m, p, stored, kind, run)
        if m.import_conflict(p, base, flow):
            return None
        risk = m.risk(p, run) if kind == "dtg" else 0.0
        energy.append(flow.stored)
        runs.append(run)
        costs.append(prior + flow.adjusted_cost(risk, base))
    return Path(tuple(energy), tuple(costs), path, kind, minutes, path.purchased or kind == "cfg",
                path.changes + int(bool(kind) and path.kind != kind), target, tuple(runs))


def _reprice(m: Model, trajectories: list[tuple[Period, ...]], path: Path, baseline: Path) -> Path:
    """Replay merged windows with one integer SOC cut-off for the entire window."""
    scale = 100 / m.battery["capacity_kwh"]
    steps = []
    following = ""
    target = 100
    for ps in reversed(trajectories):
        assert path.parent is not None
        kind = path.kind
        if kind != following or path.minutes < ps[0].hours * 60 - 1e-8:
            if kind == "cfg":
                charge = m.charge_kw(ps[0])
                end = min(path.parent.energy) + charge * path.minutes * m.efficiency / 60
                target = floor(end * scale + 1e-8)
            elif kind == "dtg":
                power = m.discharge_kw(ps[0])
                end = max(path.parent.energy) - power * path.minutes / (60 * m.efficiency)
                target = ceil(end * scale - 1e-8)
            else:
                target = 100
        steps.append((kind, path.minutes, target))
        following = kind
        path = path.parent
    ordinary = path.energy
    for ps, (kind, minutes, target) in zip(trajectories, reversed(steps), strict=True):
        normal = tuple(m.flow(p, e, 0) for p, e in zip(ps, ordinary, strict=True))
        ordinary = tuple(f.stored for f in normal)
        # Companion schedule limits are integer percentages in [5, 100].
        if target < 5:
            return baseline
        next_path = _advance(m, ps, path, kind, minutes, normal, target)
        if next_path is None:
            return baseline
        path = next_path
    return path


def _incumbent(
    m: Model, trajectories: list[tuple[Period, ...]], initial: float, allowed: set[str], operation: Record,
) -> tuple[Path, list[tuple[Period, ...]]] | None:
    """Replay the single owned schedule at its original limit, excluding sunk minutes."""
    try:
        start = datetime.fromisoformat(operation["start"])
        end = datetime.fromisoformat(operation["end"])
        kind, target = operation["schedule_type"], operation["limit"]
        start = max(start, trajectories[0][0].start)
        last = trajectories[-1][0]
        if (kind not in allowed or type(target) is not int or not 5 <= target <= 100
                or end <= start or end > last.start + timedelta(hours=last.hours)
                or end != ceil_minute(end)
                or (kind == "dtg" and target < m.battery["reserve_soc_percent"])):
            return None
    except (KeyError, ValueError, TypeError):
        return None

    size = len(trajectories[0])
    path = Path((initial,) * size, (0.,) * size)
    ordinary = path.energy
    replay = []
    for periods in trajectories:
        first = periods[0].start
        stop = first + timedelta(hours=periods[0].hours)
        cuts = [at for at in (start, end) if first < at < stop]
        for at, until in pairwise([first, *cuts, stop]):
            duration = (until - at).total_seconds() / 60
            ps = tuple(replace(p, start=at, hours=duration / 60, wait=False) for p in periods)
            active = start <= at < end
            minutes = duration if active else 0.
            if active:
                # An existing operation needs no activation delay. Check its
                # power constraints even when only part of a minute remains.
                if kind == "dtg":
                    feasible = all(m.available_minutes(p, e) > 0 for p, e in zip(ps, path.energy, strict=True))
                else:
                    power = m.battery["max_charge_kw"] if kind == "cfg" else 0.
                    actual = m.charge_kw(ps[0]) if kind == "cfg" else 0.
                    feasible = all(0 < p.net + actual and p.net + power <= m.import_limit for p in ps)
                if not feasible:
                    return None
            normal = tuple(m.flow(p, e, 0) for p, e in zip(ps, ordinary, strict=True))
            ordinary = tuple(flow.stored for flow in normal)
            trial = _advance(m, ps, path, kind if active else "", minutes, normal, target)
            if trial is None or (active and min(trial.runs) <= 1e-9):
                return None
            replay.append(ps)
            path = trial
    return path, replay


def _metered_periods(m: Model, periods: list[Period], incumbent: Record) -> list[Period]:
    """Price the remaining active leg and competing proposals on equal terms."""
    try:
        start = datetime.fromisoformat(incumbent["start"])
        end = datetime.fromisoformat(incumbent["end"])
        power = float(incumbent["observed_power_kw"])
        kind = incumbent["schedule_type"]
        ceiling = {"cfg": m.battery["max_charge_kw"], "dtg": m.power}[kind]
        if not start <= periods[0].start < end or not 0 < power < ceiling:
            return periods
    except (KeyError, ValueError, TypeError):
        return periods

    adjusted = []
    for p in periods:
        if p.start >= end:
            adjusted.append(p)
            continue
        hours = min(p.hours, (end - p.start).total_seconds() / 3600)
        adjusted.append(replace(p, hours=hours, observed_charge_kw=power if kind == "cfg" else 0.,
                                observed_discharge_kw=power if kind == "dtg" else 0.))
        if hours < p.hours:
            adjusted.append(replace(p, start=end, hours=p.hours - hours))
    return adjusted


def optimise(m: Model, periods: list[Period], initial: float, allowed: set[str],
             incumbent: Record | None = None) -> BatteryExportAdvice:
    """Retain the exact baseline and separate purchased and unpurchased alternatives."""
    capacity = m.battery["capacity_kwh"]
    if incumbent is not None and "observed_power_kw" in incumbent:
        periods = _metered_periods(m, periods, incumbent)
    trajectories: list[tuple[Period, ...]] = []
    for p in periods:
        # Mirror the supplied downside spread when no separate upper-PV series exists.
        low = replace(p, net=p.low_net_kw, inflexible_net_kw=min(p.inflexible_net_kw, p.low_net_kw))
        trajectories.append((p, replace(p, net=p.expected_net_kw), low))
    if all(a == b == c for a, b, c in trajectories):
        trajectories = [(p,) for p in periods]
    size = len(trajectories[0])
    baseline = Path((initial,) * size, (0.0,) * size)
    paths = [baseline]
    for ps in trajectories:
        normal = tuple(m.flow(p, stored, 0) for p, stored in zip(ps, baseline.energy, strict=True))
        exact = Path(tuple(f.stored for f in normal),
                     tuple(c + f.cost for c, f in zip(baseline.cost, normal, strict=True)), baseline)
        best: dict[tuple[bool, int], tuple[tuple[float, int], Path]] = {}
        for path in paths:
            for kind, minutes in _choices(m, ps, path, allowed, len(periods) <= 24 or path is baseline):
                trial = _advance(m, ps, path, kind, minutes, normal)
                if trial is None:
                    continue
                key = trial.purchased, round(100 * sum(trial.energy) / (size * capacity))
                score = min(_gain(m, exact, trial)), -trial.changes
                if key not in best or score > best[key][0]:
                    best[key] = score, trial
        baseline = exact
        paths = [baseline, *(v[1] for v in best.values())]

    def rank(path: Path) -> tuple[float, int]:
        return min(_gain(m, baseline, path)), -path.changes

    winner = _reprice(m, trajectories, max(paths, key=rank), baseline)
    alternative = max((p for p in paths if not p.purchased), key=rank)
    alternative = _reprice(m, trajectories, alternative, baseline)
    # Replenishing depleted inventory reduces its terminal debit, but only
    # actual bill savings or sales can justify paying for extra energy.
    cash_gain = min(before - after for before, after in zip(alternative.cost, winner.cost, strict=True))
    if winner.purchased and min(cash_gain, rank(winner)[0] - rank(alternative)[0]) < MIN_GAIN - 1e-10:
        winner = alternative
    incumbent_gain = 0.
    retain_owned = False
    if incumbent is not None and (owned := _incumbent(m, trajectories, initial, allowed, incumbent)):
        incumbent_gain = max(0., rank(owned[0])[0])
        if keep_profitable(incumbent_gain, rank(winner)[0]):
            winner, trajectories = owned
            retain_owned = True
    gains = _gain(m, baseline, winner)
    gain = min(gains)
    i = gains.index(gain)
    result: BatteryExportAdvice = {
        "status": "retain", "timing": "retain", "net_benefit": 0.0, "windows": [],
        "reason": "No feasible trade clears the margin after losses, solar displacement, wear and risk.",
        "baseline_cost": baseline.cost[i], "baseline_end_soc_percent": baseline.energy[i] * 100 / capacity,
        "terminal_value_per_kwh": m.terminal, "coverage_hours": sum(p.hours for p in periods),
        "current_soc_percent": initial * 100 / capacity,
        "deliverable_kwh": max(0., baseline.energy[i] - m.floor) * m.efficiency,
        "execution_blocker": "Advice only until permissions and schedule readiness are verified.",
        "realised_benefit": None,
    }
    if incumbent is not None:
        result["incumbent_gain"] = incumbent_gain
    if not retain_owned and gain < MIN_GAIN - 1e-10:
        return result
    windows = _report(m, trajectories, winner, i)
    # Use the expected grid bill in household forecasts. Degradation, terminal
    # value and risk discounts affect the decision, never the tariff bill.
    central = 1 if size > 1 else 0
    stored = initial
    bill = 0.0
    for ps in trajectories:
        normal_flow = m.flow(ps[central], stored, 0)
        stored = normal_flow.stored
        bill += normal_flow.imports - normal_flow.revenue
    result.update({
        "normal_grid_bill": bill, "planned_grid_bill": bill + sum(w["bill_delta"] for w in windows),
        "incremental_wear": sum(w["wear_delta"] for w in windows),
        "status": "planned", "timing": "now" if windows[0]["start"] == periods[0].start.isoformat() else "later",
        "windows": windows, "scenario_end_soc_percent": winner.energy[i] * 100 / capacity,
        "risk_adjusted_cost": winner.cost[i], "net_benefit": gain, "central_net_benefit": gains[central],
        "conservative_net_benefit": gains[0], "high_solar_net_benefit": gains[-1],
        "deliverable_kwh": max(0., winner.energy[i] - m.floor) * m.efficiency,
        "residual_value": max(0., winner.energy[i] - m.floor) * m.terminal,
        "reason": windows[0]["reason"],
    })
    return result


def _report(m: Model, trajectories: list[tuple[Period, ...]], winner: Path, i: int) -> list[BatteryExportWindow]:
    path = winner
    steps = []
    while path.parent is not None:
        steps.append(path)
        path = path.parent
    scale = 100 / m.battery["capacity_kwh"]
    windows: list[BatteryExportWindow] = []
    central = int(len(path.energy) > 1)
    stored = path.energy[central]
    ordinary = path.energy[i]
    for ps, step in zip(trajectories, reversed(steps), strict=True):
        kind = step.kind
        assert step.parent is not None
        p = ps[i]
        normal = m.flow(ps[central], stored, 0)
        stored = normal.stored
        base = m.flow(p, ordinary, 0)
        ordinary = base.stored
        if not windows and not kind:
            continue
        chosen = _step(m, ps[central], step.parent.energy[central], kind, step.runs[central])
        actual = _step(m, p, step.parent.energy[i], kind, step.runs[i])
        start, end = p.start.isoformat(), (p.start + timedelta(minutes=step.minutes)).isoformat()
        if kind and (not windows or windows[-1]["operation"] != kind or windows[-1]["end"] != start):
            # Directional sensors exclude concurrent PV and household flows.
            # RBD should show no battery supply despite positive home demand.
            demand = ps[central].net
            charge = m.charge_kw(p)
            direction = {"cfg": min(charge, demand + charge),
                         "dtg": m.battery_to_grid_kwh(ps[central], 60), "rbd": 0.}
            windows.append(BatteryExportWindow(
                expected_direction_kw=max(0., direction[kind]), expected_household_net_kw=demand,
                operation=kind, bill_delta=0., wear_delta=0., target_soc_percent=step.target,
                start=start, end=end, start_soc_percent=step.parent.energy[i] * scale,
                end_soc_percent=step.energy[i] * scale, floor_percent=m.floor * scale,
                grid_import_kwh=0., purchase_cost=0., battery_to_grid_kwh=0., net_grid_kw=0.,
                gross_revenue=0., net_grid_kwh=0., feed_in=p.sell, import_price=p.buy,
                battery_discharge_kw=m.discharge_kw(p) if kind == "dtg" else 0.,
                import_limit_conflict=False,
                possible_displaced_pv_credit=0., incremental_revenue=0., incremental_wear=0.,
                replacement_import_cost=0., avoided_import_cost=0., uncertainty_cost=0.,
                net_benefit=0., terminal_cost=0., confidence=m.confidence, intervals=[], interval_count=0,
                reason={"cfg": "Buy energy for later demand or sale." if p.buy >= 0 else
                        "Earn a credit while charging.", "dtg": "Sell stored energy at a premium.",
                        "rbd": "Preserve energy for a higher-value interval."}[kind]))
        # Attribute later self-consumption to the preceding operation. The
        # window deltas telescope to the limiting scenario's total gain.
        row = windows[-1]
        row["bill_delta"] += chosen.imports - normal.imports + normal.revenue - chosen.revenue
        row["wear_delta"] += chosen.wear - normal.wear
        row["incremental_wear"] += actual.wear - base.wear
        row["incremental_revenue"] += actual.revenue - base.revenue
        row["possible_displaced_pv_credit"] += base.possible_pv_credit - actual.possible_pv_credit
        risk = m.risk(p, step.runs[i]) if kind == "dtg" else 0.
        row["uncertainty_cost"] += risk + actual.credit_risk - base.credit_risk
        row["net_benefit"] += base.cost - actual.adjusted_cost(risk, base)
        hours = step.runs[i] / 60
        power = m.charge_kw(p)
        buy = min(power, p.net + power) * hours if kind == "cfg" else 0.
        extra = actual.imports - base.imports - buy * p.buy
        row["replacement_import_cost"] += max(extra, 0.)
        row["avoided_import_cost"] += max(-extra, 0.)
        if not kind:
            continue
        row["end"] = end
        row["end_soc_percent"] = step.energy[i] * scale
        # Export compatibility uses the site meter for gross revenue and
        # net energy. Only the incremental flow above baseline earns benefit.
        sale = m.net_export_kw(p) * hours if kind == "dtg" else 0.
        row["grid_import_kwh"] += buy
        row["purchase_cost"] += buy * p.buy
        if row["grid_import_kwh"]:
            row["import_price"] = row["purchase_cost"] / row["grid_import_kwh"]
        row["battery_to_grid_kwh"] += m.battery_to_grid_kwh(p, step.runs[i]) if kind == "dtg" else 0.
        row["gross_revenue"] += sale * p.sell
        row["net_grid_kwh"] += sale - buy
        if row["net_grid_kwh"] > 0:
            row["feed_in"] = row["gross_revenue"] / row["net_grid_kwh"]
        duration = (datetime.fromisoformat(end) - datetime.fromisoformat(row["start"])).total_seconds()
        row["net_grid_kw"] = row["net_grid_kwh"] * 3600 / duration
        row["interval_count"] += 1
        if len(row["intervals"]) < 12:
            row["intervals"].append(dict(start=start, end=end, feed_in=p.sell, import_price=p.buy,
                                         purchase_cost=buy * p.buy, gross_revenue=sale * p.sell,
                                         net_grid_kwh=sale - buy, incremental_wear=actual.wear - base.wear,
                                         net_benefit=base.cost - actual.adjusted_cost(risk, base)))
    debit = max(0., ordinary - winner.energy[i]) * m.terminal
    windows[-1]["terminal_cost"] = debit
    windows[-1]["net_benefit"] -= debit
    return windows
