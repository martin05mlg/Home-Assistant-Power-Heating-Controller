<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="custom_components/power_heating_controller/brand/dark_logo.png">
    <img src="custom_components/power_heating_controller/brand/logo.png" alt="Power Heating Controller" width="400">
  </picture>
</div>

# Power Heating Controller for Home Assistant

Coordinate electric heating across rooms using your home's live power reading and a shared power limit. Each room gets a virtual thermostat. The controller can run several radiators in a room or share a radiator between adjoining rooms.

[![Open the Marketplace repository in My Home Assistant](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=martin05mlg&repository=Home-Assistant-Power-Heating-Controller&category=integration)

[How it works](#how-it-works) · [Installation](#installation) · [Room setup](#room-setup) · [Dashboard example](#dashboard-example)

## How it works

```mermaid
flowchart LR
    A["Room temperature + target"] --> B["Virtual thermostat<br/>Requests heat"]
    C["Whole-home power + limit"] --> D["Power controller<br/>Checks headroom and priority"]
    B --> D
    D --> E["Primary radiator"]
    D --> F["Dedicated and shared support radiators"]
```

1. **A room requests heat.** With a 21 °C target and the default tolerances, it starts requesting heat at 20.9 °C and stops at 21.1 °C. The cold and hot tolerances are configurable.
2. **Primary radiators get power first.** The controller subtracts household consumption and remaining 30-second start reservations from the configured limit. As live consumption rises, reservations shrink dynamically so newly started heaters are not double-counted. Before starting, available headroom must stay continuously sufficient for 15 seconds for primary radiators and 20 seconds for support/shared radiators (bypassed on initial startup and completed power transfers). It considers room priority first (1 is highest, 10 lowest), then how far below target each room is. When no handover is in progress, any remaining budget can start waiting support or shared radiators that fit — even if a larger primary radiator is still waiting — so the contracted power is used as effectively as possible.
3. **Support radiators give up power first.** If a primary needs 1,000 W and only 900 W is available, switching off a 600 W shared hallway radiator can make room while the original room keeps its primary. The controller confirms the hallway is off and waits for a fresh meter reading before starting the waiting radiator. If supports cannot cover the shortfall, a primary can give up power after at least three minutes for a room with higher priority, or for an equal-priority room at least 1 °C further below its target. Active radiators (both primary and support) also keep a 3-minute minimum on-time against preemption and small thermostat fluctuations (unless temperature overshoots by 0.5 °C, the room is disabled, or load shedding triggers).

If measured consumption stays above the limit for five seconds, the controller sheds support radiators before primaries, starting with the lowest-priority, least-cold rooms in each group. Confirmed shutdowns provisionally deduct their rated power from overpower checks for up to 15 seconds (shrinking automatically as live consumption drops) so power-sensor lag does not trigger unnecessary extra shedding. It waits 20 seconds after shedding before granting new heating permissions. Every radiator keeps a 90-second minimum off-time after stopping (cleared immediately when raising the setpoint or re-enabling the room). A shed radiator enters a 90-second cooldown that doubles up to 5 minutes on repeated shedding unless it ran cleanly for at least 4 minutes; clear surplus headroom (+120 W with learned real power, +200 W with nominal power) waives the extended backoff once the 90-second minimum off-time has passed. Only from the second consecutive shed onward does it also require extra headroom (5%, minimum 50 W) for 5 minutes before restarting, maximizing power utilization while still damping real flapping. Other appliances can still draw more power than the managed heaters can shed.

If the power sensor becomes unavailable, new heating permissions pause. If a room's temperature sensor stays unavailable for two minutes, the controller stops heating that room. The controller also periodically checks that heaters match their expected state.

## Installation

### Marketplace · Home Assistant 2026.11 or newer

1. Use the **My Home Assistant** button above and confirm your instance. You can also go to **Settings → Marketplace → Add from link** and paste the [GitHub repository URL](https://github.com/martin05mlg/Home-Assistant-Power-Heating-Controller).
2. Connect GitHub if prompted. Select **Integration** if Marketplace asks for the repository type.
3. Open the repository and select **Install**. Follow any restart prompt in Home Assistant.

Home Assistant migrates installations and custom repositories from HACS when updating to 2026.11. [Home Assistant Marketplace documentation](https://www.home-assistant.io/integrations/marketplace/#coming-from-hacs)

<details>
<summary>HACS · Home Assistant 2025.2 through 2026.10</summary>

1. In HACS, open the three-dot menu and select **Custom repositories**. Add `https://github.com/martin05mlg/Home-Assistant-Power-Heating-Controller` as an **Integration**.
2. Download **Power Heating Controller** and restart Home Assistant.

</details>

<details>
<summary>Manual installation</summary>

Copy the entire `custom_components/power_heating_controller/` directory to `<config>/custom_components/` in your Home Assistant instance, then restart.

</details>

## Room setup

[![Set up Power Heating Controller in My Home Assistant](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=power_heating_controller)

After installing, use the setup button or go to **Settings → Devices & services → Add integration → Power Heating Controller**. Setup is available in English and Spanish.

| Configure | What to provide |
| --- | --- |
| Whole home | An instantaneous power sensor in W or kW and the power limit in W. You can also adjust the cold and hot tolerances, and optionally add a mains voltage sensor (V or kV) to predict resistive radiator draw across voltage swings (`P = G × V²`). |
| Each room | A room name, a temperature sensor, and a primary radiator controlled by a `switch` or `climate` entity. You can optionally add a per-radiator power sensor (W or kW) to learn actual draw quickly in memory and skip idle radiators during load shedding and preemption. |
| Heating preferences | The primary radiator's rated power in W, the room target temperature, and its priority from 1 to 10. |

The controller converts supported temperature units to °C and supported power units to W. Missing units retain the legacy defaults of °C and W. Non-finite values and unsupported units are treated as unavailable readings.

For a `climate` heater, pick a heating mode from the dropdown. It lists the modes the device reports that can be used for heating, such as **Heat**, **Heat and cool**, or **Automatic**. If a new heater reports no heating modes, check that it is available in Home Assistant or choose another entity. When an existing heater temporarily provides no mode data, the editor can keep its saved heating mode.

The optional maximum-temperature setting is enabled by default. When a room gets permission, the controller selects the heating mode and then asks the heater to use its own maximum setpoint. The virtual thermostat determines when to stop heating the room.

Open **Settings → Devices & services → Power Heating Controller → Configure** to change the power limit or add a room. To edit a room, choose **Configure a room**, select it, and open **Edit room settings and primary radiator**. If you replace a `climate` heater, choose a mode for the new device in the next step. For either heater type, Home Assistant must confirm that the previous heater reports `off` before the controller saves the replacement. If shutdown fails, the original heater stays assigned to the room.

To remove a room, open its settings, select **Delete this room**, and confirm with **Remove room** on the next screen. Home Assistant must confirm heater shutdown before removing the room. If it cannot confirm that a heater is off within five seconds, the room stays configured and an error is shown.

### Support and shared radiators

Open **Configure → Support and shared radiators → Add radiator**. Choose the radiator entity, its rated wattage and the rooms it serves. Link one room for an additional radiator in that room, or link several for a shared radiator, such as an open hallway between two rooms. Set **Start order** to choose which support starts first when their room priority and temperature deficit are equal. Lower numbers start first.

You can also manage radiators from **Configure → Configure a room**. Each room shows its linked support and shared radiators. Select **View or edit radiators** to edit one, or **Add radiator** to start with that room already selected. A shared radiator opens the same settings from any linked room or from the general radiator menu.

A shared radiator can start when any linked, enabled room with a valid temperature reading requests heat. It uses the most urgent linked room's priority and counts its wattage once, even when several rooms request it. Radiators need independently controllable entities for individual switching. Existing room heaters continue as their room's primary, with the same thermostat entity IDs.

When a room is removed, shared radiators remain linked to the other rooms. Radiators that lose their final room must confirm shutdown before the removal is saved.

## Entities and automations

| Location | Entity | Use |
| --- | --- | --- |
| Room | Virtual thermostat (`climate`) | Set the target temperature. Select `heat` to enable the room or `off` to disable it. |
| Room | Heating status (`sensor`) | See whether the room has heating permission. The `radiators` attribute shows each radiator's role, reported state, HVAC action when available, and whether it needs attention. |
| Room | Waiting reason (`sensor`) | Distinguishes insufficient power, invalid or missing sensor readings, a power-limit breach, a pause after shedding load, and waiting for shutdown and fresh meter data. |
| Controller | Available power and current consumption (`sensor`) | See the remaining power budget and measured consumption in W. |
| Controller | Maximum power limit (`number`) | Change the power limit in W. |

The target temperatures, room enable settings, and power limit are saved across restarts. Entity IDs are assigned by Home Assistant and can be renamed.

<details>
<summary>Actions for automations</summary>

All actions use the `power_heating_controller` domain.

| Action | Use |
| --- | --- |
| `set_max_power` | Set the power limit in W. |
| `set_room_target_temp` | Update a room's setpoint. |
| `enable_room` / `disable_room` | Enable a room or disable it and turn off its heater. |
| `add_room` / `remove_room` | Add or remove a room from the controller. |

Find the `room_id` in the virtual thermostat's state attributes.

</details>

## Dashboard example

In dashboard edit mode, select **Add card → Manual** and paste the YAML below. Replace the example IDs with the IDs from **Settings → Devices & services → Power Heating Controller**. Use the room's virtual thermostat for `climate.office`. Duplicate the two room cards for each additional room. The example uses [built-in Home Assistant cards and controls](https://www.home-assistant.io/dashboards/features/).

```yaml
type: vertical-stack
cards:
  - type: entities
    title: Home power
    show_header_toggle: false
    entities:
      - entity: sensor.power_heating_controller_current_power_consumption
        name: Current consumption
      - entity: number.power_heating_controller_max_power_limit
        name: Power limit
      - entity: sensor.power_heating_controller_available_power
        name: Available power
  - type: tile
    entity: climate.office
    name: Office
    features:
      - type: target-temperature
      - type: climate-hvac-modes
        hvac_modes:
          - heat
          - "off"
  - type: entities
    show_header_toggle: false
    entities:
      - entity: sensor.office_heating_status
        name: Heating status
      - entity: sensor.office_waiting_reason
        name: Waiting reason
```

## Development

The [integration tests](tests/test_integration.py) run in the official Home Assistant containers for 2025.2.0 and 2026.11.2 in GitHub Actions. They exercise room removal and replacement with simulated devices, including shutdown failures, and check that the controller starts the load-shedding timer on the first reading above the limit.

From a local checkout, run the suite with Docker. Replace the image tag to test the other Home Assistant version. On Windows, use a local checkout or copy `custom_components/` and `tests/` to a local directory before binding it if Docker cannot mount a network drive.

```sh
docker run --rm --network none \
  --mount "type=bind,source=$PWD,target=/repo,readonly" \
  --entrypoint python ghcr.io/home-assistant/home-assistant:2026.11.2 \
  /repo/tests/test_integration.py -v
```

The power-burst test sends 120 readings to a controller with four idle rooms and 15 entities. It measured **1,800 → 240 calls to write entity state** on Home Assistant 2026.11.2, a reduction of 87% in this scenario. Both power sensors still publish every reading in the test.

## Changelog

### 2.3.1

- Lower the post-shed early-release surplus threshold from `300 W` to `120 W` for radiators with learned real power (`SHED_EARLY_RELEASE_LEARNED_SURPLUS_W`) and `200 W` for unmetered radiators (`SHED_EARLY_RELEASE_SURPLUS_W`), recovering freed capacity promptly once `MIN_OFF_TIME_SECONDS` has elapsed.

### 2.3.0

- Add optional per-radiator real power sensors (`radiator_power_sensor`) across setup, room editing, support/shared radiators, and the `add_room` service. Active consumption is learned quickly in memory via a conservative asymmetric EMA (fast up, smooth down) after a 10-second warmup, ignoring `0 W` / thermostat-open readings.
- Add an optional global mains voltage sensor (`voltage_sensor`) to learn each metered radiator's effective conductance (`G = P / V²`) and predict real power draw across voltage swings even while the radiator is off, falling back cleanly to learned EMA power or rated `power_w` when unavailable.
- Skip metered radiators drawing `< 20 W` during load shedding and preemption, and credit actual releasable watts instead of rated wattage when shedding.
- Expose `effective_power_w` (and `power_sensor` / `measured_power_w` when configured) in each room's `radiators` status attribute without extra entity state writes on raw plug or voltage sensor ticks.

### 2.2.7

- Recalibrate anti-cycling constants to maximize available power utilization: `MIN_OFF_TIME_SECONDS = 90`, `START_STABILITY_PRIMARY_SECONDS = 15`, `START_STABILITY_SUPPORT_SECONDS = 20`, `SHED_COOLDOWN_SECONDS = 90` (backoff `90 s → 180 s → 300 s`), `SHED_HYSTERESIS_SECONDS = 300`, `SHED_HYSTERESIS_MIN_W = 50`, `SHED_HYSTERESIS_RATIO = 0.05`, and `SHED_HEALTHY_RUN_SECONDS = 240`.
- Apply post-shed restart hysteresis only on repeated shedding (`shed_streak >= 2`) so a single external spike never leaves usable headroom idle after cooldown.
- Add `SHED_EARLY_RELEASE_SURPLUS_W = 300`: once `MIN_OFF_TIME_SECONDS` has elapsed, clear surplus headroom above rated power waives the extended shed backoff so freed capacity is captured promptly.

### 2.2.6

- Add a start-stability dwell window (`20 s` for primary radiators, `30 s` for support and shared radiators) so brief power dips do not trigger short-lived starts; priority headroom is reserved during the dwell, and initial startup and completed power transfers bypass the wait.
- Extend `MIN_ON_TIME_SECONDS` to `180 s` and apply it uniformly to both primary and support radiators against preemption as well as small thermostat fluctuations near the target (bypassed on `>= 0.5 °C` overshoot, room disable, or overpower load shedding).
- Add a per-radiator `MIN_OFF_TIME_SECONDS` (`180 s`) after any shutdown (cleared when raising the room setpoint or re-enabling the room) without blocking other rooms from using available power.
- Calibrate post-shedding anti-flapping: `SHED_COOLDOWN_SECONDS = 180 s` doubling up to `600 s`, `SHED_HYSTERESIS_SECONDS = 600 s`, and reset the backoff streak only after `SHED_HEALTHY_RUN_SECONDS = 360 s` of continuous heating.

### 2.2.5

- Provisionally deduct freshly shed radiators' rated power (`pending_shed_w`) from overpower detection and load-shedding excess calculations for up to 15 seconds (shrinking dynamically FIFO as live power consumption drops, with a low-water mark to ignore upward jitter) so meter reporting lag does not trigger unnecessary extra shutdowns.
- Keep `available_power` and heating grants strictly based on measured consumption so new starts still wait for real drops.

### 2.2.4

- Fix false-negative shutdown warnings during load shedding when a `turn_off` service call blocks waiting for a device acknowledgement after Home Assistant has already reported the heater as `off`, preventing unnecessary shedding of additional radiators.
- Track pending start reservations dynamically as live power consumption rises (with a high-water mark to ignore meter jitter), preventing double-counting and freeing headroom for waiting rooms as soon as the meter reflects a newly started heater.
- Add per-radiator post-shedding anti-flapping: a 60-second cooldown that doubles on rapid repeated shedding (up to 5 minutes) plus a temporary restart hysteresis margin (10%, minimum 100 W) for 5 minutes, while allowing non-shed rooms to keep using available power after the 20-second global grace period.
- Add detailed `DEBUG` logging across overpower detection, load shedding, shutdown confirmation, pending-power accounting, transfers, and grant allocation decisions.

### 2.2.3

- Allow waiting support and shared radiators to start using remaining available power even when a higher-priority primary radiator cannot fit (and no power transfer is in progress), maximizing contracted power utilization.
- Trigger immediate allocation refreshes when freed power is enough for a waiting support radiator, and report room waiting reasons based on the smallest available linked radiator.
- Protect support radiators started alongside an unmet primary with the minimum on-time before preemption to avoid short-cycling when actual power draw is below rated wattage.

### 2.2.2

- Allow support and shared radiators to heat when a primary radiator is unavailable, report accurate waiting reasons, and trigger an immediate refresh on radiator availability changes.
- Fix a Home Assistant options flow translation error in the room menu by moving the room name placeholder from the menu title to the description.
- Safely handle missing or invalid `max_temp` attributes on climate heaters when `force_max_temp` is enabled.

### 2.2.1

- Translate the room and radiator menus through Home Assistant and show the radiator details label in the selected language.
- View, edit or add support and shared radiators from each linked room as well as from the general radiator menu.

### 2.2.0

- Add dedicated support radiators and radiators shared between rooms while retaining one virtual thermostat per room.
- Prioritize primary radiators and verify shutdown and fresh meter data before transferring power.
- Validate power and temperature readings and expose each radiator's reported state alongside its permission.

### 2.1.1

- Provides a distinct update for installations that already reported 2.1.0 from the default branch before the first GitHub release. This update includes confirmed heater shutdown before replacement and fewer redundant entity state writes.

### 2.1.0

- Choose a heating mode from the modes reported by the selected heater. When replacing a heater, the controller confirms that the old device is off before saving.
- The options menu is available in English and Spanish.
- Each room has a **Waiting reason** sensor that explains why heating is paused.
- Removing a room from **Configure** requires confirmation. Both **Configure** and the `remove_room` action keep the room if Home Assistant cannot confirm that the heater is off.
- Entities skip redundant state writes during power updates. Added integration tests and a sample dashboard.

### Earlier versions

- **2.0.1** updates the climate and device registry APIs, fixes loading on Home Assistant 2025.2, and adds local branding for Home Assistant 2026.3 and newer.
- **2.0.0** added power reservations, load shedding and heater reconciliation, and improved room priorities, sensor outage handling and settings persistence. [Changes in 2.0.0](https://github.com/martin05mlg/Home-Assistant-Power-Heating-Controller/commit/663d643)
- **1.1.0** fixed options editing, service registration and entity registry cleanup.

## License

[MIT](LICENSE)
