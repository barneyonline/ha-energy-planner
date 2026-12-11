# AI and deterministic decision comparison

Each pair starts from independent copies of the same sanitized 140-minute site snapshot. The fixture enables EV charging, climate, Enphase Profile and Enphase Export Limit. The model responses are fixtures, with zero provider calls and zero device writes in every run. The starting EV charge is 40%, its ready-by target is 80% at 07:00 UTC, and the occupied comfort range is 19–24 °C.

| Scenario | Source | Plan status | Projected cost | Occupied range / shortfall | Projected EV SOC / gap | Schedule entries | Projected actuator writes | Blocked actions or reason |
| --- | --- | --- | ---: | --- | --- | ---: | ---: | --- |
| Favorable tariffs | Deterministic | current | 5.1833 | 21.00–21.00 °C / 0.00 °C | 72.67% / 7.33 pp | 2 | 4 | 2 skipped (Climate, Enphase) |
| Favorable tariffs | AI fixture | current | 2.4042 | 21.00–21.00 °C / 0.00 °C | 45.83% / 34.17 pp | 4 | 8 | 0 |
| Missing tariff slot | Deterministic | current | Unavailable | 21.00–21.00 °C / 0.00 °C | 65.67% / 14.33 pp | 2 | 4 | 2 skipped (Climate, Enphase) |
| Missing tariff slot | AI fixture | unavailable | Unavailable | Unavailable | Unavailable | 0 | 0 | 4 (ai_action_forecast_gap) |
| Provider outage | Deterministic | current | 5.1833 | 21.00–21.00 °C / 0.00 °C | 72.67% / 7.33 pp | 2 | 4 | 2 skipped (Climate, Enphase) |
| Provider outage | AI fixture | unavailable | Unavailable | Unavailable | Unavailable | 0 | 0 | ai_provider_unavailable |
| Explicit no action | Deterministic | current | 5.1833 | 21.00–21.00 °C / 0.00 °C | 72.67% / 7.33 pp | 2 | 4 | 2 skipped (Climate, Enphase) |
| Explicit no action | AI fixture | current | 0.9000 | 21.00–21.00 °C / 0.00 °C | 40.00% / 40.00 pp | 0 | 0 | 0 |

Cost is the source's projected net site cost across the fixture horizon in its tariff currency. EV readiness is the starting charge plus the scheduled gain within the available horizon, with the gap to the ready-by target in percentage points. Comfort uses the projected temperature trajectory. When a source leaves climate alone, the normal-operation simulation supplies that trajectory.

The actuator projection assumes one charger switch, one thermostat target, one battery profile select, and one Export Limit setting. It counts one on and one off per continuous EV charging window and one change and one restore for each of the fixture's other planned settings. It includes the closing write when a window reaches the horizon edge. The counts assume successful changes and exclude retries, readback, optional EV current caps, zone actuators and automation holds. Observed Home Assistant bus writes were zero.

The deterministic planner reports Climate and Enphase Profile as skipped while retaining its EV and Export Limit intents. The poor-data case removes the import price from the first EV slot. The deterministic planner can still propose actions, with its full-horizon cost unavailable. The AI rejects all four proposed actions together. The simulated provider outage supplies no response, so there are no individual actions to count. An explicit no-action response is a current plan with an empty schedule.

Under favorable tariffs the AI fixture spends less while leaving a 34.17-point EV charge gap. The deterministic gap is 7.33 points. The fixed thermal fixture keeps both projections at 21 °C. These are offline projections. Provider latency and representative Review results remain to be measured before setting a savings target.

Reproduce the table with `scripts/docker-pytest-fast.sh tests/test_ai_comparison.py` in an initialized development environment. The test replays [the mixed-site fixture](../tests/fixtures/ai_schedule/mixed_site.json) and checks each row against the measured plan output.
