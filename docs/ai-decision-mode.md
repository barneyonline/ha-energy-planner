# AI decision mode

Select **AI** under **Decision source** to use scheduled AI planning. By default it uses the Home Assistant **AI Task provider** configured for on-demand **Explain**. Choose a **Separate scheduled planning provider** to use a different AI Task entity or to run scheduled planning with Explain unconfigured. Entries without a saved decision source use deterministic planning. Upgrades preserve an existing decision source and provider selection.

In Review, the calendar shows the proposed schedule and Next actions shows whether it passed validation. Automatic uses the existing area controls and arming workflow. Changing the decision source or selected provider keeps approval for the current equipment and retires the old plan. New actions wait for a valid schedule from the selected source.

## What the provider receives

Energy Planner sends the selected provider the relevant tariff, solar, load, and weather forecast intervals, and the readings and targets needed by enabled devices. Climate planning uses derived comfort state and generic zone information. Vehicle and device labels are generic. Entity names, names of people, locations, credentials, and raw history stay local. Scheduled requests use Home Assistant's AI Task helper directly so raw prompts stay off the service-call event bus. A remotely hosted provider may process the request outside Home Assistant and apply its own logging policy.

With steady inputs, the default request interval is fifteen minutes. A material input change or **Replan** can request an earlier call after the five-minute minimum. Existing custom request intervals can be edited under **Advanced settings**. The integration sends one request at a time and combines changes while a request runs. Turning planning off or losing every usable control area stops new background requests.

The selected AI Task entity must support structured data generation. Each request is limited to 192 KiB of encoded instructions and the configured AI timeout, which defaults to 20 seconds. A response can contain up to 32 actions and one supported rationale, or explicitly report no action. Actions use timezone-aware start and end times within the available forecast horizon. Windows for the same device cannot overlap. The provider can request EV charging, heating or cooling with a target in Celsius, the configured battery arbitrage profile, and zero or unrestricted export. Local limits can further restrict each setting.

## When a schedule can operate equipment

The model selects supported EV, climate, Enphase Profile, and Export Limit actions and their windows. Energy Planner independently prices the proposal, projects combined demand, checks its constraints, and rechecks live evidence before dispatch. Supported Enphase Export Limit settings and tariff rules still apply. A proposal with an invalid action or conflict is rejected as a whole.

Each window needs enough time for its equipment hold and release. Export Limit also reserves time for gateway confirmation and the configured cooldown. Removing an export cap requires sufficient forecast evidence to verify the unrestricted flow. Whole-site cost is unavailable when an active battery profile's behavior cannot be modeled.

A valid published schedule can issue a due action during a pending refresh or temporary provider outage until its original expiry. A change in provider or relevant inputs, a rejected proposal or expiry suspends new discretionary actions. Even **Force Active** requires a valid AI schedule. A fresh validated AI schedule resumes Automatic when the existing approval and live checks still permit it. After restart, new discretionary actions require a fresh plan and the normal startup gates.

Stops, releases, and restoration for equipment under Planner control have a local deadline committed before dispatch. They remain available when the model is unavailable. A new schedule can extend a verified window with the same device settings. A no-action result cancels queued actions and leaves committed closeout work in place. Manual overrides and equipment protections retain priority.

Next actions and diagnostics show the decision source, schedule status, a bounded rationale, and projected EV readiness and climate comfort where evidence is available. The calendar distinguishes planned windows from confirmed activity.

See the [offline comparison with deterministic planning](ai-decision-comparison.md) for the projected cost, comfort, EV readiness and action counts across four fixture scenarios.

## Troubleshooting Review and Recovery

- Check the **Next actions** sensor’s `ai_schedule_status` attribute if no schedule
  was requested. `ai_disabled` means planning is off or the scheduler has stopped.
  `ai_no_eligible_inputs` means no enabled control area can currently
  be offered to the provider. `ai_input_fingerprint_unavailable` means Planner could
  not establish a stable identity for the current inputs. `ai_forecast_horizon_expired`
  means the forecast window has elapsed. Planner continues to recheck its inputs
  during Recovery.
- If a raw tariff attribute exceeds the refresh fingerprint limits, Planner
  uses validated tariff evidence to identify AI inputs and still checks live
  tariff data before accepting or executing a schedule. It suspends AI
  authority when it cannot verify the values of a custom provider object. Check
  `ai_tariff_fingerprint_issues` in **Next actions** or integration diagnostics
  for the affected entity, schema field, native type, and reason. The attribute
  omits tariff values and time-map keys.
- If Next actions shows an unavailable provider or an invalid response, verify that the selected AI planning provider is available in Home Assistant and supports structured AI Task generation. Restore or replace the provider and use **Replan** in Review. The minimum request interval still applies. An accepted no-action result means the provider supplied a valid empty schedule.
- After changing the source or provider, check the selected decision source and schedule authority in Next actions. Wait for a newly accepted schedule from the selected source before judging the calendar or expecting Automatic to issue a new action. If authority expires repeatedly, inspect the input health and forecast coverage for stale or missing readings.
- If Automatic stays in Review or Recovery after a valid schedule arrives, check the **Mode** and **Recovery** sensors for the current blocking input, ownership recovery, or production approval. Follow the regular arming workflow if approval is required. If Recovery reports an unconfirmed closeout, check the device's actual state and the configured feedback entity before handing it back to Automatic.
