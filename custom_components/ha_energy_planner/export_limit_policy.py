"""Pure, timestamped tariff policy for independent zero-export control."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from math import isfinite
from operator import itemgetter
from sys import float_info
from typing import Any, NamedTuple, NotRequired, TypedDict

from .const import CONF_MIN_TARIFF_CONFIDENCE, CONF_PRICE_FRESHNESS_MINUTES
from .forecasts import (
    TARIFF_END_KEYS,
    _amber_half_hour_start,
    _declared_interval_minutes,
    _flatten_item,
    _forecast_item_unit,
    _forecast_items_from_canonical,
    _tariff_row_durations,
    _utc_forecast_time,
    _with_canonical_keys,
    cacheable_tariff_snapshot,
    normalize_scalar_value,
    tariff_snapshot_matches,
    tariff_source_attributes,
)
from .models import ActionAsset, ActionKind, DecisionContext, DecisionSlot, PlanAction
from .planner_values import parse_datetime
from .planning_grid import next_battery_trade
from .safety import is_restored_state

EXPORT_ASSET = "enphase_export_limit"
GATEWAY_UNVERIFIED = "export_limit_gateway_identity_unavailable"
PRICE_KEYS = ("export_price", "feed_in_price", "per_kwh", "price", "value")
START_KEYS = ("start_time", "period_start", "valid_at", "datetime", "from", "time", "date", "nem_time")
BLOCK_DURATION = timedelta(minutes=30)
_LAST_INFERRED_BLOCK_START = datetime.max.replace(tzinfo=UTC) - BLOCK_DURATION


READBACK_MAX_AGE = timedelta(minutes=10)
EXPORT_LIMIT_UNCONFIRMED = "export_limit_unconfirmed"


def confirmed_setting_label(feedback: dict[str, Any]) -> str:
    """Display the confirmed setting independently of pending commands."""
    if "watts" not in feedback:
        return "Unknown"
    watts = feedback["watts"]
    return "Disabled" if watts is None else f"Enabled — {watts} W"


def export_state_unavailable(state: Any) -> bool:
    """Only live tariffs, selectors and gateway reports can authorize export."""
    return state is None or state.state in {"unknown", "unavailable"} or is_restored_state(state)


def confirmed_feedback(state: Any, now: datetime) -> tuple[dict[str, Any], str | None]:
    """Validate the public Enphase sensor contract without importing its internals."""
    if export_state_unavailable(state):
        return {}, "export_limit_entity_unavailable"
    attributes = state.attributes
    readback: Any = attributes.get("last_successful_readback")
    if readback is None:
        return {}, "export_limit_entity_unavailable"
    if type(readback) not in (int, float) or not -float_info.max <= readback <= float_info.max:
        return {}, "export_limit_readback_invalid"
    age = now.timestamp() - readback
    watts = attributes.get("confirmed_watts")
    slew: Any = attributes.get("slew_rate")
    if (
        type(slew) not in (int, float)
        or not 0 < slew <= float_info.max
        or round(slew, 2) != slew
        or type(attributes.get("pending")) is not bool
        or (watts is not None and (type(watts) is not int or not 0 <= watts <= 100000))
        or state.state not in {"disabled", "zero_export", "limited", "pending", "unconfirmed"}
        or (state.state == "zero_export" and watts != 0)
        or (state.state == "limited" and (watts is None or watts <= 0))
        or (state.state == "disabled" and watts is not None)
        or (state.state == "pending" and attributes["pending"] is not True)
        or (state.state == "unconfirmed" and attributes["pending"] is not True)
    ):
        return {}, "export_limit_unsupported"
    result = {
        "watts": watts,
        "slew_rate": slew,
        "state": state.state,
        "pending": attributes["pending"],
        "requested_watts": attributes.get("requested_watts"),
        "requested_action": attributes.get("requested_action"),
        "requested_at": attributes.get("pending_requested_at"),
        "request_status": attributes.get("request_status"),
        "last_readback": readback,
    }
    if "gateway_identity" in attributes or "gateway_identity_verified" in attributes:
        gateway = attributes.get("gateway_identity")
        if (attributes.get("gateway_identity_verified") is not True
                or not isinstance(gateway, str) or len(gateway) != 64
                or any(char not in "0123456789abcdef" for char in gateway)):
            return result, GATEWAY_UNVERIFIED
        result["gateway_identity"] = gateway
    if not 0 <= age <= READBACK_MAX_AGE.total_seconds():
        return result, "export_limit_readback_stale"
    return result, None


def aware_time(value: Any) -> datetime | None:
    """Reject ambiguous local timestamps, retaining absolute UTC instants."""
    result = parse_datetime(value)
    try:
        return _utc_forecast_time(result) if result is not None and result.tzinfo is not None else None
    except Exception:  # noqa: BLE001 - provider timezone hooks can fail during UTC conversion.
        return None


def block_time(value: Any) -> datetime:
    """Read an already validated interval timestamp."""
    result = aware_time(value)
    assert result is not None
    return result


def _tariff_confidence(attributes: dict[str, Any]) -> float | None:
    """Accept the input layer's fraction/percentage fields, failing closed on invalid evidence."""
    for key in ("confidence", "confidence_percent", "forecast_confidence", "forecast_confidence_percent"):
        if key not in attributes:
            continue
        value = attributes[key]
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not isfinite(number) or not 0 <= number <= 100:
            return None
        return number / 100 if number > 1 else number
    return 1.0


def _half_hour_start(start: datetime, end: datetime | None, item: dict[str, Any]) -> datetime:
    """Translate Amber's declared half-hour first-second start to a half-open block."""
    return _amber_half_hour_start(start, end, item)


@dataclass(frozen=True, slots=True)
class ExportTariffSource:
    """Validated rows and the metadata needed to check them at sampling time."""

    updated_at: datetime | None
    confidence: float | None
    rows: list[tuple[datetime, datetime, float]]
    issue: str | None


@dataclass(slots=True)
class ExportTariffCache:
    """Retain one detached tariff payload for repeated preflight reports."""

    _snapshot: dict[str, Any] | None = None
    _updated_at: datetime | None = None
    _source: ExportTariffSource | None = None

    def _clear(self) -> None:
        self._snapshot = None
        self._updated_at = None
        self._source = None

    def blocks(self, state: Any, now: datetime, options: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
        """Reuse validation while checking current freshness and payload mutations."""
        if export_state_unavailable(state):
            self._clear()
            return [], "export_tariff_unavailable"
        raw_attributes = tariff_source_attributes(state.attributes or {})
        updated_at = aware_time(state.last_updated)
        if (self._source is not None and self._snapshot is not None and self._updated_at == updated_at
                and tariff_snapshot_matches(raw_attributes, self._snapshot, acyclic_snapshot=True)):
            return tariff_blocks_from_source(self._source, now, options)
        # Drop the previous payload when a new one cannot be cached.
        self._clear()
        attributes = _with_canonical_keys(raw_attributes)
        issued_at, confidence = _tariff_metadata(attributes, state.last_updated)
        if issue := _tariff_metadata_issue(issued_at, confidence, now, options):
            return [], issue
        source = _validated_tariff_source(raw_attributes, attributes, issued_at, confidence)
        snapshot = cacheable_tariff_snapshot(raw_attributes)
        if snapshot is not None:
            self._source = source
            self._snapshot = snapshot
            self._updated_at = updated_at
        return _select_tariff_blocks(source, now)


def parse_export_tariff(raw_attributes: dict[str, Any], last_updated: datetime) -> ExportTariffSource:
    """Normalize and validate a detached export tariff payload."""
    attributes = _with_canonical_keys(raw_attributes)
    issued_at, confidence = _tariff_metadata(attributes, last_updated)
    return _validated_tariff_source(raw_attributes, attributes, issued_at, confidence)


def _tariff_metadata(attributes: dict[str, Any], last_updated: datetime) -> tuple[datetime | None, float | None]:
    return _tariff_issued_at(attributes, last_updated), _tariff_confidence(attributes)


def export_tariff_issued_at(attributes: Mapping[str, Any], last_updated: datetime | None = None) -> datetime | None:
    """Resolve the provider's issue time, falling back to the HA update instant."""
    return _tariff_issued_at(_with_canonical_keys(dict(attributes)), last_updated)


def _tariff_issued_at(attributes: dict[str, Any], last_updated: datetime | None) -> datetime | None:
    return aware_time(attributes.get("issued_at") or attributes.get("last_updated") or last_updated)


def _validated_tariff_source(
    raw_attributes: dict[str, Any], attributes: dict[str, Any], issued_at: datetime | None, confidence: float | None,
) -> ExportTariffSource:
    rows, issue = _parse_blocks(attributes, raw_attributes)
    return ExportTariffSource(issued_at, confidence, rows, issue)


def tariff_blocks(
    state: Any, now: datetime, options: dict[str, Any],
) -> tuple[list[dict[str, Any]], str | None]:
    """Preserve real half-hour source intervals without extrapolating scalar prices."""
    if export_state_unavailable(state):
        return [], "export_tariff_unavailable"
    raw_attributes = state.attributes or {}
    attributes = _with_canonical_keys(raw_attributes)
    issued_at, confidence = _tariff_metadata(attributes, state.last_updated)
    if issue := _tariff_metadata_issue(issued_at, confidence, now, options):
        return [], issue
    return _select_tariff_blocks(_validated_tariff_source(raw_attributes, attributes, issued_at, confidence), now)


def tariff_blocks_from_source(
    source: ExportTariffSource | None, now: datetime, options: dict[str, Any],
) -> tuple[list[dict[str, Any]], str | None]:
    """Select the current block from validated rows if source evidence is still fresh."""
    if source is None:
        return [], "export_tariff_unavailable"
    if issue := _tariff_metadata_issue(source.updated_at, source.confidence, now, options):
        return [], issue
    return _select_tariff_blocks(source, now)


def _tariff_metadata_issue(
    updated: datetime | None, confidence: float | None, now: datetime, options: dict[str, Any],
) -> str | None:
    if not export_tariff_is_fresh(updated, now, options):
        return "export_tariff_stale"
    if (
        confidence is None
        or confidence < float(options.get(CONF_MIN_TARIFF_CONFIDENCE, 50)) / 100
    ):
        return "export_tariff_confidence_low"
    return None


def export_tariff_is_fresh(
    issued_at: datetime | None, now: datetime, options: Mapping[str, Any],
) -> bool:
    """Apply Export Limit's inclusive age boundary to the issued forecast."""
    freshness = timedelta(minutes=float(options.get(CONF_PRICE_FRESHNESS_MINUTES, 30)))
    return issued_at is not None and timedelta(0) <= now - issued_at <= freshness


def _select_tariff_blocks(source: ExportTariffSource, now: datetime) -> tuple[list[dict[str, Any]], str | None]:
    if source.issue is not None:
        return [], source.issue
    index = bisect_right(source.rows, now, key=itemgetter(0)) - 1
    if index < 0 or now >= source.rows[index][1]:
        return [], "export_tariff_block_missing"
    return [
        {"start": start.isoformat(), "end": end.isoformat(), "price": price,
         "watts": 0 if price < 0 else None, "confidence": source.confidence}
        for start, end, price in source.rows[index:index + 2]
    ], None


def _parse_blocks(
    attributes: dict[str, Any], raw_attributes: dict[str, Any],
) -> tuple[list[tuple[datetime, datetime, float]], str | None]:
    """Validate the complete source before selecting its current block."""
    items = _forecast_items_from_canonical(attributes, PRICE_KEYS)
    parsed = []
    for raw in items:
        if not isinstance(raw, dict):
            return [], "export_tariff_invalid"
        item = _flatten_item(raw)
        start = next((aware_time(item[key]) for key in START_KEYS if key in item), None)
        key = next((key for key in PRICE_KEYS if key in item), None)
        value: Any = item.get(key) if key is not None else None
        if start is None or type(value) not in (int, float) or not -float_info.max <= value <= float_info.max:
            return [], "export_tariff_invalid"
        unit = _forecast_item_unit(item, key, str(attributes.get("unit_of_measurement", attributes.get("unit", ""))))
        price = normalize_scalar_value(value, value_kind="price", unit=unit)
        end_key = next((key for key in TARIFF_END_KEYS if key in item), None)
        end = aware_time(item[end_key]) if end_key else None
        if end_key and end is None:
            return [], "export_tariff_invalid"
        if any(
            type(duration) not in (int, float) or duration != 30
            for duration in _tariff_row_durations(raw)
        ):
            return [], "export_tariff_overlap_or_duration"
        start = _half_hour_start(start, end, item)
        parsed.append((start, end, price))
    parsed.sort(key=lambda value: value[0])
    blocks: list[tuple[datetime, datetime, float]] = []
    cadences = tuple(_declared_interval_minutes(raw_attributes))
    if any(minutes != 30 for minutes in cadences):
        return [], "export_tariff_ambiguous_duration"
    for index, (start, end, price) in enumerate(parsed):
        if end is None:
            half_hour = (
                bool(cadences)
                or (index + 1 < len(parsed) and parsed[index + 1][0] - start == BLOCK_DURATION)
                or (index > 0 and start - parsed[index - 1][0] == BLOCK_DURATION)
            )
            if not half_hour or start > _LAST_INFERRED_BLOCK_START:
                return [], "export_tariff_ambiguous_duration"
            end = start + BLOCK_DURATION
        if end - start != BLOCK_DURATION or (blocks and start < blocks[-1][1]):
            return [], "export_tariff_overlap_or_duration"
        if blocks and start > blocks[-1][1]:
            return [], "export_tariff_gap"
        blocks.append((start, end, price))
    return blocks, None


def build_actions(context: DecisionContext) -> list[PlanAction]:
    """Plan transitions, retaining a preview even when no change is necessary."""
    evidence = context.export_limit
    if evidence.get("ready") is not True:
        return []
    expected = evidence["feedback"]["watts"]
    actions = []
    for block in evidence["blocks"]:
        desired = block["watts"]
        if desired != expected:
            actions.append(export_action(context.plan_id, block))
        expected = desired
    return actions


def allows_uncapped_export(block: dict[str, Any]) -> bool:
    return block["watts"] is None and block["price"] >= 0


def adjacent_export_pair(blocks: list[dict[str, Any]], start: datetime, hold: timedelta) -> bool:
    """Only an uninterrupted nonnegative pair can share a cap removal."""
    return (len(blocks) == 2 and blocks[0]["end"] == blocks[1]["start"]
            and all(allows_uncapped_export(block) for block in blocks)
            and start < block_time(blocks[0]["end"])
            and block_time(blocks[1]["end"]) - max(start, block_time(blocks[0]["start"])) >= hold)


class TariffWindow(TypedDict):
    tariff_block: dict[str, Any] | None
    next_tariff_block: NotRequired[dict[str, Any]]


def tariff_window(desired: dict[str, Any]) -> TariffWindow:
    """Ordered native price evidence shared by dispatch and ownership."""
    window: TariffWindow = {"tariff_block": desired.get("tariff_block")}
    if "next_tariff_block" in desired:
        window["next_tariff_block"] = desired["next_tariff_block"]
    return window


def matches_export_tariff(desired: dict[str, Any], blocks: list[dict[str, Any]]) -> bool:
    """Bind a two-block export window to both live prices through dispatch."""
    window = tariff_window(desired)
    return bool(blocks and blocks[0] == window["tariff_block"] and (
        "next_tariff_block" not in window or len(blocks) > 1 and blocks[1] == window["next_tariff_block"]
    ))


def export_action(
    plan_id: str, block: dict[str, Any], following: dict[str, Any] | None = None,
) -> PlanAction:
    """Build a guarded action for a validated tariff block."""
    desired = block["watts"]
    return PlanAction(
        action_id=f"{plan_id}-export-limit-{block['start']}",
        plan_id=plan_id,
        execute_not_before=block_time(block["start"]),
        execute_not_after=block_time(block["end"]),
        asset=ActionAsset.ENPHASE_EXPORT_LIMIT,
        kind=ActionKind.SET_EXPORT_LIMIT if desired == 0 else ActionKind.DISABLE_EXPORT_LIMIT,
        desired_state={"watts": desired, "tariff_block": block,
                       **({"next_tariff_block": following} if following else {})},
        hard_constraints=["export_tariff_fresh", "export_limit_readback"],
        reason_codes=["negative_export_price" if desired == 0 else "nonnegative_export_price"],
        expected_cost_delta=None,
        confidence=block["confidence"],
    )


class _ExportProjection(NamedTuple):
    watts: int | None
    verified: bool


def _export_projection(context: DecisionContext, at: datetime) -> _ExportProjection:
    """Resolve a verified setting or eligible tariff intent for the given interval."""
    evidence = context.export_limit
    ownership = evidence.get("ownership", {})
    settled_feedback = evidence.get("feedback_ready") is True and not ownership.get("pending")
    if "scheduled_blocks" in evidence:
        for block in evidence["scheduled_blocks"]:
            if block_time(block["start"]) <= at < block_time(block["end"]):
                return _ExportProjection(0 if block["watts"] == 0 else None, True)
        if (owned_until := aware_time(evidence.get("owned_until"))) is not None and at >= owned_until:
            baseline = ownership.get("baseline", {})
            watts = baseline.get("watts")
            if type(watts) is int and watts >= 0:
                return _ExportProjection(watts, True)
            return _ExportProjection(None, "watts" in baseline and watts is None)
        if settled_feedback:
            watts = evidence.get("feedback", {}).get("watts")
            return _ExportProjection(None if watts is None else int(watts), True)
        return _ExportProjection(None, False)
    ready = evidence.get("ready") is True
    deferred = evidence.get("deferred") is True
    if deferred and settled_feedback:
        eligible = aware_time(evidence.get("next_eligible_change_at"))
        if eligible is not None and at < eligible:
            # Feedback readiness validates confirmed watts independently of
            # whether another setting change can currently be issued.
            watts = evidence["feedback"]["watts"]
            return _ExportProjection(None if watts is None else int(watts), True)
        if eligible is not None and at >= eligible:
            # A timing-only deferral can project eligible future tariff intent.
            # An outstanding restoration keeps authority over that intent.
            ready = ready or (evidence.get("reason") == "export_limit_change_rate_limited"
                              and not ownership.get("restoring"))
    if ready:
        for block in evidence.get("blocks", []):
            if block_time(block["start"]) <= at < block_time(block["end"]):
                watts = block["watts"]
                return _ExportProjection(None if watts is None else int(watts), True)
    if not ready and not deferred and settled_feedback and not ownership.get("restoring") and at <= context.created_at:
        watts = evidence["feedback"]["watts"]
        return _ExportProjection(None if watts is None else int(watts), True)
    return _ExportProjection(None, not evidence)


def battery_export_intervals(
    context: DecisionContext, start: datetime, end: datetime,
) -> Iterator[tuple[datetime, datetime, float | None, bool]]:
    """Split at gateway transitions and withhold exports outside verified coverage."""
    evidence = context.export_limit
    blocks = evidence.get("scheduled_blocks", evidence.get("blocks", []))
    boundaries = [evidence.get("next_eligible_change_at"), evidence.get("owned_until")]
    boundaries.extend(block[key] for block in blocks for key in ("start", "end"))
    cuts = {at for value in boundaries if (at := aware_time(value)) is not None and start < at < end}
    # Native tariff boundaries already delimit the supplied slot. Subdivide
    # coarser forecasts on the market clock without extending their validity.
    tick = next_battery_trade(start)
    while tick < end:
        cuts.add(tick)
        tick = next_battery_trade(tick)
    for at, stop in pairwise([start, *sorted(cuts), end]):
        projection = _export_projection(context, at)
        watts = projection.watts
        yield at, stop, None if watts is None else watts / 1000, projection.verified


def assumed_export_limit_watts(context: DecisionContext, at: datetime) -> int | None:
    """Project settled settings during a bounded hold, then eligible tariff intent."""
    return _export_projection(context, at).watts


def _partial_export_hold(context: DecisionContext, start: datetime, hours: float) -> tuple[datetime, float] | None:
    """Split only when the cooldown expires strictly inside the priced interval."""
    eligible = aware_time(context.export_limit.get("next_eligible_change_at"))
    if eligible is not None:
        held_hours = (eligible - start).total_seconds() / 3600
        if 0 < held_hours < hours:
            return eligible, held_hours
    return None


def projected_export_value(
    context: DecisionContext, start: datetime, hours: float, surplus_kw: float, price: float,
) -> float:
    """Price a partial hold without crediting unverifiable export revenue."""
    def value(at: datetime, duration: float) -> float:
        projection = _export_projection(context, at)
        if not projection.verified and price > 0:
            return 0.0
        limit = projection.watts
        return capped_export(surplus_kw, None if limit is None else limit / 1000) * duration * price

    if split := _partial_export_hold(context, start, hours):
        eligible, held_hours = split
        return value(start, held_hours) + value(eligible, hours - held_hours)
    return value(start, hours)


def assumed_zero_export(context: DecisionContext, at: datetime) -> bool:
    """Distinguish projected zero export from unrestricted or partially capped export."""
    return assumed_export_limit_watts(context, at) == 0


def ev_cost_export_limit_watts(context: DecisionContext, slot: DecisionSlot, at: datetime | None = None) -> int | None:
    """Withhold avoided export charges when the export setting is unverified."""
    projection = _export_projection(context, at or slot.valid_at)
    if not projection.verified and (slot.export_price or 0) < 0:
        return 0
    return projection.watts


@dataclass(frozen=True, slots=True)
class EVExportHold:
    """Export capacity before and after a cooldown inside one EV pricing interval."""

    held_kw: float | None
    eligible_kw: float | None
    held_hours: float
    slot_hours: float

    def average_export_kw(self, surplus_kw: float, hours: float | None) -> float:
        """A short charge may end before any export becomes possible."""
        held = min(self.held_hours / (hours or self.slot_hours), 1.0)
        return (held * capped_export(surplus_kw, self.held_kw)
                + (1 - held) * capped_export(surplus_kw, self.eligible_kw))


def ev_export_limit_kw(
    context: DecisionContext, slot: DecisionSlot, end: datetime,
) -> float | EVExportHold | None:
    """Price only the portion of a slot for which each export limit applies."""
    start = max(slot.valid_at, context.created_at)
    watts = ev_cost_export_limit_watts(context, slot, start)
    limit = watts / 1000 if watts is not None else None
    hours = (end - start).total_seconds() / 3600
    if split := _partial_export_hold(context, start, hours):
        eligible, held_hours = split
        after = ev_cost_export_limit_watts(context, slot, eligible)
        return EVExportHold(limit, after / 1000 if after is not None else None, held_hours, hours)
    return limit


def capped_export(net_surplus: float, limit: float | None) -> float:
    """Calculate nonnegative export after a cap in the same units as net surplus."""
    return max(net_surplus if limit is None else min(net_surplus, limit), 0.0)


def area_safe(plan: Any) -> bool:
    """Read additive area evidence without making legacy plan health optimistic."""
    return getattr(plan, "control_area_health", {}).get(EXPORT_ASSET, {}).get("ready") is True


def curtailment_preview(context: DecisionContext, slot: DecisionSlot) -> dict[str, Any]:
    """Keep production intact while distinguishing assumed grid curtailment."""
    limit = assumed_export_limit_watts(context, slot.valid_at)
    net_export = (None if slot.pv_forecast_kw is None or slot.baseline_load_forecast_kw is None else
                  max(slot.pv_forecast_kw - slot.baseline_load_forecast_kw
                      - slot.projected_ev_load_kw - slot.projected_hvac_load_kw - slot.projected_battery_kw, 0.0))
    if net_export is not None and limit is not None:
        net_export = min(net_export, limit / 1000)
    return {"assumed_zero_export": limit == 0,
            "projected_grid_export_kw": net_export,
            "export_limit_confirmation": context.export_limit.get("feedback", {}).get("state", "unknown")}
