"""Coordinator for Power Heating Controller.

This is the brain of the integration. It:
  1. Reads the household power consumption from a sensor (W, kW… are converted).
  2. Runs a software thermostat per room (demand ON/OFF with hysteresis).
  3. Grants or revokes heating permission per radiator so the total consumption
     stays within the contracted power limit.
  4. Gives primary radiators priority over support radiators, and verifies
     shutdown and fresh meter data before handing power to a waiting room.
  5. Sheds load when the measured consumption exceeds the limit.
  6. Drives the real heaters (climate or switch entities) and periodically
     reconciles their actual state with the desired one.

Design notes:
  * Every decision is taken inside ``self._lock`` so the periodic refresh,
    state listeners and the overpower task never race each other.
  * Runtime changes (target temperature, enabled flag, max power) are persisted
    into the config entry options, which is the single source of truth. The
    update listener in ``__init__`` ignores those runtime-only updates so they
    do not trigger a reload.
  * Fail-safe: no new permissions are granted while the power sensor is
    unavailable, and a room whose temperature sensor stays unavailable longer
    than ``SENSOR_UNAVAILABLE_TIMEOUT`` stops heating.
"""

from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from math import isfinite
import time
from typing import Any

import voluptuous as vol

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_HVAC_ACTION,
    ATTR_MAX_TEMP,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfElectricPotential,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util.unit_conversion import (
    ElectricPotentialConverter,
    PowerConverter,
    TemperatureConverter,
)

from .const import (
    CONF_COLD_TOLERANCE,
    CONF_ENABLED,
    CONF_HEATER_ENTITY,
    CONF_HOT_TOLERANCE,
    CONF_MAX_POWER,
    CONF_POWER_SENSOR,
    CONF_POWER_W,
    CONF_PRIORITY,
    CONF_RADIATORS,
    CONF_ROOM_ID,
    CONF_ROOM_IDS,
    CONF_ROOM_NAME,
    CONF_ROOMS,
    CONF_TARGET_TEMP,
    CONF_TEMP_SENSOR,
    CONF_VOLTAGE_SENSOR,
    COORDINATOR_UPDATE_INTERVAL,
    DEFAULT_COLD_TOLERANCE,
    DEFAULT_HOT_TOLERANCE,
    DEFAULT_MAX_POWER,
    DEFAULT_POWER_W,
    DEFAULT_PRIORITY,
    DEFAULT_TARGET_TEMP,
    DOMAIN,
    FALLBACK_HEATER_MAX_TEMP,
    HEATER_SHUTDOWN_TIMEOUT,
    HEATER_TYPE_CLIMATE,
    LEARN_EMA_ALPHA_DOWN,
    LEARN_EMA_ALPHA_UP,
    LEARN_MIN_ACTIVE_RATIO,
    LEARN_MIN_ACTIVE_W,
    LEARN_MIN_RATIO,
    LEARN_MAX_RATIO,
    LEARN_WARMUP_SECONDS,
    MAX_PRIORITY,
    MAX_ROOM_POWER,
    MAX_VALID_VOLTAGE_V,
    MIN_OFF_TIME_SECONDS,
    MIN_ON_TIME_SECONDS,
    MIN_ROOM_POWER,
    MIN_VALID_VOLTAGE_V,
    OVERPOWER_GRACE_SECONDS,
    PENDING_POWER_SECONDS,
    PENDING_SHED_SECONDS,
    POWER_OK_GRACE_SECONDS,
    PREEMPT_DEFICIT_MARGIN,
    RADIATOR_IDLE_POWER_W,
    RECONCILE_COOLDOWN_SECONDS,
    SENSOR_UNAVAILABLE_TIMEOUT,
    SHED_BACKOFF_RESET_SECONDS,
    SHED_COOLDOWN_SECONDS,
    SHED_EARLY_RELEASE_LEARNED_SURPLUS_W,
    SHED_EARLY_RELEASE_SURPLUS_W,
    SHED_HEALTHY_RUN_SECONDS,
    SHED_HYSTERESIS_MIN_W,
    SHED_HYSTERESIS_RATIO,
    SHED_HYSTERESIS_SECONDS,
    SHED_MAX_COOLDOWN_SECONDS,
    START_STABILITY_PRIMARY_SECONDS,
    START_STABILITY_SUPPORT_SECONDS,
    STATUS_DISABLED,
    STATUS_HEATING,
    STATUS_IDLE,
    STATUS_WAITING,
    THERMOSTAT_MAX_OVERSHOOT,
    WAIT_ALLOCATION,
    WAIT_COOLDOWN,
    WAIT_NONE,
    WAIT_OVERPOWER,
    WAIT_POWER,
    WAIT_POWER_SENSOR,
    WAIT_RADIATOR,
    WAIT_SHUTDOWN,
    WAIT_TEMPERATURE_SENSOR,
)
from .radiator import Radiator, RadiatorState, collect_radiators

_LOGGER = logging.getLogger(__name__)

type PowerHeatingConfigEntry = ConfigEntry[PowerHeatingCoordinator]


@dataclass
class RoomConfig:
    """Configuration for one room."""

    room_id: str
    room_name: str
    heater_entity: str
    temp_sensor: str
    target_temp: float = DEFAULT_TARGET_TEMP
    power_w: int = DEFAULT_POWER_W
    priority: int = DEFAULT_PRIORITY
    enabled: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RoomConfig:
        """Build a RoomConfig from a config entry room dict."""
        return cls(
            room_id=data[CONF_ROOM_ID],
            room_name=data[CONF_ROOM_NAME],
            heater_entity=data[CONF_HEATER_ENTITY],
            temp_sensor=data[CONF_TEMP_SENSOR],
            target_temp=float(data.get(CONF_TARGET_TEMP, DEFAULT_TARGET_TEMP)),
            power_w=int(data.get(CONF_POWER_W, DEFAULT_POWER_W)),
            priority=int(data.get(CONF_PRIORITY, DEFAULT_PRIORITY)),
            enabled=bool(data.get(CONF_ENABLED, True)),
        )


@dataclass
class RoomState:
    """Dynamic runtime state for one room (internal, not persisted)."""

    demand: bool = False
    deficit: float = 0.0
    current_temp: float | None = None
    temp_unavailable_since: float | None = None


@dataclass(frozen=True)
class PowerTransfer:
    """A handover that requires both a stopped radiator and a new meter reading."""

    previous: str
    requested: str
    last_power_report: datetime | None


class PowerHeatingCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Manages the power-aware heating logic for all rooms."""

    config_entry: PowerHeatingConfigEntry
    hub_device_id: str

    def __init__(self, hass: HomeAssistant, entry: PowerHeatingConfigEntry) -> None:
        """Initialise the coordinator from the config entry options."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=COORDINATOR_UPDATE_INTERVAL),
            always_update=False,
        )
        options = entry.options
        self.power_sensor: str = options[CONF_POWER_SENSOR]
        self.max_power: float = float(options.get(CONF_MAX_POWER, DEFAULT_MAX_POWER))
        self.cold_tolerance: float = float(
            options.get(CONF_COLD_TOLERANCE, DEFAULT_COLD_TOLERANCE)
        )
        self.hot_tolerance: float = float(
            options.get(CONF_HOT_TOLERANCE, DEFAULT_HOT_TOLERANCE)
        )
        self.voltage_sensor: str | None = options.get(CONF_VOLTAGE_SENSOR) or None
        self.room_configs: dict[str, RoomConfig] = {}
        for room in options.get(CONF_ROOMS, []):
            cfg = RoomConfig.from_dict(room)
            self.room_configs[cfg.room_id] = cfg
        self.room_states: dict[str, RoomState] = {
            room_id: RoomState() for room_id in self.room_configs
        }
        self.radiators = collect_radiators(options)
        self.radiator_states = {entity_id: RadiatorState() for entity_id in self.radiators}
        self._index_radiators()
        self._transfer: PowerTransfer | None = None
        self._transfer_bypass_entity: str | None = None
        self._initial_cycle = True
        self._unloading = False

        self._lock = asyncio.Lock()
        self._overpower_task: asyncio.Task | None = None
        self._shedding = False
        self._last_shed_at: float | None = None
        self._pending_power_ref: float | None = None
        self._pending_shed_ref: float | None = None
        self._unsub_listeners: list[Any] = []
        self._expected_options: dict[str, Any] | None = None
        self._power_unavailable_logged = False

    # ── Lifecycle ─────────────────────────────────────────────────────────

    async def async_setup(self) -> None:
        """Register state listeners (non-blocking)."""
        entities = {self.power_sensor}
        if self.voltage_sensor:
            entities.add(self.voltage_sensor)
        entities.update(cfg.temp_sensor for cfg in self.room_configs.values())
        entities.update(self.radiators)
        entities.update(
            radiator.power_sensor
            for radiator in self.radiators.values()
            if radiator.power_sensor
        )
        self._unsub_listeners.append(
            async_track_state_change_event(
                self.hass, sorted(entities), self._async_on_state_change
            )
        )

    async def async_unload(self) -> None:
        """Remove listeners and cancel pending tasks."""
        self._unloading = True
        for unsub in self._unsub_listeners:
            unsub()
        self._unsub_listeners.clear()
        if self._overpower_task and not self._overpower_task.done():
            self._overpower_task.cancel()
        self._overpower_task = None

    async def _async_update_data(self) -> dict[str, Any]:
        async with self._lock:
            await self._async_control_cycle()
        return self._build_snapshot()

    # ── Public API ────────────────────────────────────────────────────────

    def has_room(self, room_id: str) -> bool:
        """Return True if the room exists."""
        return room_id in self.room_configs

    def _read_power_sensor(self, entity_id: str) -> float | None:
        """Read a power sensor and convert supported units to W."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit and unit != UnitOfPower.WATT:
            try:
                value = PowerConverter.convert(value, unit, UnitOfPower.WATT)
            except (HomeAssistantError, KeyError, TypeError, ValueError):
                return None
        return value if isfinite(value) else None

    def get_current_power(self) -> float | None:
        """Return the measured household consumption in W (None if unknown)."""
        return self._read_power_sensor(self.power_sensor)

    def get_radiator_power(self, entity_id: str) -> float | None:
        """Return the measured consumption of a radiator in W (None if unknown)."""
        radiator = self.radiators.get(entity_id)
        if radiator is None or not radiator.power_sensor:
            return None
        value = self._read_power_sensor(radiator.power_sensor)
        if value is None or value < 0:
            return None
        return value

    def get_current_voltage(self) -> float | None:
        """Return the measured mains voltage in V (None if unconfigured/invalid)."""
        if not self.voltage_sensor:
            return None
        state = self.hass.states.get(self.voltage_sensor)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit and unit != UnitOfElectricPotential.VOLT:
            try:
                value = ElectricPotentialConverter.convert(
                    value, unit, UnitOfElectricPotential.VOLT
                )
            except (HomeAssistantError, KeyError, TypeError, ValueError):
                return None
        if not isfinite(value) or not (MIN_VALID_VOLTAGE_V <= value <= MAX_VALID_VOLTAGE_V):
            return None
        return value

    def get_effective_power(self, radiator: Radiator) -> float:
        """Return adaptive predicted power in W (conductance * V^2, learned EMA, or rated)."""
        state = self.radiator_states[radiator.heater_entity]
        voltage = self.get_current_voltage()
        if state.learned_conductance is not None and voltage is not None:
            raw = state.learned_conductance * (voltage ** 2)
        elif state.learned_power_w is not None:
            raw = state.learned_power_w
        else:
            return float(radiator.power_w)
        low = max(MIN_ROOM_POWER, radiator.power_w * LEARN_MIN_RATIO)
        high = min(MAX_ROOM_POWER, radiator.power_w * LEARN_MAX_RATIO)
        return round(min(max(raw, low), high), 1)

    def _update_radiator_power_learning(self, entity_id: str, now: float) -> None:
        """Learn real active draw and effective conductance (P / V^2) from plug meters."""
        radiator = self.radiators.get(entity_id)
        if radiator is None or not radiator.power_sensor:
            return
        state = self.radiator_states[entity_id]
        if (
            not state.permission
            or self._heater_is_on(radiator) is not True
            or state.granted_at is None
            or now - state.granted_at < LEARN_WARMUP_SECONDS
        ):
            return
        measured = self.get_radiator_power(entity_id)
        min_active = max(LEARN_MIN_ACTIVE_W, radiator.power_w * LEARN_MIN_ACTIVE_RATIO)
        if measured is None or measured < min_active:
            return

        prev_power = state.learned_power_w
        if prev_power is None:
            state.learned_power_w = measured
        else:
            alpha = LEARN_EMA_ALPHA_UP if measured > prev_power else LEARN_EMA_ALPHA_DOWN
            state.learned_power_w = prev_power + alpha * (measured - prev_power)

        voltage = self.get_current_voltage()
        if voltage is not None:
            sample_g = measured / (voltage ** 2)
            prev_g = state.learned_conductance
            if prev_g is None:
                state.learned_conductance = sample_g
            else:
                alpha_g = LEARN_EMA_ALPHA_UP if sample_g > prev_g else LEARN_EMA_ALPHA_DOWN
                state.learned_conductance = prev_g + alpha_g * (sample_g - prev_g)

        if prev_power is None or abs(state.learned_power_w - prev_power) >= 5.0:
            _LOGGER.debug(
                "Learned power for %s: %.1fW (sample=%.1fW, rated=%dW, voltage=%s)",
                entity_id,
                state.learned_power_w,
                measured,
                radiator.power_w,
                f"{voltage:.1f}V" if voltage is not None else "n/a",
            )

    def _is_metered_idle(self, entity_id: str, now: float) -> bool:
        """Return True if a metered radiator is past warmup and drawing negligible power."""
        radiator = self.radiators.get(entity_id)
        if radiator is None or not radiator.power_sensor:
            return False
        state = self.radiator_states[entity_id]
        if state.granted_at is not None and now - state.granted_at < LEARN_WARMUP_SECONDS:
            return False
        measured = self.get_radiator_power(entity_id)
        return measured is not None and measured < RADIATOR_IDLE_POWER_W

    def _releasable_power(self, entity_id: str, now: float) -> float:
        """Estimate the actual W freed right now by turning off a radiator."""
        if self._is_metered_idle(entity_id, now):
            return 0.0
        measured = self.get_radiator_power(entity_id)
        if measured is not None and measured >= RADIATOR_IDLE_POWER_W:
            return measured
        return self.get_effective_power(self.radiators[entity_id])

    def get_available_power(self) -> float | None:
        """Return the power that can still be granted (None if unknown).

        Freshly-granted heaters are reserved for ``PENDING_POWER_SECONDS``
        because the power sensor needs some time to reflect them.
        """
        current = self.get_current_power()
        if current is None:
            return None
        return self.max_power - current - self._pending_power(time.monotonic())

    def room_status(self, room_id: str) -> str | None:
        """Return heating/waiting/idle/disabled for a room."""
        cfg = self.room_configs.get(room_id)
        state = self.room_states.get(room_id)
        if cfg is None or state is None:
            return None
        if not cfg.enabled:
            return STATUS_DISABLED
        if self.room_has_permission(room_id):
            return STATUS_HEATING
        if state.demand:
            return STATUS_WAITING
        return STATUS_IDLE

    def room_has_permission(self, room_id: str) -> bool:
        room = self.room_configs.get(room_id)
        if room is None or not room.enabled or not self.room_states[room_id].demand:
            return False
        return any(
            self.radiator_states[entity_id].permission
            for entity_id in self.room_radiators.get(room_id, ())
        )

    def _index_radiators(self) -> None:
        self.room_radiators: dict[str, list[str]] = {}
        self._power_sensor_radiators: dict[str, list[str]] = {}
        for entity_id, radiator in self.radiators.items():
            for room_id in radiator.room_ids:
                self.room_radiators.setdefault(room_id, []).append(entity_id)
            if radiator.power_sensor:
                self._power_sensor_radiators.setdefault(radiator.power_sensor, []).append(entity_id)

    def _room_waiting_reason(
        self, room_id: str, available: float | None, power_block: str | None, now: float
    ) -> str:
        """Describe what is preventing this room from heating."""
        cfg = self.room_configs[room_id]
        state = self.room_states[room_id]
        if not cfg.enabled:
            return WAIT_NONE
        if state.current_temp is None:
            return WAIT_TEMPERATURE_SENSOR
        if not state.demand:
            return WAIT_NONE
        if self.room_has_permission(room_id):
            return WAIT_NONE
        if self._transfer is not None and self._transfer.requested == cfg.heater_entity:
            return WAIT_SHUTDOWN

        if power_block is not None:
            return power_block
        available_radiators = [
            radiator
            for entity_id in self.room_radiators.get(room_id, ())
            if (radiator := self.radiators.get(entity_id)) is not None
            and self._heater_is_on(radiator) is not None
        ]
        if not available_radiators:
            return WAIT_RADIATOR
        ready_radiators = [
            radiator
            for radiator in available_radiators
            if not self._in_radiator_cooldown(radiator.heater_entity, now, available)
        ]
        if not ready_radiators:
            return WAIT_COOLDOWN
        needed_power = min(self._required_power(radiator, now) for radiator in ready_radiators)
        if available is not None and available < needed_power:
            return WAIT_POWER
        return WAIT_ALLOCATION

    async def async_set_target_temp(self, room_id: str, temp: float) -> None:
        """Change a room setpoint (persisted)."""
        if cfg := self.room_configs.get(room_id):
            new_temp = float(temp)
            if new_temp > cfg.target_temp:
                for entity_id in self.room_radiators.get(room_id, ()):
                    self.radiator_states[entity_id].off_since = None
            cfg.target_temp = new_temp
            self._async_persist()
            await self.async_refresh()

    async def async_set_room_enabled(self, room_id: str, enabled: bool) -> None:
        """Enable or disable a room (persisted)."""
        if cfg := self.room_configs.get(room_id):
            if enabled and not cfg.enabled:
                for entity_id in self.room_radiators.get(room_id, ()):
                    self.radiator_states[entity_id].off_since = None
            cfg.enabled = enabled
            self._async_persist()
            await self.async_refresh()

    async def async_remove_room(self, room_id: str) -> None:
        """Remove a room and retire the radiators that would lose their last link."""
        await self._async_edit_room(room_id, None)

    async def async_replace_room_heater(
        self, room_id: str, old_heater: str, changes: dict[str, Any]
    ) -> None:
        """Save a replacement only after the previous radiator is safe to release."""
        await self._async_edit_room(room_id, changes, old_heater)

    async def _async_edit_room(
        self, room_id: str, changes: dict[str, Any] | None, old_heater: str | None = None
    ) -> None:
        async with self._lock:
            options = self.config_entry.options
            rooms = options.get(CONF_ROOMS, [])
            room = next((room for room in rooms if room[CONF_ROOM_ID] == room_id), None)
            if room is None or room_id not in self.room_configs:
                raise self._room_error("room_not_found", room_id)
            if old_heater is not None and room[CONF_HEATER_ENTITY] != old_heater:
                raise self._room_error("room_changed", room_id)
            if changes and changes[CONF_HEATER_ENTITY] in self.radiators:
                raise self._room_error("heater_already_configured", room_id)

            new_rooms = [record for record in rooms if record[CONF_ROOM_ID] != room_id]
            if changes is not None:
                new_rooms = [
                    {**room, **changes} if record is room else record for record in rooms
                ]

            new_options = {**options, CONF_ROOMS: new_rooms}
            if changes is None:
                new_options[CONF_RADIATORS] = [
                    {**radiator, CONF_ROOM_IDS: [link for link in radiator[CONF_ROOM_IDS] if link != room_id]}
                    for radiator in options.get(CONF_RADIATORS, [])
                    if any(link != room_id for link in radiator[CONF_ROOM_IDS])
                ]
            await self._async_save_radiator_changes(new_options)
            # Keep a replaced room and its entity IDs until the reload.
            if changes is None:
                del self.room_configs[room_id]
                del self.room_states[room_id]

    async def async_save_support(
        self, previous_entity: str | None, support: dict[str, Any] | None
    ) -> None:
        """Attach a support radiator, change its links or safely remove it."""
        async with self._lock:
            options = self.config_entry.options
            supports = list(options.get(CONF_RADIATORS, []))
            existing = next(
                (record for record in supports if record[CONF_HEATER_ENTITY] == previous_entity),
                None,
            )
            if previous_entity is not None and existing is None:
                raise self._room_error("room_changed")
            if support is not None:
                entity_id = support[CONF_HEATER_ENTITY]
                if entity_id != previous_entity and entity_id in self.radiators:
                    raise self._room_error("heater_already_configured")
                if not set(support[CONF_ROOM_IDS]).issubset(self.room_configs):
                    raise self._room_error("room_changed")
            if existing is None:
                if support is not None:
                    supports.append(support)
            elif support is None:
                supports.remove(existing)
            else:
                supports[supports.index(existing)] = support
            await self._async_save_radiator_changes({**options, CONF_RADIATORS: supports})

    async def _async_save_radiator_changes(self, options: dict[str, Any]) -> None:
        """Retire only devices absent from the new configuration."""
        previous_options = self.config_entry.options
        remaining = collect_radiators(options)
        retired = self.radiators.keys() - remaining.keys()
        for entity_id in sorted(retired):
            try:
                await self._async_confirm_heater_off(self.radiators[entity_id])
            except (HomeAssistantError, vol.Invalid, TimeoutError) as err:
                _LOGGER.warning("Could not confirm shutdown of %s: %s", entity_id, str(err) or type(err).__name__)
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="heater_shutdown_failed",
                    translation_placeholders={"entity_id": entity_id},
                ) from err
        if self.config_entry.options != previous_options or self._unloading:
            raise self._room_error("room_changed")
        # Refresh will rebuild subscriptions and add newly configured devices.
        self.hass.config_entries.async_update_entry(self.config_entry, options=options)
        self.radiators = {key: remaining[key] for key in self.radiators if key in remaining}
        for entity_id in retired:
            del self.radiator_states[entity_id]
        self._index_radiators()

    @staticmethod
    def _room_error(key: str, room_id: str = "") -> ServiceValidationError:
        return ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={"room_id": room_id} if key == "room_not_found" else None,
        )

    async def _async_confirm_heater_off(self, cfg: Radiator) -> None:
        """Wait for the switch or climate entity to report that it is off."""
        if (
            self._heater_is_on(cfg) is False
            and not self.radiator_states[cfg.heater_entity].permission
        ):
            return

        was_off = self._heater_is_on(cfg) is False
        started_at = time.monotonic()
        state_changed = asyncio.Event()

        @callback
        def _async_heater_changed(_event: Event[EventStateChangedData]) -> None:
            state_changed.set()

        @callback
        def _consume_turn_off_result(task: asyncio.Task[None]) -> None:
            if task.cancelled():
                return
            err = task.exception()
            if err is not None:
                _LOGGER.debug(
                    "Turn-off call for %s finished with error after confirmation: %s",
                    cfg.heater_entity,
                    err,
                )

        unsubscribe = async_track_state_change_event(
            self.hass, [cfg.heater_entity], _async_heater_changed
        )
        call_task = asyncio.create_task(self._async_turn_heater_off(cfg, blocking=True))
        call_task.add_done_callback(lambda _task: state_changed.set())
        call_checked = False
        try:
            async with asyncio.timeout(HEATER_SHUTDOWN_TIMEOUT):
                while True:
                    if not call_checked and call_task.done():
                        call_checked = True
                        call_task.result()
                    if self._heater_is_on(cfg) is False and (not was_off or call_checked):
                        _LOGGER.debug(
                            "Confirmed %s off in %.3fs (service_call_done=%s)",
                            cfg.heater_entity,
                            time.monotonic() - started_at,
                            call_task.done(),
                        )
                        return
                    state_changed.clear()
                    await state_changed.wait()
        except TimeoutError:
            if self._heater_is_on(cfg) is False:
                _LOGGER.debug(
                    "Confirmed %s off at timeout boundary after %.3fs (service_call_done=%s)",
                    cfg.heater_entity,
                    time.monotonic() - started_at,
                    call_task.done(),
                )
                return
            if not call_task.done():
                call_task.cancel()
            raise
        finally:
            unsubscribe()
            if call_task.done():
                if not call_checked and not call_task.cancelled():
                    err = call_task.exception()
                    if err is not None:
                        _LOGGER.debug(
                            "Turn-off call for %s ended with error: %s",
                            cfg.heater_entity,
                            err,
                        )
            else:
                call_task.add_done_callback(_consume_turn_off_result)

    async def async_set_max_power(self, watts: float) -> None:
        """Change the contracted power limit (persisted)."""
        self.max_power = float(watts)
        self._async_persist()
        await self.async_refresh()
        self._async_check_overpower()

    def is_runtime_only_update(self, options: Any) -> bool:
        """Return True if ``options`` is exactly what this coordinator persisted."""
        return self._expected_options is not None and dict(options) == self._expected_options

    # ── Persistence ───────────────────────────────────────────────────────

    @callback
    def _async_persist(self) -> None:
        """Write runtime values back into the config entry options."""
        options = copy.deepcopy(dict(self.config_entry.options))
        options[CONF_MAX_POWER] = self.max_power
        for room in options.get(CONF_ROOMS, []):
            if cfg := self.room_configs.get(room.get(CONF_ROOM_ID)):
                room[CONF_TARGET_TEMP] = cfg.target_temp
                room[CONF_ENABLED] = cfg.enabled
        self._expected_options = options
        self.hass.config_entries.async_update_entry(self.config_entry, options=options)

    # ── State listener ────────────────────────────────────────────────────

    @callback
    def _async_on_state_change(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        if entity_id == self.power_sensor:
            now = time.monotonic()
            self._update_pending_power(now)
            self._update_pending_shed_power(now)
            self._async_check_overpower()
            self._update_start_stability(now)
            if self._transfer is not None or self._async_power_freed_for_waiting_room():
                self._async_schedule_refresh()
            # Keep the power sensors live without resetting the refresh timer.
            self._async_publish()
            return

        if entity_id == self.voltage_sensor:
            now = time.monotonic()
            self._update_start_stability(now)
            if self._async_power_freed_for_waiting_room():
                self._async_schedule_refresh()
            return

        if entity_id in self._power_sensor_radiators:
            now = time.monotonic()
            for radiator_id in self._power_sensor_radiators[entity_id]:
                self._update_radiator_power_learning(radiator_id, now)
            self._update_start_stability(now)
            if self._async_power_freed_for_waiting_room():
                self._async_schedule_refresh()
            return

        if entity_id in self.radiators:
            old_state = event.data.get("old_state")
            old_unavailable = old_state is None or old_state.state in (
                STATE_UNKNOWN,
                STATE_UNAVAILABLE,
            )
            new_unavailable = self._heater_is_on(self.radiators[entity_id]) is None
            if (
                (self._transfer is not None and entity_id == self._transfer.previous)
                or old_unavailable != new_unavailable
            ):
                self._async_schedule_refresh()
            self._async_publish()
            return

        # A temperature sensor changed.
        self._async_schedule_refresh()

    @callback
    def _async_schedule_refresh(self) -> None:
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), f"{DOMAIN}_request_refresh"
        )

    @callback
    def _async_power_freed_for_waiting_room(self) -> bool:
        now = time.monotonic()
        if self._in_power_ok_grace(now):
            return False
        available = self.get_available_power()
        if available is None:
            return False
        for radiator in self._waiting_radiators():
            entity_id = radiator.heater_entity
            if self._in_radiator_cooldown(entity_id, now, available):
                continue
            if available < self._required_power(radiator, now):
                continue
            dwell = self._start_stability_seconds(radiator)
            ready_since = self.radiator_states[entity_id].power_ready_since
            if (
                entity_id == self._transfer_bypass_entity
                or dwell <= 0
                or (ready_since is not None and now - ready_since >= dwell)
            ):
                return True
        return False

    # ── Overpower handling ────────────────────────────────────────────────

    @callback
    def _async_check_overpower(self) -> None:
        """Start (or cancel) the overpower grace timer based on the measurement."""
        current = self.get_current_power()
        pending_shed = self._pending_shed_power(time.monotonic()) if current is not None else 0.0
        effective = None if current is None else current - pending_shed
        task_running = self._overpower_task is not None and not self._overpower_task.done()

        if effective is not None and effective > self.max_power:
            if not task_running:
                _LOGGER.debug(
                    "Overpower detected: current=%.0fW pending_shed=%.0fW effective=%.0fW max=%.0fW excess=%.0fW; starting %ss grace timer",
                    current,
                    pending_shed,
                    effective,
                    self.max_power,
                    effective - self.max_power,
                    OVERPOWER_GRACE_SECONDS,
                )
                self._overpower_task = self.config_entry.async_create_background_task(
                    self.hass, self._async_handle_overpower(), f"{DOMAIN}_overpower"
                )
        elif task_running and not self._shedding and effective is not None:
            # Back under the limit during the grace period: nothing to do.
            _LOGGER.debug(
                "Overpower cleared during grace period: current=%.0fW pending_shed=%.0fW effective=%.0fW max=%.0fW",
                current,
                pending_shed,
                effective,
                self.max_power,
            )
            self._overpower_task.cancel()
            self._overpower_task = None

    async def _async_handle_overpower(self) -> None:
        await asyncio.sleep(OVERPOWER_GRACE_SECONDS)
        self._shedding = True
        try:
            async with self._lock:
                await self._async_shed_load()
        finally:
            self._shedding = False
        self._async_publish()

    async def _async_shed_load(self) -> None:
        """Switch off supports first and only credit a reported shutdown."""
        current = self.get_current_power()
        if current is None:
            return
        pending_shed = self._pending_shed_power(time.monotonic())
        effective = current - pending_shed
        if effective <= self.max_power:
            return
        excess = effective - self.max_power
        shed_check_now = time.monotonic()
        victims = sorted(
            (
                entity_id for entity_id, radiator in self.radiators.items()
                if (self.radiator_states[entity_id].permission or self._heater_is_on(radiator))
                and not self._is_metered_idle(entity_id, shed_check_now)
            ),
            key=self._shed_order,
        )
        if not victims:
            _LOGGER.warning("Over power budget by %.0f W with no managed radiator running", excess)
            return

        _LOGGER.debug(
            "Load shedding: current=%.0fW pending_shed=%.0fW effective=%.0fW max=%.0fW excess=%.0fW victims=%s",
            current,
            pending_shed,
            effective,
            self.max_power,
            excess,
            victims,
        )
        self._last_shed_at = time.monotonic()
        for entity_id in victims:
            radiator = self.radiators[entity_id]
            state = self.radiator_states[entity_id]
            prev_granted_at = state.granted_at
            power_before_off = self.get_current_power()
            credited_w = self._releasable_power(entity_id, time.monotonic())
            confirmed_off = False
            try:
                await self._async_confirm_heater_off(radiator)
            except (HomeAssistantError, vol.Invalid, TimeoutError) as err:
                _LOGGER.warning(
                    "Radiator %s did not confirm shutdown during load shedding (%s; state=%s)",
                    entity_id,
                    type(err).__name__,
                    getattr(self.hass.states.get(entity_id), "state", None),
                )
            else:
                confirmed_off = True
                excess -= credited_w
                state.granted_at = None
                state.pending_w = 0.0
            finally:
                shed_now = time.monotonic()
                was_recent_restart = (
                    state.shed_at is not None
                    and (
                        (prev_granted_at is not None and shed_now - prev_granted_at < SHED_HEALTHY_RUN_SECONDS)
                        or (prev_granted_at is None and shed_now - state.shed_at < SHED_BACKOFF_RESET_SECONDS)
                    )
                )
                state.shed_streak = state.shed_streak + 1 if was_recent_restart else 1
                cooldown = min(
                    SHED_COOLDOWN_SECONDS * (2 ** (state.shed_streak - 1)),
                    SHED_MAX_COOLDOWN_SECONDS,
                )
                hysteresis_duration = (
                    max(SHED_HYSTERESIS_SECONDS, cooldown + 60)
                    if state.shed_streak >= 2
                    else 0
                )
                state.shed_at = shed_now
                state.shed_cooldown_until = shed_now + cooldown
                state.shed_hysteresis_until = (
                    shed_now + hysteresis_duration if hysteresis_duration > 0 else None
                )
                state.off_since = shed_now
                state.power_ready_since = None
                state.permission = False
                state.min_on_time = False
                state.last_command_at = shed_now
                if confirmed_off:
                    power_after_off = self.get_current_power()
                    drop = (
                        max(0.0, power_before_off - power_after_off)
                        if power_before_off is not None and power_after_off is not None
                        else 0.0
                    )
                    before_total = sum(st.pending_shed_w for st in self.radiator_states.values())
                    after_total = self._update_pending_shed_power(shed_now)
                    absorbed_by_existing = max(0.0, before_total - after_total)
                    unabsorbed_drop = max(0.0, drop - absorbed_by_existing)
                    state.pending_shed_w = max(0.0, credited_w - unabsorbed_drop)
                _LOGGER.debug(
                    "Shed %s complete (remaining_excess=%.0fW, pending_shed_w=%.0fW, streak=%d, cooldown=%ds, hysteresis=%ds)",
                    entity_id,
                    excess,
                    state.pending_shed_w,
                    state.shed_streak,
                    cooldown,
                    hysteresis_duration,
                )
            if excess <= 0:
                break
        self._last_shed_at = time.monotonic()

    # ── Control cycle ─────────────────────────────────────────────────────

    async def _async_control_cycle(self) -> None:
        now = time.monotonic()
        for room_id in self.room_configs:
            self._update_demand(room_id, now)

        for entity_id, radiator in self.radiators.items():
            self._update_radiator_power_learning(entity_id, now)
            if self.radiator_states[entity_id].permission and not self._demanders(radiator):
                await self._async_set_permission(entity_id, False, "no linked room requests heat")

        self._async_check_overpower()
        await self._async_grant_permissions(now)
        self._initial_cycle = False
        await self._async_reconcile(now)

    def _room_in_min_on_time(self, room_id: str, now: float) -> bool:
        return any(
            (st := self.radiator_states[entity_id]).permission
            and st.granted_at is not None
            and now - st.granted_at < MIN_ON_TIME_SECONDS
            for entity_id in self.room_radiators.get(room_id, ())
        )

    def _update_demand(self, room_id: str, now: float) -> None:
        """Software thermostat with hysteresis and sensor-failure fail-safe."""
        cfg = self.room_configs[room_id]
        state = self.room_states[room_id]

        temp = self._read_temperature(cfg.temp_sensor)
        state.current_temp = temp

        if not cfg.enabled:
            state.demand = False
            state.temp_unavailable_since = None
            return

        if temp is None:
            if state.temp_unavailable_since is None:
                state.temp_unavailable_since = now
            elif state.demand and now - state.temp_unavailable_since >= SENSOR_UNAVAILABLE_TIMEOUT:
                _LOGGER.warning(
                    "Room %s: temperature sensor %s unavailable for more than %ss — "
                    "stopping heating for safety",
                    room_id, cfg.temp_sensor, SENSOR_UNAVAILABLE_TIMEOUT,
                )
                state.demand = False
            return

        state.temp_unavailable_since = None
        state.deficit = cfg.target_temp - temp
        old_demand = state.demand
        if temp <= cfg.target_temp - self.cold_tolerance:
            state.demand = True
        elif temp >= cfg.target_temp + self.hot_tolerance:
            if (
                temp >= cfg.target_temp + self.hot_tolerance + THERMOSTAT_MAX_OVERSHOOT
                or not self._room_in_min_on_time(room_id, now)
            ):
                state.demand = False
            elif old_demand:
                _LOGGER.debug(
                    "Room %s holding demand during min on-time (temp=%.2f, target=%.2f)",
                    room_id, temp, cfg.target_temp,
                )

        if state.demand != old_demand:
            _LOGGER.debug(
                "Room %s demand %s → %s (temp=%.2f, target=%.2f)",
                room_id, old_demand, state.demand, temp, cfg.target_temp,
            )

    def _in_power_ok_grace(self, now: float) -> bool:
        return self._last_shed_at is not None and now - self._last_shed_at < POWER_OK_GRACE_SECONDS

    def _early_release_surplus_w(self, entity_id: str) -> float:
        state = self.radiator_states[entity_id]
        if state.learned_power_w is not None or state.learned_conductance is not None:
            return SHED_EARLY_RELEASE_LEARNED_SURPLUS_W
        return SHED_EARLY_RELEASE_SURPLUS_W

    def _radiator_cooldown_until(
        self, entity_id: str, now: float, available: float | None = None
    ) -> float | None:
        state = self.radiator_states[entity_id]
        min_off_until = (
            state.off_since + MIN_OFF_TIME_SECONDS
            if state.off_since is not None and state.off_since + MIN_OFF_TIME_SECONDS > now
            else None
        )
        shed_until = (
            state.shed_cooldown_until
            if state.shed_cooldown_until is not None and state.shed_cooldown_until > now
            else None
        )
        if (
            shed_until is not None
            and min_off_until is None
            and available is not None
            and available >= self.get_effective_power(self.radiators[entity_id]) + self._early_release_surplus_w(entity_id)
        ):
            shed_until = None
        deadlines = [deadline for deadline in (min_off_until, shed_until) if deadline is not None]
        return max(deadlines) if deadlines else None

    def _in_radiator_cooldown(
        self, entity_id: str, now: float, available: float | None = None
    ) -> bool:
        return self._radiator_cooldown_until(entity_id, now, available) is not None

    def _in_radiator_shed_cooldown(self, entity_id: str, now: float) -> bool:
        until = self.radiator_states[entity_id].shed_cooldown_until
        return until is not None and now < until

    def _start_stability_seconds(self, radiator: Radiator) -> float:
        return (
            START_STABILITY_PRIMARY_SECONDS
            if radiator.primary
            else START_STABILITY_SUPPORT_SECONDS
        )

    def _update_start_stability(self, now: float) -> None:
        current = self.get_current_power()
        if current is None or current > self.max_power or self._shedding or self._in_power_ok_grace(now):
            for state in self.radiator_states.values():
                state.power_ready_since = None
            return

        waiting = self._waiting_radiators()
        waiting.sort(key=lambda radiator: (not radiator.primary, self._priority(radiator), radiator.order))
        waiting_ids = {radiator.heater_entity for radiator in waiting}
        for entity_id, state in self.radiator_states.items():
            if entity_id not in waiting_ids:
                state.power_ready_since = None

        remaining = self.max_power - current - self._pending_power(now)
        transfer = self._transfer
        for radiator in waiting:
            entity_id = radiator.heater_entity
            state = self.radiator_states[entity_id]
            if not radiator.primary and transfer is not None:
                state.power_ready_since = None
                continue
            if self._in_radiator_cooldown(entity_id, now, remaining):
                state.power_ready_since = None
                continue
            if transfer is not None and entity_id in (transfer.requested, transfer.previous):
                state.power_ready_since = None
                continue
            required = self._required_power(radiator, now)
            if remaining >= required:
                if state.power_ready_since is None:
                    state.power_ready_since = now
                    _LOGGER.debug(
                        "Headroom ready for %s (available=%.0fW >= required=%.0fW; waiting %ds stability)",
                        entity_id,
                        remaining,
                        required,
                        self._start_stability_seconds(radiator),
                    )
                remaining -= self.get_effective_power(radiator)
            else:
                if state.power_ready_since is not None:
                    _LOGGER.debug(
                        "Resetting stability timer for %s (available=%.0fW < required=%.0fW)",
                        entity_id,
                        remaining,
                        required,
                    )
                state.power_ready_since = None

    def _shed_hysteresis_margin(self, radiator: Radiator, now: float) -> float:
        state = self.radiator_states[radiator.heater_entity]
        if state.shed_streak < 2 or state.shed_hysteresis_until is None or now >= state.shed_hysteresis_until:
            return 0.0
        effective = self.get_effective_power(radiator)
        return float(max(SHED_HYSTERESIS_MIN_W, round(effective * SHED_HYSTERESIS_RATIO)))

    def _required_power(self, radiator: Radiator, now: float) -> float:
        return self.get_effective_power(radiator) + self._shed_hysteresis_margin(radiator, now)

    def _update_pending_power(self, now: float) -> float:
        current = self.get_current_power()
        transferring = self._transfer.previous if self._transfer is not None else None
        for entity_id, state in self.radiator_states.items():
            if state.pending_w <= 0:
                continue
            eligible = (
                state.granted_at is not None
                and now - state.granted_at < PENDING_POWER_SECONDS
                and (
                    state.permission
                    or entity_id == transferring
                    or self._heater_is_on(self.radiators[entity_id]) is not False
                )
            )
            if not eligible:
                if state.granted_at is not None and now - state.granted_at >= PENDING_POWER_SECONDS:
                    _LOGGER.debug(
                        "Pending reservation expired for %s (%.0fW released)",
                        entity_id,
                        state.pending_w,
                    )
                state.pending_w = 0.0

        active = sorted(
            (
                (state.granted_at or 0.0, entity_id, state)
                for entity_id, state in self.radiator_states.items()
                if state.pending_w > 0
            ),
            key=lambda item: item[0],
        )
        if not active:
            self._pending_power_ref = current
            return 0.0

        if current is not None:
            if self._pending_power_ref is None:
                self._pending_power_ref = current
            elif current > self._pending_power_ref:
                old_ref = self._pending_power_ref
                rise = current - old_ref
                absorbed_total = 0.0
                for _, _, state in active:
                    absorbed = min(state.pending_w, rise)
                    state.pending_w -= absorbed
                    rise -= absorbed
                    absorbed_total += absorbed
                    if rise <= 0:
                        break
                self._pending_power_ref = current
                remaining = sum(state.pending_w for _, _, state in active)
                if absorbed_total > 0:
                    _LOGGER.debug(
                        "Pending power reduced by %.0fW (current=%.0fW, ref=%.0fW, remaining=%.0fW)",
                        absorbed_total,
                        current,
                        old_ref,
                        remaining,
                    )
                return remaining

        return sum(state.pending_w for _, _, state in active)

    def _pending_power(self, now: float) -> float:
        return self._update_pending_power(now)

    def _update_pending_shed_power(self, now: float) -> float:
        current = self.get_current_power()
        for entity_id, state in self.radiator_states.items():
            if state.pending_shed_w <= 0:
                continue
            eligible = (
                state.shed_at is not None
                and now - state.shed_at < PENDING_SHED_SECONDS
                and not state.permission
                and self._heater_is_on(self.radiators[entity_id]) is False
            )
            if not eligible:
                if state.shed_at is not None and now - state.shed_at >= PENDING_SHED_SECONDS:
                    _LOGGER.debug(
                        "Pending shed credit expired for %s (%.0fW released)",
                        entity_id,
                        state.pending_shed_w,
                    )
                state.pending_shed_w = 0.0

        active = sorted(
            (
                (state.shed_at or 0.0, entity_id, state)
                for entity_id, state in self.radiator_states.items()
                if state.pending_shed_w > 0
            ),
            key=lambda item: item[0],
        )
        if not active:
            self._pending_shed_ref = current
            return 0.0

        if current is not None:
            if self._pending_shed_ref is None:
                self._pending_shed_ref = current
            elif current < self._pending_shed_ref:
                old_ref = self._pending_shed_ref
                drop = old_ref - current
                absorbed_total = 0.0
                for _, _, state in active:
                    absorbed = min(state.pending_shed_w, drop)
                    state.pending_shed_w -= absorbed
                    drop -= absorbed
                    absorbed_total += absorbed
                    if drop <= 0:
                        break
                self._pending_shed_ref = current
                remaining = sum(state.pending_shed_w for _, _, state in active)
                if absorbed_total > 0:
                    _LOGGER.debug(
                        "Pending shed credit reduced by %.0fW (current=%.0fW, ref=%.0fW, remaining=%.0fW)",
                        absorbed_total,
                        current,
                        old_ref,
                        remaining,
                    )
                return remaining

        return sum(state.pending_shed_w for _, _, state in active)

    def _pending_shed_power(self, now: float) -> float:
        return self._update_pending_shed_power(now)

    def _demanders(self, radiator: Radiator, *, fresh: bool = False) -> list[str]:
        return [
            room_id for room_id in radiator.room_ids
            if (state := self.room_states.get(room_id)) is not None
            and self.room_configs[room_id].enabled
            and state.demand
            and (not fresh or state.current_temp is not None)
        ]

    def _priority(self, radiator: Radiator) -> tuple[int, float]:
        return min(
            ((self.room_configs[room_id].priority, -self.room_states[room_id].deficit)
             for room_id in self._demanders(radiator)),
            default=(MAX_PRIORITY + 1, 0.0),
        )

    def _shed_order(self, entity_id: str) -> tuple[bool, int, float, int]:
        radiator = self.radiators[entity_id]
        priority, deficit = self._priority(radiator)
        return radiator.primary, -priority, -deficit, -radiator.order

    def _waiting_radiators(self) -> list[Radiator]:
        return [
            radiator for entity_id, radiator in self.radiators.items()
            if not self.radiator_states[entity_id].permission
            and self._demanders(radiator, fresh=True)
            and self._heater_is_on(radiator) is not None
        ]

    def _update_transfer(self, waiting: set[str]) -> None:
        transfer = self._transfer
        if transfer is None:
            if self._transfer_bypass_entity is not None and self._transfer_bypass_entity not in waiting:
                self._transfer_bypass_entity = None
            return
        previous = self.hass.states.get(transfer.previous)
        power = self.hass.states.get(self.power_sensor)
        completed_handover = (
            transfer.requested in waiting
            and transfer.previous in self.radiators
            and previous is not None and previous.state == STATE_OFF
            and power is not None and power.last_reported >= previous.last_changed
            and (transfer.last_power_report is None or power.last_reported > transfer.last_power_report)
        )
        if completed_handover:
            self._transfer_bypass_entity = transfer.requested
            _LOGGER.debug(
                "Completed power transfer %s -> %s (bypassing start stability)",
                transfer.previous,
                transfer.requested,
            )
            self._transfer = None
        elif transfer.requested not in waiting or transfer.previous not in self.radiators:
            if self._transfer_bypass_entity == transfer.requested:
                self._transfer_bypass_entity = None
            _LOGGER.debug(
                "Clearing power transfer %s -> %s",
                transfer.previous,
                transfer.requested,
            )
            self._transfer = None

    async def _async_grant_permissions(self, now: float) -> None:
        current = self.get_current_power()
        if current is None:
            if not self._power_unavailable_logged:
                _LOGGER.warning("Power sensor %s is unavailable or invalid; heating starts are paused", self.power_sensor)
                self._power_unavailable_logged = True
            return
        self._power_unavailable_logged = False

        if current > self.max_power or self._shedding or self._in_power_ok_grace(now):
            for state in self.radiator_states.values():
                state.power_ready_since = None
            _LOGGER.debug(
                "Grant cycle paused (current=%.0fW, max=%.0fW, shedding=%s, global_cooldown=%s)",
                current,
                self.max_power,
                self._shedding,
                self._in_power_ok_grace(now),
            )
            return

        waiting = self._waiting_radiators()
        self._update_transfer({radiator.heater_entity for radiator in waiting})
        self._update_start_stability(now)
        pending = self._pending_power(now)
        available = self.max_power - current - pending
        waiting.sort(key=lambda radiator: (not radiator.primary, self._priority(radiator), radiator.order))
        if waiting:
            _LOGGER.debug(
                "Grant cycle: current=%.0fW pending=%.0fW available=%.0fW max=%.0fW waiting=%s transfer=%s",
                current,
                pending,
                available,
                self.max_power,
                [radiator.heater_entity for radiator in waiting],
                f"{self._transfer.previous}->{self._transfer.requested}" if self._transfer else None,
            )
        unmet_primary = False
        for radiator in waiting:
            entity_id = radiator.heater_entity
            transfer = self._transfer
            if not radiator.primary and transfer is not None:
                _LOGGER.debug(
                    "Skipping support %s: active power transfer %s -> %s",
                    entity_id,
                    transfer.previous,
                    transfer.requested,
                )
                break
            if self._heater_is_on(radiator) is None:
                continue
            raw_shed_until = self.radiator_states[entity_id].shed_cooldown_until
            cooldown_until = self._radiator_cooldown_until(entity_id, now, available)
            if cooldown_until is not None:
                _LOGGER.debug(
                    "Skipping %s: cooldown active (%.0fs remaining)",
                    entity_id,
                    cooldown_until - now,
                )
                continue
            if raw_shed_until is not None and raw_shed_until > now:
                _LOGGER.debug(
                    "Early-releasing %s from shed backoff (available=%.0fW >= %.0fW + %.0fW surplus)",
                    entity_id,
                    available,
                    self.get_effective_power(radiator),
                    self._early_release_surplus_w(entity_id),
                )
            effective_w = self.get_effective_power(radiator)
            margin = self._shed_hysteresis_margin(radiator, now)
            required = effective_w + margin
            if (
                available >= required
                and (transfer is None or entity_id not in (transfer.requested, transfer.previous))
            ):
                dwell = self._start_stability_seconds(radiator)
                bypass = (
                    self._initial_cycle
                    or entity_id == self._transfer_bypass_entity
                    or dwell <= 0
                )
                ready_since = self.radiator_states[entity_id].power_ready_since
                if bypass or (ready_since is not None and now - ready_since >= dwell):
                    if entity_id == self._transfer_bypass_entity:
                        self._transfer_bypass_entity = None
                    await self._async_set_permission(
                        entity_id,
                        True,
                        "power available",
                        min_on_time=True,
                    )
                    available -= effective_w
                    continue
                elapsed = 0.0 if ready_since is None else now - ready_since
                _LOGGER.debug(
                    "Deferring %s: waiting for stable headroom (%.0fs/%ds)",
                    entity_id,
                    elapsed,
                    dwell,
                )
                # Reserve headroom so lower-priority radiators cannot steal it during dwell.
                available -= effective_w
                continue
            if transfer is not None and entity_id in (transfer.requested, transfer.previous):
                _LOGGER.debug(
                    "Skipping %s: blocked by active transfer %s -> %s",
                    entity_id,
                    transfer.previous,
                    transfer.requested,
                )
            elif available < required:
                _LOGGER.debug(
                    "Skipping %s: insufficient power (available=%.0fW < required=%.0fW, effective=%.0fW + hysteresis=%.0fW)",
                    entity_id,
                    available,
                    required,
                    effective_w,
                    margin,
                )
            if not radiator.primary:
                continue
            unmet_primary = True
            if transfer is None:
                victim = self._preemption_victim(radiator, required - available, now)
                if victim is not None:
                    power_sample = self.hass.states.get(self.power_sensor)
                    self._transfer = PowerTransfer(
                        victim, entity_id, power_sample.last_reported if power_sample else None
                    )
                    _LOGGER.debug(
                        "Starting preemption transfer %s -> %s (shortfall=%.0fW)",
                        victim,
                        entity_id,
                        required - available,
                    )
                    await self._async_set_permission(victim, False, f"power requested by {entity_id}")
                else:
                    _LOGGER.debug(
                        "No eligible preemption victim for %s (shortfall=%.0fW)",
                        entity_id,
                        required - available,
                    )

    def _preemption_victim(self, requested: Radiator, shortfall: float, now: float) -> str | None:
        """Choose the first radiator to stop if eligible loads can cover the shortfall."""
        if shortfall <= 0:
            return None
        priority, deficit = self._priority(requested)
        candidates = []
        for entity_id, radiator in self.radiators.items():
            state = self.radiator_states[entity_id]
            if not state.permission or self._heater_is_on(radiator) is not True:
                continue
            if (
                state.granted_at is not None
                and now - state.granted_at < MIN_ON_TIME_SECONDS
            ):
                continue
            if radiator.primary:
                if set(requested.room_ids).intersection(radiator.room_ids):
                    continue
                other_priority, other_deficit = self._priority(radiator)
                if other_priority <= priority and (
                    other_priority < priority or other_deficit - deficit < PREEMPT_DEFICIT_MARGIN
                ):
                    continue
            if self._releasable_power(entity_id, now) <= 0:
                continue
            candidates.append(entity_id)
        if sum(self._releasable_power(entity_id, now) for entity_id in candidates) < shortfall:
            return None
        return min(candidates, key=self._shed_order)

    async def _async_reconcile(self, now: float) -> None:
        """Make the real heaters match the desired state.

        Covers restarts/reloads (heaters left ON with no permission), failed
        commands and manual changes made outside of the controller.
        """
        for entity_id, cfg in self.radiators.items():
            state = self.radiator_states[entity_id]
            actual = self._heater_is_on(cfg)
            if actual is None or actual == state.permission:
                continue
            if (
                state.last_command_at is not None
                and now - state.last_command_at < RECONCILE_COOLDOWN_SECONDS
            ):
                continue
            _LOGGER.info(
                "Radiator %s is %s but should be %s — correcting",
                entity_id,
                "on" if actual else "off", "on" if state.permission else "off",
            )
            await self._async_apply_heater(entity_id, state.permission)

    # ── Actuators ─────────────────────────────────────────────────────────

    async def _async_set_permission(
        self, entity_id: str, active: bool, reason: str, *, min_on_time: bool = False
    ) -> None:
        state = self.radiator_states[entity_id]
        now = time.monotonic()
        if active:
            self._update_pending_power(now)
            state.granted_at = now
            state.pending_w = self.get_effective_power(self.radiators[entity_id])
            state.pending_shed_w = 0.0
            state.off_since = None
            state.power_ready_since = None
        else:
            state.off_since = now
            state.power_ready_since = None
        state.permission = active
        state.min_on_time = active
        _LOGGER.info("Radiator %s: permission %s (%s)", entity_id, "granted" if active else "revoked", reason)
        await self._async_apply_heater(entity_id, active)

    async def _async_apply_heater(self, entity_id: str, active: bool) -> None:
        cfg = self.radiators[entity_id]
        self.radiator_states[entity_id].last_command_at = time.monotonic()
        try:
            if not active:
                await self._async_turn_heater_off(cfg)
            elif cfg.heater_type == HEATER_TYPE_CLIMATE:
                await self._async_turn_climate_on(cfg)
            else:
                await self.hass.services.async_call(
                    "switch",
                    "turn_on",
                    {ATTR_ENTITY_ID: cfg.heater_entity},
                    blocking=False,
                )
        except (HomeAssistantError, vol.Invalid) as err:
            _LOGGER.error(
                "Could not turn %s radiator %s: %s",
                "on" if active else "off", entity_id, err,
            )

    async def _async_turn_heater_off(self, cfg: Radiator, *, blocking: bool = False) -> None:
        if cfg.heater_type == HEATER_TYPE_CLIMATE:
            await self.hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {ATTR_ENTITY_ID: cfg.heater_entity, ATTR_HVAC_MODE: HVACMode.OFF},
                blocking=blocking,
            )
        else:
            await self.hass.services.async_call(
                "switch",
                "turn_off",
                {ATTR_ENTITY_ID: cfg.heater_entity},
                blocking=blocking,
            )

    async def _async_turn_climate_on(self, cfg: Radiator) -> None:
        # 1. Turn on the heater in the configured HVAC mode (e.g. "heat")
        await self.hass.services.async_call(
            "climate",
            "set_hvac_mode",
            {ATTR_ENTITY_ID: cfg.heater_entity, ATTR_HVAC_MODE: cfg.hvac_mode_heat},
            blocking=False,
        )

        # 2. Optionally push the hardware thermostat to its maximum temperature
        if cfg.force_max_temp:
            heater = self.hass.states.get(cfg.heater_entity)
            raw_max = heater.attributes.get(ATTR_MAX_TEMP) if heater is not None else None
            try:
                max_temp = float(raw_max) if raw_max is not None else FALLBACK_HEATER_MAX_TEMP
            except (TypeError, ValueError):
                max_temp = FALLBACK_HEATER_MAX_TEMP
            if not isfinite(max_temp):
                max_temp = FALLBACK_HEATER_MAX_TEMP
            try:
                await self.hass.services.async_call(
                    "climate",
                    "set_temperature",
                    {ATTR_ENTITY_ID: cfg.heater_entity, ATTR_TEMPERATURE: max_temp},
                    blocking=False,
                )
            except (HomeAssistantError, vol.Invalid) as err:
                _LOGGER.debug(
                    "Could not set max temperature on %s: %s",
                    cfg.heater_entity,
                    err,
                )


    def _heater_is_on(self, cfg: Radiator) -> bool | None:
        state = self.hass.states.get(cfg.heater_entity)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        if cfg.heater_type == HEATER_TYPE_CLIMATE:
            return state.state != HVACMode.OFF
        if state.state == STATE_ON:
            return True
        return False if state.state == STATE_OFF else None

    # ── Helpers ───────────────────────────────────────────────────────────

    def _read_temperature(self, entity_id: str) -> float | None:
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        try:
            value = float(state.state)
            unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) or UnitOfTemperature.CELSIUS
            value = TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
        except (HomeAssistantError, KeyError, TypeError, ValueError):
            return None
        return value if isfinite(value) else None

    def _radiator_snapshot(self, entity_id: str, now: float) -> dict[str, Any]:
        radiator = self.radiators[entity_id]
        command = self.radiator_states[entity_id]
        reported = self.hass.states.get(entity_id)
        actual = self._heater_is_on(radiator)
        snapshot = {
            "entity_id": entity_id,
            "role": "primary" if radiator.primary else (
                "shared" if len(radiator.room_ids) > 1 else "support"
            ),
            "room_ids": list(radiator.room_ids),
            "power_w": radiator.power_w,
            "effective_power_w": round(self.get_effective_power(radiator)),
            "permission": command.permission,
            "reported_state": reported.state if reported else STATE_UNAVAILABLE,
            "hvac_action": reported.attributes.get(ATTR_HVAC_ACTION) if reported else None,
            "needs_attention": (
                actual is None or (
                    actual != command.permission
                    and (command.last_command_at is None or now - command.last_command_at >= HEATER_SHUTDOWN_TIMEOUT)
                )
            ),
        }
        if radiator.power_sensor:
            measured = self.get_radiator_power(entity_id)
            snapshot["power_sensor"] = radiator.power_sensor
            snapshot["measured_power_w"] = round(measured, 1) if measured is not None else None
        return snapshot

    @callback
    def _async_publish(self) -> None:
        """Push a new snapshot to entities without resetting the refresh timer."""
        snapshot = self._build_snapshot()
        if snapshot == self.data:
            return
        self.data = snapshot
        self.async_update_listeners()

    def _build_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        current = self.get_current_power()
        available = None if current is None else self.max_power - current - self._pending_power(now)
        power_block = None
        if current is None:
            power_block = WAIT_POWER_SENSOR
        elif current > self.max_power or self._shedding:
            power_block = WAIT_OVERPOWER
        elif self._in_power_ok_grace(now):
            power_block = WAIT_COOLDOWN

        radiators = {
            entity_id: self._radiator_snapshot(entity_id, now) for entity_id in self.radiators
        }
        return {
            "available_power": available,
            "max_power": self.max_power,
            "current_power": current,
            "rooms": {
                room_id: {
                    "name": cfg.room_name,
                    "enabled": cfg.enabled,
                    "status": self.room_status(room_id),
                    "waiting_reason": self._room_waiting_reason(room_id, available, power_block, now),
                    "demand": self.room_states[room_id].demand,
                    "permission": self.room_has_permission(room_id),
                    "deficit": self.room_states[room_id].deficit,
                    "current_temp": self.room_states[room_id].current_temp,
                    "target_temp": cfg.target_temp,
                    "power_w": cfg.power_w,
                    "priority": cfg.priority,
                    "radiators": [
                        radiators[entity_id] for entity_id in self.room_radiators.get(room_id, ())
                    ],
                }
                for room_id, cfg in self.room_configs.items()
            },
        }
