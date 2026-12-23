"""Integration tests run inside an official Home Assistant container."""

import asyncio
from collections import Counter
from pathlib import Path
from shutil import copytree
import sys
import time
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import patch

from homeassistant import loader
from homeassistant.bootstrap import async_from_config_dict
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.entity import Entity

DOMAIN = "power_heating_controller"
POWER = "sensor.home_power"
TEMPERATURE = "sensor.room_temperature"
HEATER = "switch.office_heater"
REPLACEMENT = "switch.replacement"
CLIMATE_HEATER = "climate.office_heater"
CLIMATE_REPLACEMENT = "climate.replacement"
HALL = "switch.hall_radiator"
BEDROOM = "switch.bedroom_heater"
BEDROOM_TEMP = "sensor.bedroom_temperature"


class TestPowerHeatingController(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = self.enterContext(TemporaryDirectory())
        source = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
        copytree(source, Path(config) / "custom_components" / DOMAIN)
        self.addCleanup(self._unmount_config, config)
        self.hass = hass = HomeAssistant(config)
        self.addAsyncCleanup(hass.async_stop)
        loader.async_setup(hass)
        config = {"climate": {}, "persistent_notification": {}}
        self.assertIs(await async_from_config_dict(config, hass), hass)
        self.commands = []
        self.shutdown = "delayed"
        self.off_reported = asyncio.Event()
        for heater in (HEATER, REPLACEMENT):
            hass.states.async_set(heater, "off")
        for heater in (CLIMATE_HEATER, CLIMATE_REPLACEMENT):
            hass.states.async_set(heater, "off", {"hvac_modes": ["off", "heat", "auto"]})
        hass.services.async_register("switch", "turn_on", self._heater_command)
        hass.services.async_register("switch", "turn_off", self._heater_command)
        hass.services.async_register("climate", "set_hvac_mode", self._heater_command)
        self._power(3000)
        self._temperature(19)

    @staticmethod
    def _unmount_config(config):
        # Python caches the custom_components namespace from each isolated instance.
        for module in tuple(sys.modules):
            if module == "custom_components" or module.startswith("custom_components."):
                del sys.modules[module]
        if config in sys.path:
            sys.path.remove(config)

    def _power(self, watts):
        self.hass.states.async_set(POWER, str(watts), {"unit_of_measurement": "W"})

    def _temperature(self, degrees):
        self.hass.states.async_set(
            TEMPERATURE, str(degrees), {"device_class": "temperature", "unit_of_measurement": "°C"}
        )

    async def _heater_command(self, call):
        entity_id = call.data["entity_id"]
        state = call.data.get("hvac_mode", "on" if call.service == "turn_on" else "off")
        self.commands.append((entity_id, state))
        attributes = self.hass.states.get(entity_id).attributes
        if state != "off":
            self.hass.states.async_set(entity_id, state, attributes)
        elif self.shutdown == "error":
            raise HomeAssistantError("Simulated shutdown failure")
        elif self.shutdown == "delayed":
            self.hass.loop.call_later(0.01, self._report_off, entity_id, attributes)

    def _report_off(self, entity_id, attributes):
        self.hass.states.async_set(entity_id, "off", attributes)
        self.off_reported.set()

    async def _setup_room(self, heater=HEATER):
        hass = self.hass
        flow = hass.config_entries.flow
        result = await flow.async_init(DOMAIN, context={"source": "user"})
        heater_type = heater.split(".")[0]
        settings = {"target_temp": 21, "power_w": 1000, "priority": 1}
        if heater_type == "climate":
            settings.update(hvac_mode_heat="heat", force_max_temp=False)
        for step, values in (
            ("user", {"power_sensor": POWER, "max_power": 4500,
                      "cold_tolerance": 0.1, "hot_tolerance": 0.1}),
            ("room_heater_type", {"room_name": "Office", "heater_type": heater_type}),
            ("room_heater_entity", {"heater_entity": heater, "temp_sensor": TEMPERATURE}),
            ("room_settings", settings),
            ("add_another", {"add_another": False}),
        ):
            self.assertEqual(result["step_id"], step)
            result = await flow.async_configure(result["flow_id"], values)
        entry = result["result"]
        await hass.async_block_till_done()
        self.assertIs(entry.state, ConfigEntryState.LOADED)
        return entry

    def _room_entity_id(self, entry, kind):
        registry = entity_registry.async_get(self.hass)
        suffix = f"_office_{kind}"
        return next(
            entity.entity_id
            for entity in entity_registry.async_entries_for_config_entry(registry, entry.entry_id)
            if entity.unique_id.endswith(suffix)
        )

    async def _open_room_menu(self, entry, room_id):
        options = self.hass.config_entries.options
        result = await options.async_init(entry.entry_id)
        flow_id = result["flow_id"]
        result = await options.async_configure(flow_id, {"next_step_id": "select_room"})
        self.assertEqual(result["step_id"], "select_room")
        result = await options.async_configure(flow_id, {"room_id": room_id})
        self.assertEqual(result["step_id"], "room_menu")
        return result

    async def _edit_room(self, entry):
        result = await self._open_room_menu(entry, "office")
        result = await self.hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "edit_room"}
        )
        self.assertEqual(result["step_id"], "edit_room")
        return result["flow_id"]

    async def _add_bedroom(self, power_w=1000, priority=1):
        self.hass.states.async_set(BEDROOM, "off")
        self.hass.states.async_set(BEDROOM_TEMP, "23", {"unit_of_measurement": "°C"})
        await self.hass.services.async_call(DOMAIN, "add_room", {
            "room_name": "Bedroom", "heater_type": "switch", "heater_entity": BEDROOM,
            "temp_sensor": BEDROOM_TEMP, "power_w": power_w, "priority": priority,
        }, blocking=True)
        await self.hass.async_block_till_done()

    async def _open_radiator_form(self, entry, selection=None):
        options = self.hass.config_entries.options
        result = await options.async_init(entry.entry_id)
        flow_id = result["flow_id"]
        result = await options.async_configure(flow_id, {"next_step_id": "radiators"})
        self.assertEqual(result["step_id"], "radiators")
        if selection is None:
            result = await options.async_configure(flow_id, {"next_step_id": "add_radiator"})
        else:
            result = await options.async_configure(flow_id, {"next_step_id": "select_radiator"})
            self.assertEqual(result["step_id"], "select_radiator")
            result = await options.async_configure(flow_id, {"heater_entity": selection})
        self.assertEqual(result["step_id"], "radiator")
        return flow_id

    async def _add_hall(self, entry, rooms, power_w=600):
        self.hass.states.async_set(HALL, "off")
        flow_id = await self._open_radiator_form(entry)
        result = await self.hass.config_entries.options.async_configure(flow_id, {
            "heater_entity": HALL, "room_ids": rooms, "power_w": power_w, "radiator_order": 10,
        })
        self.assertEqual(result["type"], "create_entry", result)
        await self.hass.async_block_till_done()

    @staticmethod
    def _edited_fields(heater):
        return {
            "room_name": "Office", "heater_entity": heater, "temp_sensor": TEMPERATURE,
            "enabled": True, "target_temp": 21, "power_w": 1000, "priority": 1,
        }

    async def test_delete_confirms_shutdown_before_forgetting_room(self):
        entry = await self._setup_room()
        room_id = self._room_entity_id(entry, "climate")
        options = self.hass.config_entries.options
        flow_id = await self._edit_room(entry)
        result = await options.async_configure(
            flow_id, {**self._edited_fields(HEATER), "delete_room": True}
        )
        self.assertEqual(result["step_id"], "confirm_remove_room")
        self.assertEqual(self.hass.states.get(HEATER).state, "on")

        self.shutdown = "no_confirmation"
        from custom_components.power_heating_controller import coordinator

        with patch.object(coordinator, "HEATER_SHUTDOWN_TIMEOUT", 0.05):
            result = await options.async_configure(flow_id, {})
        self.assertEqual(result["errors"]["base"], "heater_shutdown_failed")
        self.assertEqual(entry.options["rooms"][0]["heater_entity"], HEATER)
        self.assertIsNotNone(self.hass.states.get(room_id))

        self.shutdown = "delayed"
        result = await options.async_configure(flow_id, {})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(self.hass.states.get(HEATER).state, "off")
        await self.hass.async_block_till_done()
        self.assertIsNone(self.hass.states.get(room_id))
        registry = device_registry.async_get(self.hass)
        self.assertTrue(all(
            device.name != "Office"
            for device in device_registry.async_entries_for_config_entry(registry, entry.entry_id)
        ))

    async def test_remove_service_surfaces_shutdown_error(self):
        entry = await self._setup_room(CLIMATE_HEATER)
        self.shutdown = "error"
        with self.assertRaises(ServiceValidationError) as raised:
            await self.hass.services.async_call(DOMAIN, "remove_room", {"room_id": "office"}, blocking=True)
        self.assertEqual(raised.exception.translation_key, "heater_shutdown_failed")
        self.assertEqual(entry.options["rooms"][0]["heater_entity"], CLIMATE_HEATER)

        self.shutdown = "delayed"
        await self.hass.services.async_call(DOMAIN, "remove_room", {"room_id": "office"}, blocking=True)
        self.assertEqual(self.hass.states.get(CLIMATE_HEATER).state, "off")
        self.assertEqual(entry.options["rooms"], [])

    async def test_replace_switch_requires_shutdown_and_keeps_entity(self):
        entry = await self._setup_room()
        room_id = self._room_entity_id(entry, "climate")
        options = self.hass.config_entries.options
        flow_id = await self._edit_room(entry)
        self.shutdown = "error"
        result = await options.async_configure(flow_id, self._edited_fields(REPLACEMENT))
        self.assertEqual(result["errors"]["base"], "heater_replacement_failed")
        self.assertEqual(entry.options["rooms"][0]["heater_entity"], HEATER)
        self.assertEqual(self.hass.states.get(REPLACEMENT).state, "off")

        self.shutdown = "delayed"
        result = await options.async_configure(flow_id, self._edited_fields(REPLACEMENT))
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(self.hass.states.get(HEATER).state, "off")
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(REPLACEMENT).state, "on")
        self.assertEqual(self._room_entity_id(entry, "climate"), room_id)
        self.assertEqual(self.commands[-2:], [(HEATER, "off"), (REPLACEMENT, "on")])

    async def test_replace_climate_only_switches_after_mode_selection(self):
        entry = await self._setup_room(CLIMATE_HEATER)
        options = self.hass.config_entries.options
        flow_id = await self._edit_room(entry)
        result = await options.async_configure(
            flow_id, {**self._edited_fields(CLIMATE_REPLACEMENT),
                      "hvac_mode_heat": "heat", "force_max_temp": False}
        )
        self.assertEqual(result["step_id"], "edit_room_hvac")
        self.assertEqual(self.hass.states.get(CLIMATE_HEATER).state, "heat")
        result = await options.async_configure(flow_id, {"hvac_mode_heat": "auto"})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(self.hass.states.get(CLIMATE_HEATER).state, "off")
        await self.hass.async_block_till_done()
        self.assertEqual(entry.options["rooms"][0]["hvac_mode_heat"], "auto")
        self.assertEqual(self.commands[-2:], [(CLIMATE_HEATER, "off"), (CLIMATE_REPLACEMENT, "auto")])

    async def test_power_burst_writes_only_changed_entities(self):
        self._temperature(22)
        entry = await self._setup_room()
        for room_index in range(3):
            heater = f"switch.extra_{room_index}"
            self.hass.states.async_set(heater, "off")
            await self.hass.services.async_call(DOMAIN, "add_room", {
                "room_name": f"Extra {room_index}", "heater_type": "switch",
                "heater_entity": heater, "temp_sensor": TEMPERATURE,
            }, blocking=True)
            await self.hass.async_block_till_done()

        registry = entity_registry.async_get(self.hass)
        related = {
            entity.entity_id: entity.unique_id
            for entity in entity_registry.async_entries_for_config_entry(registry, entry.entry_id)
        }
        writes = Counter()
        write_state = Entity.async_write_ha_state

        def count_write(entity):
            if entity.entity_id in related:
                writes[related[entity.entity_id]] += 1
            return write_state(entity)

        with patch.object(Entity, "async_write_ha_state", count_write):
            for reading in range(120):
                self._power(500 + reading)
                await asyncio.sleep(0)
            await self.hass.async_block_till_done()

        total = sum(writes.values())
        print(f"Power burst: 120 readings, {len(related)} entities, {total} state writes", flush=True)
        self.assertEqual(total, 240, writes)
        self.assertTrue(all(key.endswith(("_available_power", "_current_power")) for key in writes))
        self.assertEqual(entry.runtime_data.data["available_power"], 3881)

    async def test_overpower_still_schedules_shedding_on_first_reading(self):
        entry = await self._setup_room()
        from custom_components.power_heating_controller import coordinator

        reason_id = self._room_entity_id(entry, "waiting_reason")
        with patch.object(coordinator, "OVERPOWER_GRACE_SECONDS", 0.03):
            self._power(4900)
            await asyncio.sleep(0)
            task = entry.runtime_data._overpower_task
            self.assertIsNotNone(task)
            await asyncio.wait_for(task, timeout=1)
        await asyncio.wait_for(self.off_reported.wait(), timeout=1)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(HEATER).state, "off")
        self.assertEqual(self.hass.states.get(reason_id).state, "power_limit_exceeded")
        self._power(3000)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(reason_id).state, "cooldown")

    async def test_shared_radiator_is_counted_once_and_releases_power_safely(self):
        self._power(2000)
        entry = await self._setup_room()
        await self._add_bedroom()
        await self._add_hall(entry, ["office", "bedroom"])
        coordinator = entry.runtime_data
        self.assertEqual(self.hass.states.get(HALL).state, "on")
        self.assertEqual(self.commands.count((HALL, "on")), 1)
        self.assertEqual(coordinator._pending_power(time.monotonic()), 1600)
        snapshot = coordinator.data["rooms"]
        shared_office = next(r for r in snapshot["office"]["radiators"] if r["entity_id"] == HALL)
        shared_bedroom = next(r for r in snapshot["bedroom"]["radiators"] if r["entity_id"] == HALL)
        self.assertEqual(shared_office, shared_bedroom)
        self.assertEqual(shared_office["role"], "shared")
        self.assertFalse(coordinator.room_has_permission("bedroom"))
        for radiator in coordinator.radiator_states.values():
            if radiator.granted_at is not None:
                radiator.granted_at -= 181

        self.shutdown = "no_confirmation"
        self._power(3600)
        self.hass.states.async_set(BEDROOM_TEMP, "16")
        await coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(HALL).state, "on")
        self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
        self.assertEqual(coordinator.data["rooms"]["bedroom"]["waiting_reason"], "awaiting_shutdown")
        self.assertEqual(self.hass.states.get(HEATER).state, "on")

        # A meter update while the hall is still on is insufficient.
        self._power(3000)
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
        self.hass.states.async_set(HALL, "off")
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(BEDROOM).state, "off")

        self._power(3010)
        await coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(BEDROOM).state, "on")
        self.assertEqual(self.commands[-2:], [(HALL, "off"), (BEDROOM, "on")])
        self.assertEqual(self.hass.states.get(HEATER).state, "on")

    async def test_room_removal_keeps_shared_radiator_and_retires_dedicated_support(self):
        self._power(1700)
        entry = await self._setup_room()
        await self._add_bedroom()
        await self._add_hall(entry, ["office", "bedroom"])
        dedicated = "switch.office_support"
        self.hass.states.async_set(dedicated, "off")
        flow_id = await self._open_radiator_form(entry)
        result = await self.hass.config_entries.options.async_configure(flow_id, {
            "heater_entity": dedicated, "room_ids": ["office"], "power_w": 450,
            "radiator_order": 20,
        })
        self.assertEqual(result["type"], "create_entry", result)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(dedicated).state, "on")
        self.assertEqual(self.hass.states.get(HALL).state, "on")
        await self.hass.services.async_call(DOMAIN, "remove_room", {"room_id": "bedroom"}, blocking=True)
        await self.hass.async_block_till_done()
        self.assertEqual(entry.options["radiators"][0]["room_ids"], ["office"])
        self.assertNotIn((HALL, "off"), self.commands)
        await self.hass.services.async_call(DOMAIN, "remove_room", {"room_id": "office"}, blocking=True)
        await self.hass.async_block_till_done()
        self.assertEqual(entry.options["radiators"], [])
        self.assertEqual(self.hass.states.get(dedicated).state, "off")
        self.assertEqual(self.hass.states.get(HALL).state, "off")

    async def test_climate_support_uses_mode_picker_and_rejects_duplicate_entity(self):
        self._power(1500)
        entry = await self._setup_room()
        flow_id = await self._open_radiator_form(entry)
        options = self.hass.config_entries.options
        fields = {"room_ids": ["office"], "power_w": 600, "radiator_order": 10}
        result = await options.async_configure(flow_id, {**fields, "heater_entity": HEATER})
        self.assertEqual(result["errors"]["heater_entity"], "heater_already_configured")
        result = await options.async_configure(flow_id, {**fields, "heater_entity": CLIMATE_HEATER})
        self.assertEqual(result["step_id"], "radiator_hvac")
        result = await options.async_configure(flow_id, {"hvac_mode_heat": "auto", "force_max_temp": False})
        self.assertEqual(result["type"], "create_entry")
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(CLIMATE_HEATER).state, "auto")

        flow_id = await self._open_radiator_form(entry, CLIMATE_HEATER)
        result = await options.async_configure(flow_id, {
            **fields, "heater_entity": CLIMATE_HEATER, "delete_radiator": True,
        })
        self.assertEqual(result["step_id"], "confirm_remove_radiator")
        self.shutdown = "error"
        result = await options.async_configure(flow_id, {})
        self.assertEqual(result["errors"]["base"], "heater_shutdown_failed")
        self.assertEqual(self.hass.states.get(CLIMATE_HEATER).state, "auto")
        self.assertEqual(len(entry.options["radiators"]), 1)
        self.shutdown = "delayed"
        result = await options.async_configure(flow_id, {})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(self.hass.states.get(CLIMATE_HEATER).state, "off")
        self.assertEqual(entry.options["radiators"], [])

    async def test_radiator_menus_use_spanish_translations_and_filter_by_room(self):
        self._power(1500)
        entry = await self._setup_room()
        await self._add_bedroom()
        await self._add_hall(entry, ["office", "bedroom"])
        office_support = "switch.office_support"
        self.hass.states.async_set(office_support, "off")
        options = self.hass.config_entries.options

        spanish = await async_get_translations(self.hass, "es", "options", {DOMAIN})
        english = await async_get_translations(self.hass, "en", "options", {DOMAIN})
        prefix = f"component.{DOMAIN}.options.step."
        for translations in (spanish, english):
            self.assertNotIn("{", translations[prefix + "room_menu.title"])
            self.assertIn("{room}", translations[prefix + "room_menu.description"])
        self.assertEqual(
            spanish[prefix + "init.menu_options.radiators"], "Radiadores suplementarios y compartidos"
        )
        for menu in ("radiators", "room_menu"):
            self.assertEqual(spanish[prefix + menu + ".menu_options.add_radiator"], "Añadir radiador")
            self.assertEqual(
                spanish[prefix + menu + ".menu_options.select_radiator"], "Ver o editar radiadores"
            )

        room_menu = await self._open_room_menu(entry, "office")
        self.assertEqual(room_menu["description_placeholders"]["radiator_count"], "1")
        flow_id = room_menu["flow_id"]
        result = await options.async_configure(flow_id, {"next_step_id": "add_radiator"})
        room_field = next(key for key in result["data_schema"].schema if key.schema == "room_ids")
        self.assertEqual(room_field.default(), ["office"])
        result = await options.async_configure(flow_id, {
            "heater_entity": office_support, "power_w": 300, "radiator_order": 5,
        })
        self.assertEqual(result["type"], "create_entry", result)
        await self.hass.async_block_till_done()

        for room_id, expected in (("bedroom", [HALL]), ("office", [HALL, office_support])):
            room_menu = await self._open_room_menu(entry, room_id)
            self.assertEqual(room_menu["description_placeholders"]["radiator_count"], str(len(expected)))
            flow_id = room_menu["flow_id"]
            result = await options.async_configure(flow_id, {"next_step_id": "select_radiator"})
            selector, = result["data_schema"].schema.values()
            self.assertEqual([option["value"] for option in selector.config["options"]], expected)
            options.async_abort(flow_id)

        room_menu = await self._open_room_menu(entry, "bedroom")
        flow_id = room_menu["flow_id"]
        await options.async_configure(flow_id, {"next_step_id": "select_radiator"})
        result = await options.async_configure(flow_id, {"heater_entity": HALL})
        room_field = next(key for key in result["data_schema"].schema if key.schema == "room_ids")
        self.assertEqual(room_field.default(), ["office", "bedroom"])
        result = await options.async_configure(flow_id, {"power_w": 650})
        self.assertEqual(result["type"], "create_entry", result)
        await self.hass.async_block_till_done()

        flow_id = await self._open_radiator_form(entry, HALL)
        self.assertEqual(entry.options["radiators"][0]["power_w"], 650)
        self.assertEqual(entry.options["radiators"][0]["room_ids"], ["office", "bedroom"])
        options.async_abort(flow_id)

    async def test_primary_preemption_also_waits_for_confirmed_shutdown(self):
        entry = await self._setup_room()
        await self._add_bedroom()
        coordinator = entry.runtime_data
        coordinator.radiator_states[HEATER].granted_at -= 181
        self.shutdown = "no_confirmation"
        self._power(3900)
        self.hass.states.async_set(BEDROOM_TEMP, "16")
        await coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.assertIn((HEATER, "off"), self.commands)
        self.assertEqual(self.hass.states.get(HEATER).state, "on")
        self.assertEqual(self.hass.states.get(BEDROOM).state, "off")

    async def test_sensor_readings_validate_units_and_finite_values(self):
        self.hass.states.async_set(POWER, "0.5", {"unit_of_measurement": "kW"})
        self.hass.states.async_set(TEMPERATURE, "68", {"unit_of_measurement": "°F"})
        entry = await self._setup_room()
        coordinator = entry.runtime_data
        self.assertEqual(coordinator.get_current_power(), 500)
        self.assertAlmostEqual(coordinator.data["rooms"]["office"]["current_temp"], 20)
        for reading, unit in [("nan", "W"), ("-inf", "W"), ("250", "kWh")]:
            self.hass.states.async_set(POWER, reading, {"unit_of_measurement": unit})
            self.assertIsNone(coordinator.get_current_power())
        for reading, unit in [("nan", "°C"), ("-inf", "°C"), ("250", "W")]:
            self.hass.states.async_set(TEMPERATURE, reading, {"unit_of_measurement": unit})
            await coordinator.async_refresh()
            self.assertIsNone(coordinator.data["rooms"]["office"]["current_temp"])

    async def test_unavailable_primary_does_not_block_shared_or_support_radiator(self):
        self._temperature(22)
        self._power(2000)
        entry = await self._setup_room()
        await self._add_bedroom()
        await self._add_hall(entry, ["office", "bedroom"])
        coordinator = entry.runtime_data
        from custom_components.power_heating_controller import coordinator as coord_mod

        with (
            patch.object(coord_mod, "START_STABILITY_PRIMARY_SECONDS", 0),
            patch.object(coord_mod, "START_STABILITY_SUPPORT_SECONDS", 0),
        ):
            self.hass.states.async_set(HEATER, "unavailable")
            self._temperature(18)
            self.hass.states.async_set(BEDROOM_TEMP, "18", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()

            self.assertEqual(self.hass.states.get(BEDROOM).state, "on")
            self.assertEqual(self.hass.states.get(HALL).state, "on")
            self.assertTrue(coordinator.room_has_permission("office"))
            self.assertTrue(coordinator.room_has_permission("bedroom"))
            self.assertEqual(coordinator.data["rooms"]["office"]["status"], "heating")
            self.assertEqual(coordinator.data["rooms"]["bedroom"]["status"], "heating")
            self.assertEqual(coordinator.data["rooms"]["office"]["waiting_reason"], "not_waiting")
            self.assertEqual(coordinator.data["rooms"]["bedroom"]["waiting_reason"], "not_waiting")
            primary = next(
                r for r in coordinator.data["rooms"]["office"]["radiators"] if r["entity_id"] == HEATER
            )
            self.assertEqual(primary["reported_state"], "unavailable")
            self.assertFalse(primary["permission"])
            self.assertTrue(primary["needs_attention"])

            # Release active permissions and verify insufficient_power vs radiator_unavailable.
            self._temperature(22)
            self.hass.states.async_set(BEDROOM_TEMP, "23", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            await asyncio.sleep(0.03)
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(HALL).state, "off")
            coordinator.radiator_states[HALL].off_since = None

            self._power(4100)
            self._temperature(18)
            await coordinator.async_refresh()
            self.assertEqual(self.hass.states.get(HALL).state, "off")
            self.assertEqual(coordinator.data["rooms"]["office"]["status"], "waiting")
            self.assertEqual(coordinator.data["rooms"]["office"]["waiting_reason"], "insufficient_power")

            self.hass.states.async_set(HALL, "unavailable")
            await coordinator.async_refresh()
            self.assertEqual(coordinator.data["rooms"]["office"]["waiting_reason"], "radiator_unavailable")

            # Recovering the primary triggers an immediate refresh and grants permission.
            self._power(2000)
            self.hass.states.async_set(HEATER, "off")
            await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(HEATER).state, "on")
        self.assertEqual(coordinator.data["rooms"]["office"]["waiting_reason"], "not_waiting")

    async def test_support_radiator_uses_remaining_power_when_primary_does_not_fit(self):
        self._power(3000)
        entry = await self._setup_room()
        await self._add_bedroom(power_w=1500, priority=3)
        await self._add_hall(entry, ["office", "bedroom"], power_w=1000)
        coordinator = entry.runtime_data
        from custom_components.power_heating_controller import coordinator as coord_mod

        coordinator.radiator_states[HEATER].granted_at -= 181

        with (
            patch.object(coord_mod, "START_STABILITY_PRIMARY_SECONDS", 0),
            patch.object(coord_mod, "START_STABILITY_SUPPORT_SECONDS", 0),
        ):
            self._power(3800)
            self.hass.states.async_set(BEDROOM_TEMP, "16", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            self.assertEqual(self.hass.states.get(HEATER).state, "on")
            self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
            self.assertEqual(self.hass.states.get(HALL).state, "off")
            self.assertEqual(coordinator.data["rooms"]["bedroom"]["waiting_reason"], "insufficient_power")

            # 1000 W freed: not enough for Bedroom primary (1500 W), enough for shared Hall (1000 W).
            self._power(3500)
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(HEATER).state, "on")
            self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
            self.assertEqual(self.hass.states.get(HALL).state, "on")
            self.assertTrue(coordinator.radiator_states[HALL].min_on_time)
            self.assertEqual(coordinator.data["rooms"]["office"]["status"], "heating")
            self.assertEqual(coordinator.data["rooms"]["bedroom"]["status"], "heating")
            self.assertEqual(coordinator.data["rooms"]["office"]["waiting_reason"], "not_waiting")
            self.assertEqual(coordinator.data["rooms"]["bedroom"]["waiting_reason"], "not_waiting")

            # Anti-flapping: Hall is protected by min_on_time before MIN_ON_TIME_SECONDS elapses.
            coordinator.radiator_states[HALL].granted_at -= 35
            self._power(3950)
            await coordinator.async_refresh()
            self.assertEqual(self.hass.states.get(HALL).state, "on")
            self.assertIsNone(coordinator._transfer)

            # Once min_on_time expires, Bedroom primary can preempt Hall and take over.
            coordinator.radiator_states[HALL].granted_at -= 150
            await coordinator.async_refresh()
            self.assertIsNotNone(coordinator._transfer)
            self.assertEqual(coordinator._transfer.requested, BEDROOM)
            self.assertEqual(coordinator._transfer.previous, HALL)
            await asyncio.sleep(0.03)
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(HALL).state, "off")

            self._power(2900)
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "on")
            self.assertEqual(self.hass.states.get(HALL).state, "off")
            self.assertFalse(coordinator.radiator_states[HALL].min_on_time)

    async def test_active_transfer_still_blocks_support_from_stealing_power(self):
        self._power(2800)
        entry = await self._setup_room()
        await self._add_bedroom(power_w=1500, priority=1)
        await self._add_hall(entry, ["office"], power_w=600)

        extra_support = "switch.office_support"
        self.hass.states.async_set(extra_support, "off")
        flow_id = await self._open_radiator_form(entry)
        result = await self.hass.config_entries.options.async_configure(flow_id, {
            "heater_entity": extra_support, "room_ids": ["office"], "power_w": 600,
            "radiator_order": 20,
        })
        self.assertEqual(result["type"], "create_entry", result)
        await self.hass.async_block_till_done()

        coordinator = entry.runtime_data
        self._power(4000)
        for state in coordinator.radiator_states.values():
            if state.granted_at is not None:
                state.granted_at -= 181
        self.assertEqual(self.hass.states.get(HEATER).state, "on")
        self.assertEqual(self.hass.states.get(HALL).state, "on")
        self.assertEqual(self.hass.states.get(extra_support).state, "off")

        self.shutdown = "no_confirmation"
        self.hass.states.async_set(BEDROOM_TEMP, "16", {"unit_of_measurement": "°C"})
        await coordinator.async_refresh()
        self.assertIsNotNone(coordinator._transfer)
        self.assertEqual(coordinator._transfer.requested, BEDROOM)
        self.assertEqual(coordinator._transfer.previous, HALL)

        # Even with 1000 W available (>= extra_support 600 W), the active transfer blocks extra_support.
        self._power(3500)
        await coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.assertIsNotNone(coordinator._transfer)
        self.assertEqual(self.hass.states.get(extra_support).state, "off")

    async def test_load_shedding_confirms_off_even_when_service_call_blocks(self):
        self._power(2000)
        entry = await self._setup_room()
        await self._add_bedroom(power_w=1000, priority=2)
        coordinator = entry.runtime_data
        from custom_components.power_heating_controller import coordinator as coord_mod

        self.hass.states.async_set(BEDROOM_TEMP, "18", {"unit_of_measurement": "°C"})
        with (
            patch.object(coord_mod, "START_STABILITY_PRIMARY_SECONDS", 0),
            patch.object(coord_mod, "START_STABILITY_SUPPORT_SECONDS", 0),
        ):
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(HEATER).state, "on")
        self.assertEqual(self.hass.states.get(BEDROOM).state, "on")

        release_ack = asyncio.Event()

        async def _release():
            release_ack.set()

        self.addAsyncCleanup(_release)

        async def _slow_turn_off(call):
            entity_id = call.data["entity_id"]
            self.commands.append((entity_id, "off"))
            attributes = self.hass.states.get(entity_id).attributes
            self.hass.loop.call_later(0.01, self._report_off, entity_id, attributes)
            await release_ack.wait()

        self.hass.services.async_register("switch", "turn_off", _slow_turn_off)
        self._power(4000)
        with (
            patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03),
            patch.object(coord_mod, "HEATER_SHUTDOWN_TIMEOUT", 0.05),
            self.assertNoLogs("custom_components.power_heating_controller.coordinator", level="WARNING"),
        ):
            self._power(4900)
            await asyncio.sleep(0)
            task = coordinator._overpower_task
            self.assertIsNotNone(task)
            await asyncio.wait_for(task, timeout=1)

        self.assertFalse(release_ack.is_set())
        self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
        self.assertEqual(self.hass.states.get(HEATER).state, "on")
        self.assertFalse(coordinator.radiator_states[BEDROOM].permission)
        self.assertTrue(coordinator.radiator_states[HEATER].permission)
        self.assertIsNone(coordinator.radiator_states[BEDROOM].granted_at)
        self.assertEqual(coordinator.radiator_states[BEDROOM].pending_w, 0.0)
        release_ack.set()
        await self.hass.async_block_till_done()

    async def test_pending_power_does_not_double_count_when_meter_rises(self):
        self._power(2500)
        entry = await self._setup_room()
        await self._add_bedroom(power_w=1000, priority=1)
        coordinator = entry.runtime_data
        self.assertEqual(self.hass.states.get(HEATER).state, "on")
        self.assertEqual(coordinator._pending_power(time.monotonic()), 1000)
        self.assertEqual(coordinator.data["available_power"], 1000)

        # Meter jitter below the high-water mark must not drain reservations.
        for reading in (2450, 2500, 2480, 2500):
            self._power(reading)
            await asyncio.sleep(0)
        self.assertEqual(coordinator._pending_power(time.monotonic()), 1000)
        self.assertEqual(coordinator.data["available_power"], 1000)

        # A +900 W rise absorbs 900 W of the 1000 W reservation instead of double-counting.
        self._power(3400)
        await asyncio.sleep(0)
        self.assertEqual(coordinator._pending_power(time.monotonic()), 100)
        self.assertEqual(coordinator.data["available_power"], 1000)

        # Bedroom starts immediately without waiting PENDING_POWER_SECONDS.
        from custom_components.power_heating_controller import coordinator as coord_mod

        with (
            patch.object(coord_mod, "START_STABILITY_PRIMARY_SECONDS", 0),
            patch.object(coord_mod, "START_STABILITY_SUPPORT_SECONDS", 0),
        ):
            self.hass.states.async_set(BEDROOM_TEMP, "18", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(BEDROOM).state, "on")
        self.assertEqual(coordinator._pending_power(time.monotonic()), 1100)

        # A +950 W rise clears HEATER's remaining 100 W and absorbs 850 W of BEDROOM (FIFO).
        self._power(4350)
        await asyncio.sleep(0)
        self.assertEqual(coordinator.radiator_states[HEATER].pending_w, 0)
        self.assertEqual(coordinator.radiator_states[BEDROOM].pending_w, 150)
        self.assertEqual(coordinator._pending_power(time.monotonic()), 150)
        self.assertEqual(coordinator.data["available_power"], 0)

    async def test_shed_cooldown_exponential_backoff_and_hysteresis(self):
        self._power(2000)
        entry = await self._setup_room()
        await self._add_bedroom(power_w=1000, priority=2)
        kitchen = "switch.kitchen_heater"
        kitchen_temp = "sensor.kitchen_temperature"
        self.hass.states.async_set(kitchen, "off")
        self.hass.states.async_set(kitchen_temp, "23", {"unit_of_measurement": "°C"})
        await self.hass.services.async_call(DOMAIN, "add_room", {
            "room_name": "Kitchen", "heater_type": "switch", "heater_entity": kitchen,
            "temp_sensor": kitchen_temp, "power_w": 500, "priority": 3,
        }, blocking=True)
        await self.hass.async_block_till_done()

        coordinator = entry.runtime_data
        from custom_components.power_heating_controller import coordinator as coord_mod

        with (
            patch.object(coord_mod, "START_STABILITY_PRIMARY_SECONDS", 0),
            patch.object(coord_mod, "START_STABILITY_SUPPORT_SECONDS", 0),
        ):
            self.hass.states.async_set(BEDROOM_TEMP, "18", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(HEATER).state, "on")
            self.assertEqual(self.hass.states.get(BEDROOM).state, "on")

            # First shed: streak=1, cooldown=90s, no extra hysteresis yet.
            with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
                self._power(4900)
                await asyncio.sleep(0)
                await asyncio.wait_for(coordinator._overpower_task, timeout=1)
            await self.hass.async_block_till_done()
            bedroom_state = coordinator.radiator_states[BEDROOM]
            self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
            self.assertEqual(self.hass.states.get(HEATER).state, "on")
            self.assertEqual(bedroom_state.shed_streak, 1)
            self.assertAlmostEqual(bedroom_state.shed_cooldown_until - bedroom_state.shed_at, 90, places=6)
            self.assertIsNone(bedroom_state.shed_hysteresis_until)

            # After global 20s cooldown expires, BEDROOM stays in per-radiator cooldown,
            # while non-shed Kitchen can still start immediately.
            self._power(3000)
            coordinator._last_shed_at -= 25
            self.hass.states.async_set(kitchen_temp, "18", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
            self.assertEqual(coordinator.data["rooms"]["bedroom"]["waiting_reason"], "cooldown")
            self.assertEqual(self.hass.states.get(kitchen).state, "on")

            # Satisfy Kitchen so the restart check isolates BEDROOM's 1000W rated power.
            self.hass.states.async_set(kitchen_temp, "23", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            await asyncio.sleep(0.03)
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(kitchen).state, "off")

            # After streak-1 cooldown expires, 1020 W >= 1000 W restarts immediately (no extra hysteresis).
            bedroom_state.shed_cooldown_until -= 91
            bedroom_state.off_since -= 91
            self._power(3480)
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "on")

            # Rapid second shed before SHED_HEALTHY_RUN_SECONDS escalates to streak=2:
            # cooldown=180s, hysteresis=300s (50 W margin -> 1050 W required).
            with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
                self._power(4900)
                await asyncio.sleep(0)
                await asyncio.wait_for(coordinator._overpower_task, timeout=1)
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
            self.assertEqual(bedroom_state.shed_streak, 2)
            self.assertAlmostEqual(bedroom_state.shed_cooldown_until - bedroom_state.shed_at, 180, places=6)
            self.assertAlmostEqual(bedroom_state.shed_hysteresis_until - bedroom_state.shed_at, 300, places=6)

            # Expire streak-2 cooldown while hysteresis stays active: 1030 W < 1050 W required.
            bedroom_state.shed_cooldown_until -= 181
            bedroom_state.off_since -= 181
            coordinator._last_shed_at -= 25
            self._power(3470)
            await coordinator.async_refresh()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
            self.assertEqual(coordinator.data["rooms"]["bedroom"]["waiting_reason"], "insufficient_power")

            # 1060 W >= 1050 W required: BEDROOM restarts.
            self._power(3440)
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "on")

    async def test_pending_shed_power_prevents_over_shedding_while_meter_lags(self):
        self._power(2000)
        entry = await self._setup_room()
        await self._add_bedroom(power_w=1000, priority=2)
        coordinator = entry.runtime_data
        from custom_components.power_heating_controller import coordinator as coord_mod

        with (
            patch.object(coord_mod, "START_STABILITY_PRIMARY_SECONDS", 0),
            patch.object(coord_mod, "START_STABILITY_SUPPORT_SECONDS", 0),
        ):
            self.hass.states.async_set(BEDROOM_TEMP, "18", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(HEATER).state, "on")
        self.assertEqual(self.hass.states.get(BEDROOM).state, "on")

        # Shed BEDROOM (1000 W) for a 400 W excess while sensor.power stays stuck at 4900 W.
        with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
            self._power(4900)
            await asyncio.sleep(0)
            await asyncio.wait_for(coordinator._overpower_task, timeout=1)
        await self.hass.async_block_till_done()
        bedroom_state = coordinator.radiator_states[BEDROOM]
        self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
        self.assertEqual(self.hass.states.get(HEATER).state, "on")
        self.assertEqual(bedroom_state.pending_shed_w, 1000.0)
        self.assertEqual(coordinator._pending_shed_ref, 4900.0)

        # Upward jitter and stale 4900 W readings must not drain credit or shed HEATER.
        with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
            for reading in (4920, 4900):
                self._power(reading)
                await asyncio.sleep(0)
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
        self.assertTrue(coordinator._overpower_task.done())
        self.assertEqual(bedroom_state.pending_shed_w, 1000.0)
        self.assertEqual(self.hass.states.get(HEATER).state, "on")

        # A real new overload (5700 - 1000 = 4700 > 4500) must still shed HEATER.
        with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
            self._power(5700)
            await asyncio.sleep(0)
            task = coordinator._overpower_task
            self.assertIsNotNone(task)
            self.assertFalse(task.done())
            await asyncio.wait_for(task, timeout=1)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(HEATER).state, "off")

    async def test_pending_shed_power_drains_on_meter_drop_and_expires(self):
        self._power(2000)
        entry = await self._setup_room()
        await self._add_bedroom(power_w=1000, priority=2)
        coordinator = entry.runtime_data
        from custom_components.power_heating_controller import coordinator as coord_mod

        with (
            patch.object(coord_mod, "START_STABILITY_PRIMARY_SECONDS", 0),
            patch.object(coord_mod, "START_STABILITY_SUPPORT_SECONDS", 0),
        ):
            self.hass.states.async_set(BEDROOM_TEMP, "18", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(HEATER).state, "on")
        self.assertEqual(self.hass.states.get(BEDROOM).state, "on")

        with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
            self._power(4900)
            await asyncio.sleep(0)
            await asyncio.wait_for(coordinator._overpower_task, timeout=1)
        await self.hass.async_block_till_done()
        bedroom_state = coordinator.radiator_states[BEDROOM]
        self.assertEqual(bedroom_state.pending_shed_w, 1000.0)

        # A 700 W drop absorbs 700 W of the credit dynamically (no double-counting).
        self._power(4200)
        await asyncio.sleep(0)
        self.assertEqual(bedroom_state.pending_shed_w, 300.0)
        self.assertEqual(coordinator._pending_shed_ref, 4200.0)

        # Still under effective limit (4600 - 300 = 4300 <= 4500) before expiry.
        with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
            self._power(4600)
            await asyncio.sleep(0)
            await coordinator.async_refresh()
            self.assertEqual(self.hass.states.get(HEATER).state, "on")

            # Once PENDING_SHED_SECONDS expires, real 4600 W > 4500 W triggers shedding of HEATER.
            bedroom_state.shed_at -= 16
            await coordinator.async_refresh()
            task = coordinator._overpower_task
            self.assertIsNotNone(task)
            self.assertFalse(task.done())
            await asyncio.wait_for(task, timeout=1)
        await self.hass.async_block_till_done()
        self.assertEqual(bedroom_state.pending_shed_w, 0.0)
        self.assertEqual(self.hass.states.get(HEATER).state, "off")

    async def test_start_stability_filters_brief_dips_and_preserves_priority(self):
        self._power(3400)
        entry = await self._setup_room()
        await self._add_bedroom(power_w=1500, priority=2)
        await self._add_hall(entry, ["office"], power_w=1000)
        coordinator = entry.runtime_data
        self.assertEqual(self.hass.states.get(HEATER).state, "on")
        self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
        self.assertEqual(self.hass.states.get(HALL).state, "off")

        # Expire HEATER's initial pending reservation so live headroom matches max - current.
        coordinator.radiator_states[HEATER].granted_at -= 31

        # Both BEDROOM (1500 W primary) and HALL (1000 W support) wait for 1700 W headroom.
        # BEDROOM reserves the headroom while dwelling so HALL cannot steal it.
        self.hass.states.async_set(BEDROOM_TEMP, "18", {"unit_of_measurement": "°C"})
        self._power(2800)
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
        self.assertEqual(self.hass.states.get(HALL).state, "off")
        self.assertIsNotNone(coordinator.radiator_states[BEDROOM].power_ready_since)
        self.assertIsNone(coordinator.radiator_states[HALL].power_ready_since)

        # 10s < 15s primary stability: still waiting.
        coordinator.radiator_states[BEDROOM].power_ready_since -= 10
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(BEDROOM).state, "off")

        # Brief dip resets stability timer.
        self._power(3500)
        await coordinator.async_refresh()
        self.assertIsNone(coordinator.radiator_states[BEDROOM].power_ready_since)

        # Restoring headroom starts a fresh 15s dwell.
        self._power(2800)
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
        coordinator.radiator_states[BEDROOM].power_ready_since -= 16
        await coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(BEDROOM).state, "on")

        # Satisfy BEDROOM with overshoot so it turns off immediately.
        self.hass.states.async_set(BEDROOM_TEMP, "23", {"unit_of_measurement": "°C"})
        await coordinator.async_refresh()
        await asyncio.sleep(0.03)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(BEDROOM).state, "off")

        # Support HALL requires 20s continuous headroom (still off at 16s, starts at 21s).
        self._power(3400)
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(HALL).state, "off")
        coordinator.radiator_states[HALL].power_ready_since -= 16
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(HALL).state, "off")
        coordinator.radiator_states[HALL].power_ready_since -= 5
        await coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(HALL).state, "on")

        # Completed PowerTransfer bypasses the 15s stability dwell for the requested primary.
        coordinator.radiator_states[HALL].granted_at -= 181
        coordinator.radiator_states[BEDROOM].off_since = None
        self._power(3600)
        self.hass.states.async_set(BEDROOM_TEMP, "16", {"unit_of_measurement": "°C"})
        await coordinator.async_refresh()
        self.assertIsNotNone(coordinator._transfer)
        await asyncio.sleep(0.03)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(HALL).state, "off")
        self._power(2600)
        await coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(BEDROOM).state, "on")

    async def test_min_on_time_protects_supports_and_thermostat_chatter(self):
        self._power(2000)
        entry = await self._setup_room()
        await self._add_bedroom(power_w=1000, priority=1)
        await self._add_hall(entry, ["office"], power_w=600)
        coordinator = entry.runtime_data
        from custom_components.power_heating_controller import coordinator as coord_mod

        self.assertEqual(self.hass.states.get(HEATER).state, "on")
        self.assertEqual(self.hass.states.get(HALL).state, "on")
        coordinator.radiator_states[HEATER].granted_at -= 31
        coordinator.radiator_states[HALL].granted_at -= 31

        # Even though HALL started without unmet_primary, MIN_ON_TIME_SECONDS (180s) protects it.
        self._power(3900)
        self.hass.states.async_set(BEDROOM_TEMP, "16", {"unit_of_measurement": "°C"})
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(HALL).state, "on")
        self.assertIsNone(coordinator._transfer)

        # Small crossing at target + hot_tolerance (21.1 °C) holds demand during min-on time.
        self._temperature(21.1)
        await coordinator.async_refresh()
        self.assertTrue(coordinator.room_states["office"].demand)
        self.assertEqual(self.hass.states.get(HEATER).state, "on")
        self.assertEqual(self.hass.states.get(HALL).state, "on")

        # Overshoot >= target + hot_tolerance + 0.5 (21.6 °C) bypasses min-on hold.
        self._temperature(21.6)
        await coordinator.async_refresh()
        await asyncio.sleep(0.03)
        await self.hass.async_block_till_done()
        self.assertFalse(coordinator.room_states["office"].demand)
        self.assertEqual(self.hass.states.get(HEATER).state, "off")
        self.assertEqual(self.hass.states.get(HALL).state, "off")

        # Overpower load shedding always overrides MIN_ON_TIME_SECONDS.
        self.hass.states.async_set(BEDROOM_TEMP, "23", {"unit_of_measurement": "°C"})
        await coordinator.async_refresh()
        await asyncio.sleep(0.03)
        await self.hass.async_block_till_done()
        coordinator.radiator_states[HEATER].off_since = None
        coordinator.radiator_states[HALL].off_since = None
        with (
            patch.object(coord_mod, "START_STABILITY_PRIMARY_SECONDS", 0),
            patch.object(coord_mod, "START_STABILITY_SUPPORT_SECONDS", 0),
        ):
            self._power(2000)
            self._temperature(19)
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(HALL).state, "on")
        with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
            self._power(4900)
            await asyncio.sleep(0)
            await asyncio.wait_for(coordinator._overpower_task, timeout=1)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(HALL).state, "off")

    async def test_min_off_time_and_healthy_run_shed_backoff(self):
        self._power(2000)
        entry = await self._setup_room()
        await self._add_bedroom(power_w=1000, priority=2)
        coordinator = entry.runtime_data
        from custom_components.power_heating_controller import coordinator as coord_mod

        with (
            patch.object(coord_mod, "START_STABILITY_PRIMARY_SECONDS", 0),
            patch.object(coord_mod, "START_STABILITY_SUPPORT_SECONDS", 0),
        ):
            # Start BEDROOM, then stop via thermostat overshoot.
            self.hass.states.async_set(BEDROOM_TEMP, "18", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "on")

            self.hass.states.async_set(BEDROOM_TEMP, "23", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            await asyncio.sleep(0.03)
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "off")

            # MIN_OFF_TIME_SECONDS keeps BEDROOM in cooldown when demand returns immediately.
            self.hass.states.async_set(BEDROOM_TEMP, "18", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
            self.assertEqual(coordinator.data["rooms"]["bedroom"]["waiting_reason"], "cooldown")

            # Raising the room target manually clears min-off for immediate comfort response.
            await coordinator.async_set_target_temp("bedroom", 22.0)
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "on")

            bedroom_state = coordinator.radiator_states[BEDROOM]
            # Shed #1 -> streak=1, cooldown=90s, no extra hysteresis.
            with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
                self._power(4900)
                await asyncio.sleep(0)
                await asyncio.wait_for(coordinator._overpower_task, timeout=1)
            await self.hass.async_block_till_done()
            self.assertEqual(bedroom_state.shed_streak, 1)
            self.assertAlmostEqual(bedroom_state.shed_cooldown_until - bedroom_state.shed_at, 90, places=6)
            self.assertIsNone(bedroom_state.shed_hysteresis_until)

            # Restart after cooldown and run 150s (< SHED_HEALTHY_RUN_SECONDS = 240s): streak escalates.
            bedroom_state.shed_cooldown_until -= 91
            bedroom_state.off_since -= 91
            coordinator._last_shed_at -= 25
            self._power(3000)
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "on")
            bedroom_state.granted_at -= 150
            with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
                self._power(4900)
                await asyncio.sleep(0)
                await asyncio.wait_for(coordinator._overpower_task, timeout=1)
            await self.hass.async_block_till_done()
            self.assertEqual(bedroom_state.shed_streak, 2)
            self.assertAlmostEqual(bedroom_state.shed_cooldown_until - bedroom_state.shed_at, 180, places=6)
            self.assertAlmostEqual(bedroom_state.shed_hysteresis_until - bedroom_state.shed_at, 300, places=6)

            # Surplus early-release: after MIN_OFF_TIME_SECONDS (90s) elapses while streak-2
            # backoff still has ~90s remaining, unmetered BEDROOM needs +200 W surplus (1200 W):
            # 1150 W keeps cooldown, 1250 W releases BEDROOM early.
            bedroom_state.shed_cooldown_until -= 91
            bedroom_state.off_since -= 91
            coordinator._last_shed_at -= 25
            self._power(3350)
            await coordinator.async_refresh()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "off")
            self.assertEqual(coordinator.data["rooms"]["bedroom"]["waiting_reason"], "cooldown")
            self._power(3250)
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(BEDROOM).state, "on")

            # Shed #3 escalates to cap (300s cooldown, 360s hysteresis).
            with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
                self._power(4900)
                await asyncio.sleep(0)
                await asyncio.wait_for(coordinator._overpower_task, timeout=1)
            await self.hass.async_block_till_done()
            self.assertEqual(bedroom_state.shed_streak, 3)
            self.assertAlmostEqual(bedroom_state.shed_cooldown_until - bedroom_state.shed_at, 300, places=6)
            self.assertAlmostEqual(bedroom_state.shed_hysteresis_until - bedroom_state.shed_at, 360, places=6)

            # Healthy run (>= 240s) resets backoff streak back to 1 (90s cooldown, no hysteresis).
            bedroom_state.shed_cooldown_until -= 301
            bedroom_state.off_since -= 301
            coordinator._last_shed_at -= 25
            self._power(3000)
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
            bedroom_state.granted_at -= 245
            with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
                self._power(4900)
                await asyncio.sleep(0)
                await asyncio.wait_for(coordinator._overpower_task, timeout=1)
            await self.hass.async_block_till_done()
            self.assertEqual(bedroom_state.shed_streak, 1)
            self.assertAlmostEqual(bedroom_state.shed_cooldown_until - bedroom_state.shed_at, 90, places=6)
            self.assertIsNone(bedroom_state.shed_hysteresis_until)

    async def test_radiator_power_sensor_learns_real_draw_and_skips_idle_during_shedding(self):
        heater_power = "sensor.heater_power"
        bedroom_power = "sensor.bedroom_power"
        self.hass.states.async_set(
            heater_power, "0", {"device_class": "power", "unit_of_measurement": "W"}
        )
        self.hass.states.async_set(
            bedroom_power, "0", {"device_class": "power", "unit_of_measurement": "W"}
        )
        self.hass.states.async_set(BEDROOM, "off")
        self.hass.states.async_set(BEDROOM_TEMP, "23", {"unit_of_measurement": "°C"})
        self._power(2000)

        flow = self.hass.config_entries.flow
        result = await flow.async_init(DOMAIN, context={"source": "user"})
        for step, values in (
            ("user", {"power_sensor": POWER, "max_power": 4500,
                      "cold_tolerance": 0.1, "hot_tolerance": 0.1}),
            ("room_heater_type", {"room_name": "Office", "heater_type": "switch"}),
            ("room_heater_entity", {
                "heater_entity": HEATER, "temp_sensor": TEMPERATURE,
                "radiator_power_sensor": heater_power,
            }),
            ("room_settings", {"target_temp": 21, "power_w": 800, "priority": 1}),
            ("add_another", {"add_another": False}),
        ):
            self.assertEqual(result["step_id"], step)
            result = await flow.async_configure(result["flow_id"], values)
        entry = result["result"]
        await self.hass.async_block_till_done()

        await self.hass.services.async_call(DOMAIN, "add_room", {
            "room_name": "Bedroom", "heater_type": "switch", "heater_entity": BEDROOM,
            "temp_sensor": BEDROOM_TEMP, "power_w": 1000, "priority": 2,
            "radiator_power_sensor": bedroom_power,
        }, blocking=True)
        await self.hass.async_block_till_done()

        coordinator = entry.runtime_data
        from custom_components.power_heating_controller import coordinator as coord_mod

        heater_rad = coordinator.radiators[HEATER]
        heater_state = coordinator.radiator_states[HEATER]
        self.assertEqual(self.hass.states.get(HEATER).state, "on")

        # During the 10s warmup, readings must not alter effective power.
        self.hass.states.async_set(
            heater_power, "730", {"device_class": "power", "unit_of_measurement": "W"}
        )
        await asyncio.sleep(0)
        self.assertEqual(coordinator.get_effective_power(heater_rad), 800.0)

        # Zero/idle readings after warmup must not alter effective power.
        heater_state.granted_at -= 11
        self.hass.states.async_set(
            heater_power, "0", {"device_class": "power", "unit_of_measurement": "W"}
        )
        await asyncio.sleep(0)
        self.assertEqual(coordinator.get_effective_power(heater_rad), 800.0)

        # First valid active sample seeds immediately.
        self.hass.states.async_set(
            heater_power, "730", {"device_class": "power", "unit_of_measurement": "W"}
        )
        await asyncio.sleep(0)
        self.assertEqual(heater_state.learned_power_w, 730.0)
        self.assertEqual(coordinator.get_effective_power(heater_rad), 730.0)
        await coordinator.async_refresh()
        rad_snap = coordinator.data["rooms"]["office"]["radiators"][0]
        self.assertEqual(rad_snap["effective_power_w"], 730)
        self.assertEqual(rad_snap["measured_power_w"], 730.0)
        self.assertEqual(rad_snap["power_sensor"], heater_power)

        # Asymmetric EMA: fast up (+0.45 * 60 = +27), smooth down (-0.15 * 40 = -6).
        self.hass.states.async_set(
            heater_power, "790", {"device_class": "power", "unit_of_measurement": "W"}
        )
        await asyncio.sleep(0)
        self.assertAlmostEqual(heater_state.learned_power_w, 757.0, places=4)
        self.hass.states.async_set(
            heater_power, "717", {"device_class": "power", "unit_of_measurement": "W"}
        )
        await asyncio.sleep(0)
        self.assertAlmostEqual(heater_state.learned_power_w, 751.0, places=4)

        # Learned power (751 W) lets HEATER restart with 770 W available (< 800 W rated).
        self._temperature(23)
        await coordinator.async_refresh()
        await asyncio.sleep(0.03)
        await self.hass.async_block_till_done()
        heater_state.off_since = None
        with (
            patch.object(coord_mod, "START_STABILITY_PRIMARY_SECONDS", 0),
            patch.object(coord_mod, "START_STABILITY_SUPPORT_SECONDS", 0),
        ):
            self._power(3730)
            self._temperature(19)
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(HEATER).state, "on")

            # Start BEDROOM too, then mark BEDROOM idle (0 W) past warmup while HEATER draws 750 W.
            self._power(2000)
            self.hass.states.async_set(BEDROOM_TEMP, "18", {"unit_of_measurement": "°C"})
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(BEDROOM).state, "on")
        heater_state.granted_at -= 11
        coordinator.radiator_states[BEDROOM].granted_at -= 11
        self.hass.states.async_set(
            heater_power, "750", {"device_class": "power", "unit_of_measurement": "W"}
        )
        self.hass.states.async_set(
            bedroom_power, "0", {"device_class": "power", "unit_of_measurement": "W"}
        )
        await asyncio.sleep(0)

        # Overpower shedding skips idle BEDROOM (0 W) and sheds active HEATER, crediting 750 W.
        with patch.object(coord_mod, "OVERPOWER_GRACE_SECONDS", 0.03):
            self._power(4900)
            await asyncio.sleep(0)
            await asyncio.wait_for(coordinator._overpower_task, timeout=1)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(BEDROOM).state, "on")
        self.assertEqual(self.hass.states.get(HEATER).state, "off")
        self.assertAlmostEqual(heater_state.pending_shed_w, 750.0, places=1)

        # Learned-power radiator uses the tighter +120 W early-release threshold after MIN_OFF_TIME_SECONDS.
        # Expire BEDROOM's startup pending reservation so available matches max - current.
        coordinator.radiator_states[BEDROOM].granted_at -= 31
        heater_state.shed_cooldown_until = time.monotonic() + 120
        heater_state.off_since = time.monotonic() - 91
        coordinator._last_shed_at = time.monotonic() - 25
        with (
            patch.object(coord_mod, "START_STABILITY_PRIMARY_SECONDS", 0),
            patch.object(coord_mod, "START_STABILITY_SUPPORT_SECONDS", 0),
        ):
            # Learned ~751 W + 100 W = 851 W (< 751 + 120 = 871 W): stays in cooldown.
            effective = coordinator.get_effective_power(heater_rad)
            self._power(4500 - (effective + 100))
            await coordinator.async_refresh()
            self.assertAlmostEqual(coordinator.get_available_power(), effective + 100, places=1)
            self.assertEqual(self.hass.states.get(HEATER).state, "off")
            self.assertEqual(coordinator.data["rooms"]["office"]["waiting_reason"], "cooldown")
            # Learned + 130 W (>= learned + 120 W): releases early.
            self._power(4500 - (effective + 130))
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(HEATER).state, "on")

    async def test_voltage_conductance_predicts_power_across_voltage_swings(self):
        voltage_sensor = "sensor.mains_voltage"
        heater_power = "sensor.heater_power"
        self.hass.states.async_set(
            voltage_sensor, "220", {"device_class": "voltage", "unit_of_measurement": "V"}
        )
        self.hass.states.async_set(
            heater_power, "0", {"device_class": "power", "unit_of_measurement": "W"}
        )
        self._power(2000)

        flow = self.hass.config_entries.flow
        result = await flow.async_init(DOMAIN, context={"source": "user"})
        for step, values in (
            ("user", {
                "power_sensor": POWER, "voltage_sensor": voltage_sensor, "max_power": 4500,
                "cold_tolerance": 0.1, "hot_tolerance": 0.1,
            }),
            ("room_heater_type", {"room_name": "Office", "heater_type": "switch"}),
            ("room_heater_entity", {
                "heater_entity": HEATER, "temp_sensor": TEMPERATURE,
                "radiator_power_sensor": heater_power,
            }),
            ("room_settings", {"target_temp": 21, "power_w": 1000, "priority": 1}),
            ("add_another", {"add_another": False}),
        ):
            self.assertEqual(result["step_id"], step)
            result = await flow.async_configure(result["flow_id"], values)
        entry = result["result"]
        await self.hass.async_block_till_done()

        coordinator = entry.runtime_data
        from custom_components.power_heating_controller import coordinator as coord_mod

        heater_rad = coordinator.radiators[HEATER]
        heater_state = coordinator.radiator_states[HEATER]
        self.assertEqual(self.hass.states.get(HEATER).state, "on")

        # Learn conductance G = 920 / 220^2 after warmup.
        heater_state.granted_at -= 11
        self.hass.states.async_set(
            heater_power, "920", {"device_class": "power", "unit_of_measurement": "W"}
        )
        await asyncio.sleep(0)
        self.assertAlmostEqual(heater_state.learned_conductance, 920.0 / (220.0 ** 2), places=8)
        self.assertEqual(coordinator.get_effective_power(heater_rad), 920.0)

        # Turn HEATER off, then raise voltage to 235 V: predicted power rises to 1049.7 W.
        self._temperature(23)
        await coordinator.async_refresh()
        await asyncio.sleep(0.03)
        await self.hass.async_block_till_done()
        heater_state.off_since = None

        self.hass.states.async_set(
            voltage_sensor, "235", {"device_class": "voltage", "unit_of_measurement": "V"}
        )
        self.assertAlmostEqual(
            coordinator.get_effective_power(heater_rad),
            round(920.0 * (235.0 / 220.0) ** 2, 1),
            places=1,
        )

        # With 1000 W available (< 1049.7 W predicted), HEATER waits instead of overloading.
        with (
            patch.object(coord_mod, "START_STABILITY_PRIMARY_SECONDS", 0),
            patch.object(coord_mod, "START_STABILITY_SUPPORT_SECONDS", 0),
        ):
            self._power(3500)
            self._temperature(18)
            await coordinator.async_refresh()
            self.assertEqual(self.hass.states.get(HEATER).state, "off")
            self.assertEqual(coordinator.data["rooms"]["office"]["waiting_reason"], "insufficient_power")

            # Dropping voltage back to 220 V lowers prediction to 920 W (<= 1000 W) and starts.
            self.hass.states.async_set(
                voltage_sensor, "220", {"device_class": "voltage", "unit_of_measurement": "V"}
            )
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(HEATER).state, "on")

        # kV unit conversion and invalid voltage fallback to learned_power_w.
        self.hass.states.async_set(
            voltage_sensor, "0.22", {"device_class": "voltage", "unit_of_measurement": "kV"}
        )
        self.assertAlmostEqual(coordinator.get_current_voltage(), 220.0, places=3)
        for bad in ("nan", "10"):
            self.hass.states.async_set(
                voltage_sensor, bad, {"device_class": "voltage", "unit_of_measurement": "V"}
            )
            self.assertIsNone(coordinator.get_current_voltage())
            self.assertEqual(coordinator.get_effective_power(heater_rad), 920.0)

        # Clearing optional voltage_sensor in options flow succeeds cleanly.
        options = self.hass.config_entries.options
        flow_res = await options.async_init(entry.entry_id)
        flow_id = flow_res["flow_id"]
        flow_res = await options.async_configure(flow_id, {"next_step_id": "global"})
        self.assertEqual(flow_res["step_id"], "global")
        flow_res = await options.async_configure(flow_id, {
            "power_sensor": POWER, "max_power": 4500,
            "cold_tolerance": 0.1, "hot_tolerance": 0.1,
        })
        self.assertEqual(flow_res["type"], "create_entry")
        self.assertIsNone(entry.options["voltage_sensor"])


if __name__ == "__main__":
    main()
