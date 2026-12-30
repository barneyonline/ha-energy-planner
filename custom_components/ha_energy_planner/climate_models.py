"""Versioned, detached contracts for economic climate planning.

These records contain measurements and predictions, never Home Assistant objects.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

BASELINE_VERSION = 1
PHYSICAL_VERSION = 1
VALIDATION_VERSION = 1
LIFECYCLE_VERSION = 1
HISTORY_DAYS = 60
OBSERVATION_MINUTES = 5
MAX_OBSERVATIONS = HISTORY_DAYS * 24 * 60 // OBSERVATION_MINUTES
MIN_HISTORY_DAYS = 14
MIN_VALIDATION_WINDOWS = 20
MIN_ACTIVE_EPISODES = 5
MIN_ACTIVE_POWER_KW = 0.1
MAX_TEMPERATURE_MAE = 0.5
MAX_TEMPERATURE_P90 = 1.0
MAX_ENERGY_ERROR = 0.20
MIN_STATE_ACCURACY = 0.90
MIN_ACTIVE_RECALL = 0.80
VALIDATION_EXPIRY_DAYS = 14
RECOVERY_TOLERANCE_C = 0.25
TERMINAL_BATTERY_TOLERANCE_KWH = 0.01


@dataclass(frozen=True, slots=True)
class ClimateSetting:
    """Fixed head setting and airflow through each mapped actuator and thermostat."""

    mode: str
    equipment_target: float
    enabled: frozenset[str] = frozenset()
    disabled: frozenset[str] = frozenset()
    # Equality compares the equipment command, even if two requests resolve identically.
    requested_target: float | None = field(default=None, compare=False)

    @property
    def supports_whole_system_pricing(self) -> bool:
        """A whole-system power fit cannot qualify an isolated subset."""
        return not self.disabled

    @classmethod
    def resolve(
        cls,
        mode: str,
        target: float,
        fields: dict[str, Any],
    ) -> ClimateSetting | Literal["blocked", "complete"]:
        """Resolve a proposed command or explain why it cannot run."""
        if fields.get("zone_control_blocked"):
            return "blocked"
        if fields.get("zone_stop"):
            return "complete"
        return cls.from_intent(
            mode,
            fields.get("target_temperature", target),
            fields.get("zone_intent", {}),
            requested_target=target,
        )

    @classmethod
    def from_intent(
        cls,
        mode: str,
        target: float,
        intent: dict[str, Any],
        *,
        requested_target: float | None = None,
    ) -> ClimateSetting:
        pairs = intent.get("pairs") or {}
        power = intent.get("power") or {}

        def entities(state: str) -> frozenset[str]:
            return frozenset(
                entity
                for actuator, thermostat in pairs.items()
                if power.get(actuator) == state
                for entity in (actuator, thermostat)
            )

        return cls(mode, target, entities("on"), entities("off"), requested_target)


@dataclass(frozen=True, slots=True)
class ZoneObservation:
    """A room attached to an existing actuator, not a separate compressor."""

    entity_id: str
    temperature: float | None
    humidity: float | None = None
    occupied: bool | None = None
    low: float | None = None
    high: float | None = None
    maximum_humidity: float | None = None
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class ClimateObservation:
    """One provenance-tagged observation of the shared climate system."""

    at: datetime
    temperature: float
    outdoor: float
    power_kw: float
    mode: str
    target: float | None
    occupied: str
    low: float
    high: float
    provenance: str
    humidity: float | None = None
    outdoor_humidity: float | None = None
    irradiance: float | None = None
    zones: tuple[ZoneObservation, ...] = ()


@dataclass(frozen=True, slots=True)
class BaselinePrediction:
    """Empirical matched-neighbour prediction; spread is not a guarantee."""

    power_kw: float
    upper_power_kw: float
    target: float | None
    active_fraction: float
    neighbours: int
    mode: str
    active_mode: str


@dataclass(frozen=True, slots=True)
class ClimateTrajectory:
    """Aligned end-of-slot predictions; electrical load is counted once."""

    temperatures: tuple[float, ...]
    powers_kw: tuple[float, ...]
    humidities: tuple[float | None, ...] = ()
    zones: dict[str, tuple[float, ...]] = field(default_factory=dict)
    temperature_lower: tuple[float, ...] = ()
    temperature_upper: tuple[float, ...] = ()
    zone_lower: dict[str, tuple[float, ...]] = field(default_factory=dict)
    zone_upper: dict[str, tuple[float, ...]] = field(default_factory=dict)
    normal_targets: tuple[float | None, ...] = ()
    upper_powers_kw: tuple[float, ...] = ()
    active_modes: tuple[str, ...] = ()

    def has_coast_demand(self, mode: str, stop: int, release: int) -> bool:
        """Require aligned active mode and power evidence during coasting."""
        if len(self.active_modes) != len(self.powers_kw):
            return False
        return any(
            predicted == mode and power >= MIN_ACTIVE_POWER_KW
            for predicted, power in zip(self.active_modes[stop:release], self.powers_kw[stop:release], strict=True)
        )

    def power_bounds(self) -> Iterator[tuple[float, float]]:
        """Pair central demand with the available uncertainty envelope."""
        return zip(self.powers_kw, self.upper_powers_kw or self.powers_kw, strict=True)


@dataclass(frozen=True, slots=True)
class SiteCost:
    """Tariff-valued energy with a conserved battery state."""

    cost: float
    import_kwh: float
    export_kwh: float
    hvac_kwh: float
    terminal_battery_kwh: float


@dataclass(frozen=True, slots=True)
class ClimateCandidate:
    """An acquisition followed by coasting and return to normal operation."""

    start: int
    stop: int
    release: int
    mode: str
    target: float
    trajectory: ClimateTrajectory
    expected_saving: float
    conservative_saving: float
    baseline_cost: SiteCost
    candidate_cost: SiteCost
    baseline_trajectory: ClimateTrajectory | None = None


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Chronological, complete-window evidence for one operating mode."""

    mode: str
    days: int
    windows: int
    active_episodes: int
    temperature_mae: float
    temperature_p90: float
    energy_error: float
    state_accuracy: float
    active_recall: float
    blockers: tuple[str, ...]
    residuals: tuple[float, ...] = ()
    last_window_at: str | None = None
    rejected_windows: dict[str, int] = field(default_factory=dict)
