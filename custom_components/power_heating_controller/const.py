"""Constants for the Power Heating Controller integration."""

from homeassistant.const import Platform

DOMAIN = "power_heating_controller"
VERSION = "2.3.1"
MANUFACTURER = "HAPHC"

# ── Config entry keys (global) ─────────────────────────────────────────────
CONF_POWER_SENSOR = "power_sensor"
CONF_VOLTAGE_SENSOR = "voltage_sensor"
CONF_MAX_POWER = "max_power"
CONF_ROOMS = "rooms"
CONF_RADIATORS = "radiators"
CONF_ROOM_IDS = "room_ids"
CONF_RADIATOR_ORDER = "radiator_order"
CONF_COLD_TOLERANCE = "cold_tolerance"
CONF_HOT_TOLERANCE = "hot_tolerance"

# ── Per-room config keys ───────────────────────────────────────────────────
CONF_ROOM_NAME = "room_name"
CONF_ROOM_ID = "room_id"
CONF_HEATER_TYPE = "heater_type"
CONF_HEATER_ENTITY = "heater_entity"
CONF_TEMP_SENSOR = "temp_sensor"
CONF_TARGET_TEMP = "target_temp"
CONF_POWER_W = "power_w"
CONF_RADIATOR_POWER_SENSOR = "radiator_power_sensor"
CONF_PRIORITY = "priority"
CONF_HVAC_MODE_HEAT = "hvac_mode_heat"
CONF_FORCE_MAX_TEMP = "force_max_temp"
CONF_ENABLED = "enabled"

# ── Heater type values ─────────────────────────────────────────────────────
HEATER_TYPE_CLIMATE = "climate"
HEATER_TYPE_SWITCH = "switch"
HEATER_TYPES = [HEATER_TYPE_CLIMATE, HEATER_TYPE_SWITCH]

# ── Room status values (RoomStatusSensor) ──────────────────────────────────
STATUS_HEATING = "heating"
STATUS_WAITING = "waiting"
STATUS_IDLE = "idle"
STATUS_DISABLED = "disabled"
ROOM_STATUSES = [STATUS_HEATING, STATUS_WAITING, STATUS_IDLE, STATUS_DISABLED]

WAIT_NONE = "not_waiting"
WAIT_POWER = "insufficient_power"
WAIT_POWER_SENSOR = "power_sensor_unavailable"
WAIT_TEMPERATURE_SENSOR = "temperature_sensor_unavailable"
WAIT_OVERPOWER = "power_limit_exceeded"
WAIT_COOLDOWN = "cooldown"
WAIT_ALLOCATION = "pending_allocation"
WAIT_SHUTDOWN = "awaiting_shutdown"
WAIT_RADIATOR = "radiator_unavailable"
WAIT_REASONS = [
    WAIT_NONE,
    WAIT_POWER,
    WAIT_POWER_SENSOR,
    WAIT_TEMPERATURE_SENSOR,
    WAIT_OVERPOWER,
    WAIT_COOLDOWN,
    WAIT_ALLOCATION,
    WAIT_SHUTDOWN,
    WAIT_RADIATOR,
]

# ── Defaults ──────────────────────────────────────────────────────────────
DEFAULT_MAX_POWER = 5500
DEFAULT_TARGET_TEMP = 20.0
DEFAULT_POWER_W = 1000
DEFAULT_PRIORITY = 5
DEFAULT_COLD_TOLERANCE = 0.1
DEFAULT_HOT_TOLERANCE = 0.1
DEFAULT_HVAC_MODE_HEAT = "heat"
DEFAULT_FORCE_MAX_TEMP = True
# Used when a climate heater does not expose a `max_temp` attribute.
FALLBACK_HEATER_MAX_TEMP = 35.0

# ── Limits ────────────────────────────────────────────────────────────────
MIN_MAX_POWER = 500
MAX_MAX_POWER = 50000
MIN_TARGET_TEMP = 5.0
MAX_TARGET_TEMP = 35.0
TARGET_TEMP_STEP = 0.5
MIN_PRIORITY = 1
MAX_PRIORITY = 10
MIN_ROOM_POWER = 50
MAX_ROOM_POWER = 10000

# ── Timing (seconds) ──────────────────────────────────────────────────────
COORDINATOR_UPDATE_INTERVAL = 10
# Measured consumption must stay above the limit this long before shedding load.
OVERPOWER_GRACE_SECONDS = 5
# After shedding load, no new permissions are granted for this long (anti-flapping).
POWER_OK_GRACE_SECONDS = 20
# Power of a freshly-granted heater is "reserved" for this long, until the
# power sensor has had time to reflect the new consumption.
PENDING_POWER_SECONDS = 30
# Power of a freshly-shed radiator is provisionally deducted from overpower checks
# for this long while the power sensor catches up to the drop.
PENDING_SHED_SECONDS = 15
# A temperature sensor unavailable for longer than this cuts that room's heating.
SENSOR_UNAVAILABLE_TIMEOUT = 120
# A room must have been heating at least this long before it can be preempted.
MIN_ON_TIME_SECONDS = 180
# Minimum time a radiator stays off before restarting (prevents short-cycling).
MIN_OFF_TIME_SECONDS = 90
# Available power must stay continuously sufficient for this long before starting.
START_STABILITY_PRIMARY_SECONDS = 15
START_STABILITY_SUPPORT_SECONDS = 20
# Minimum time between corrective commands sent to the same heater.
RECONCILE_COOLDOWN_SECONDS = 30
# Time allowed for Home Assistant to confirm a heater has switched off before removal.
HEATER_SHUTDOWN_TIMEOUT = 5
# Same-priority preemption requires the waiting room to be this much colder (°C).
PREEMPT_DEFICIT_MARGIN = 1.0
# Per-radiator cooldown after being shed (doubles on rapid repeated sheds up to max).
SHED_COOLDOWN_SECONDS = 90
SHED_MAX_COOLDOWN_SECONDS = 300
# Window during which a repeatedly shed radiator requires extra headroom to restart.
SHED_HYSTERESIS_SECONDS = 300
# Minimum and proportional extra headroom required during post-shed hysteresis (streak >= 2).
SHED_HYSTERESIS_MIN_W = 50
SHED_HYSTERESIS_RATIO = 0.05
# Continuous heating duration required before a later shed resets backoff streak.
SHED_HEALTHY_RUN_SECONDS = 240
# Extra headroom (W) above effective power that waives extended shed backoff
# once MIN_OFF_TIME_SECONDS has elapsed (tighter when real power is learned).
SHED_EARLY_RELEASE_SURPLUS_W = 200
SHED_EARLY_RELEASE_LEARNED_SURPLUS_W = 120
# Fallback reset window for shed backoff when no prior grant timestamp is present.
SHED_BACKOFF_RESET_SECONDS = 600
# Overshoot (°C) above target + hot_tolerance that bypasses min-on thermostat hold.
THERMOSTAT_MAX_OVERSHOOT = 0.5

# ── Adaptive power & voltage learning ─────────────────────────────────────
# Wait this long after turning a radiator on before sampling its active draw.
LEARN_WARMUP_SECONDS = 10
# Minimum active draw (W, or fraction of rated power_w) to count as heating.
LEARN_MIN_ACTIVE_W = 50
LEARN_MIN_ACTIVE_RATIO = 0.15
# Fast-up / moderate-down asymmetric EMA so learning is quick and conservative.
LEARN_EMA_ALPHA_UP = 0.45
LEARN_EMA_ALPHA_DOWN = 0.15
# Plausible bounds for learned power relative to configured rated power_w.
LEARN_MIN_RATIO = 0.30
LEARN_MAX_RATIO = 2.00
# Valid mains voltage range (V) for P = G * V^2 conductance scaling.
MIN_VALID_VOLTAGE_V = 80.0
MAX_VALID_VOLTAGE_V = 300.0
# Below this measured draw (W), a metered radiator is considered idle (e.g. internal thermostat open).
RADIATOR_IDLE_POWER_W = 20.0

# ── Platforms ─────────────────────────────────────────────────────────────
# climate  → one virtual thermostat per room
# sensor   → available/current power + per-room status
# number   → global max power limit
PLATFORMS = [Platform.CLIMATE, Platform.SENSOR, Platform.NUMBER]

# ── Services ──────────────────────────────────────────────────────────────
SERVICE_SET_MAX_POWER = "set_max_power"
SERVICE_ADD_ROOM = "add_room"
SERVICE_REMOVE_ROOM = "remove_room"
SERVICE_SET_ROOM_TARGET = "set_room_target_temp"
SERVICE_ENABLE_ROOM = "enable_room"
SERVICE_DISABLE_ROOM = "disable_room"
