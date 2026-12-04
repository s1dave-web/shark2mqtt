"""Shark/Ayla/Auth0 constants and enums."""

from dataclasses import dataclass
from enum import IntEnum


@dataclass(frozen=True)
class RegionConfig:
    """Region-specific API configuration."""

    auth0_url: str
    auth0_token_url: str
    auth0_client_id: str
    auth0_redirect_uri: str
    ayla_login_url: str
    ayla_device_url: str
    ayla_app_id: str
    ayla_app_secret: str
    skegox_base: str
    skegox_api_key: str


REGIONS: dict[str, RegionConfig] = {
    "us": RegionConfig(
        auth0_url="https://login.sharkninja.com",
        auth0_token_url="https://login.sharkninja.com/oauth/token",
        auth0_client_id="wsguxrqm77mq4LtrTrwg8ZJUxmSrexGi",
        auth0_redirect_uri="com.sharkninja.shark://login.sharkninja.com/ios/com.sharkninja.shark/callback",
        ayla_login_url="https://user-sharkue1.aylanetworks.com",
        ayla_device_url="https://ads-sharkue1.aylanetworks.com",
        ayla_app_id="ios_shark_prod-3A-id",
        ayla_app_secret="ios_shark_prod-74tFWGNg34LQCmR0m45SsThqrqs",
        skegox_base="https://stakra.slatra.thor.skegox.com",
        skegox_api_key="QQdbSrgicK2PxvACI1a2P5AN2xgO78Lw1VvnYczb",
    ),
    "eu": RegionConfig(
        auth0_url="https://logineu.sharkninja.com",
        auth0_token_url="https://logineu.sharkninja.com/oauth/token",
        auth0_client_id="rKDx9O18dBrY3eoJMTkRiBZHDvd9Mx1I",
        auth0_redirect_uri="com.sharkninja.shark://logineu.sharkninja.com/ios/com.sharkninja.shark/callback",
        ayla_login_url="https://user-field-eu.aylanetworks.com",
        ayla_device_url="https://ads-eu.aylanetworks.com",
        ayla_app_id="android_shark_prod-lg-id",
        ayla_app_secret="android_shark_prod-xuf9mlHOo0p3Ty5bboFROSyRBlE",
        skegox_base="https://stakra.rannsaka.thor.skegox.com",
        skegox_api_key="T5m8d45crZDV9I5aCEZr4n2gSqJW64r2RNXqqhh1",
    ),
}

AUTH0_SCOPES = "openid email profile offline_access"
AUTH0_CUSTOM_SCHEME = "com.sharkninja.shark://"


class OperatingMode(IntEnum):
    """Shark vacuum operating modes."""

    STOP = 0
    PAUSE = 1
    START = 2
    RETURN = 3
    EXPLORE = 4
    # Mode 5 still unknown
    ROOM_CLEAN = 6  # room/area clean (observed on RV2820ZECA)
    MOP = 7
    VACUUM_AND_MOP = 8


class PowerMode(IntEnum):
    """Suction power levels."""

    ECO = 0
    NORMAL = 1
    MAX = 2


# Map OperatingMode to Home Assistant vacuum state strings
OPERATING_MODE_TO_HA_STATE: dict[OperatingMode, str] = {
    OperatingMode.STOP: "idle",
    OperatingMode.PAUSE: "paused",
    OperatingMode.START: "cleaning",
    OperatingMode.RETURN: "returning",
    OperatingMode.EXPLORE: "cleaning",
    OperatingMode.ROOM_CLEAN: "cleaning",
    OperatingMode.MOP: "cleaning",
    OperatingMode.VACUUM_AND_MOP: "cleaning",
}

POWER_MODE_NAMES: dict[PowerMode, str] = {
    PowerMode.ECO: "eco",
    PowerMode.NORMAL: "normal",
    PowerMode.MAX: "max",
}

POWER_MODE_BY_NAME: dict[str, PowerMode] = {v: k for k, v in POWER_MODE_NAMES.items()}

# HA command strings to OperatingMode
HA_COMMAND_TO_MODE: dict[str, OperatingMode] = {
    "start": OperatingMode.START,
    "stop": OperatingMode.STOP,
    "pause": OperatingMode.PAUSE,
    "return_to_base": OperatingMode.RETURN,
}

# Ayla device property names — GET (read) and SET (write) are separate
# Read properties (returned by GET /properties.json)
PROP_GET_OPERATING_MODE = "GET_Operating_Mode"
PROP_GET_CHARGING_STATUS = "GET_Charging_Status"
PROP_GET_BATTERY_CAPACITY = "GET_Battery_Capacity"
PROP_GET_ERROR_CODE = "GET_Error_Code"
PROP_GET_EXTENDED_ERROR_CODE = "GET_Extended_Error_Code"
PROP_GET_RSSI = "GET_RSSI"
PROP_GET_POWER_MODE = "GET_Power_Mode"
PROP_GET_DOCKED_STATUS = "GET_DockedStatus"
PROP_GET_ROBOT_ROOM_LIST = "GET_Robot_Room_List"
PROP_GET_ROOM_DEFINITION = "GET_Room_Definition"
PROP_GET_DEVICE_MODEL_NUMBER = "GET_Device_Model_Number"
PROP_GET_ROBOT_FIRMWARE_VERSION = "GET_Robot_Firmware_Version"
PROP_GET_FAN_JET_SETTING = "GET_FanJetSetting"
PROP_GET_WARNING_CODE = "GET_Warning_Code"

# Warning_Code meanings. Shark doesn't document these and they don't appear to
# share the ERROR_CODES numbering; add codes here once confirmed on a robot.
# Unknown codes are shown as "Code <n>".
# Warning_Code readings with a meaning we've matched to what the robot was
# doing (RV3023XEUK). It's a "last robot message" more than a warning: it
# changes during normal cleans and stays until the next message. Codes not
# listed show as "Code <n>".
WARNING_CODES: dict[int, str] = {
    20: "Find robot",          # set right after a locate command
    24: "Mop module attached",  # set as the robot picked its mop module up mid-clean
}

# Robot settings from the SharkClean app's Settings page, published as HA
# switches: key -> (property, name, icon). Written as 1/0 to the desired shadow,
# as the app does (it writes Evacuate_Resume=1 even though it reports true).
SETTING_SWITCHES: dict[str, tuple[str, str, str]] = {
    "stain_led": ("stain_LED_light", "Stain LED", "mdi:led-on"),
    "stain_uv": ("stain_UV_light", "Stain UV", "mdi:lightbulb-fluorescent-tube"),
    "under_glow": ("under_glow_lights", "Under glow lights", "mdi:lightbulb-night"),
    "button_sounds": ("button_sounds", "Button sounds", "mdi:volume-high"),
    "recharge_resume": ("Recharge_Resume", "Recharge and resume", "mdi:battery-sync"),
    "evacuate_resume": ("Evacuate_Resume", "Evacuate and resume", "mdi:delete-restore"),
}

# Dock settings from the app, published as HA selects:
# key -> (property, name, icon, {option: value}, option shown for 0).
# Values are minutes, as confirmed by changing them in the app (RV3023XEUK).
# PadDryDuration reads 0 until it is first changed; the app shows its
# default, 2 hours, for that.
SETTING_SELECTS: dict[str, tuple[str, str, str, dict[str, int], str]] = {
    "pad_wash_frequency": ("pad_wash_frequency", "Pad wash frequency", "mdi:washing-machine",
                           {"Off": 0, "15 min": 15, "30 min": 30, "45 min": 45, "1 hour": 60}, "Off"),
    "pad_dry_duration": ("PadDryDuration", "Pad dry duration", "mdi:fan-clock",
                         {"1.5 hours": 90, "2 hours": 120, "2.5 hours": 150}, "2 hours"),
}

# Settings exposed raw as an attribute (the DND properties hold the
# schedule in forms not decoded yet).
# The app's "Save Power Level" changes nothing on the robot: app-only.
RAW_SETTINGS = ("DoNotDisturb", "DND_Time_Setting")

# DockErrorCode meanings (base station faults). Undocumented as well; unknown
# codes are shown as "Code <n>".
DOCK_ERROR_CODES: dict[int, str] = {}
PROP_GET_EVACUATING = "GET_Evacuating"
PROP_GET_EVACUATE = "GET_evacuate"
PROP_GET_EVACUATE_RESUME_STATUS = "GET_evacuate_resume_status"
PROP_GET_DOCK_ERROR_CODE = "GET_DockErrorCode"
PROP_GET_DOCK_KNOB_STATUS = "GET_dock_knob_status"
PROP_GET_RUN_TIME_CUMULATIVE = "GET_RunTimeCumulative"
PROP_GET_REPLACE_BATTERY = "GET_ReplaceBattery"
PROP_GET_RECOMMEND_RANDR = "GET_RecommendRandR"
PROP_GET_SCHEDULE = "GET_Schedule"
# Mop water flow level (vacuum+mop combo models). Shares the same 0/1/2
# eco/normal/max scale as Power_Mode — confirmed against the SharkClean
# app's "Water Flow Level" slider on a RV2820YEUS unit.
PROP_GET_FLOW_MODE = "GET_Flow_Mode"
# Water tank sensors on mop-washing bases (NeverTouch-style docks), as a JSON
# string, e.g. {"CleanTank":{"Install":0,"Empty":0},"GreyTank":{"Install":0,"Full":0}}.
# Confirmed on an AV301WXEUK by removing each tank with the robot docked:
# CleanTank.Empty -> 1 when the clean water tank is empty or removed,
# GreyTank.Full -> 1 when the dirty water tank is full or removed. The
# Install flags did not change. Values only refresh while the robot is docked.
PROP_GET_DOCK_SENSOR_DATA = "GET_DockSensorData"
# Wet/mop capability signals — presence in the shadow identifies
# mop-capable (water flow level) and wet/dry-capable (wet/dry/deep
# clean modes) device families. All dry-only models (e.g. AV251WAXUS)
# report Flow_Mode but lack both of these.
PROP_GET_MOP_PLATE_ATTACHED = "GET_MopPlateAttached"
PROP_GET_CLEANING_PARAMETERS = "GET_CleaningParameters"
PROP_GET_WATER_TANK_INSTALLED = "GET_WaterTankInstalled"
PROP_GET_WATER_TANK_EMPTY = "GET_Water_Tank_Empty"
PROP_GET_RECHARGE_RESUME = "GET_Recharge_Resume"
PROP_GET_TOTAL_STATISTICS = "GET_total_statistics"
# Extended operating state, a JSON string such as
# '{"operating_mode":6,"sys_st":6}' (observed on UR2850ZEUS).
PROP_GET_OPERATING_MODE_EX = "GET_Operating_Mode_Ex"
# Current clean job: a JSON string with areas_to_clean, cleantype and
# trigger while a job exists, or the bare string "*" when there is none.
PROP_GET_AREAS_TO_CLEAN_V3 = "GET_AreasToClean_V3"
PROP_GET_RECHARGING_TO_RESUME = "GET_RechargingToResume"

# Write properties (used with POST /datapoints.json)
PROP_SET_OPERATING_MODE = "SET_Operating_Mode"
PROP_SET_POWER_MODE = "SET_Power_Mode"
PROP_SET_FIND_DEVICE = "SET_Find_Device"
PROP_SET_FLOW_MODE = "SET_Flow_Mode"

# Error code descriptions
# Sources: sharkiqlibs/sharkiq, ayla-iot-unofficial, Hubitat SharkIQ driver,
# Domoticz SharkIQ integration, SharkNinja support docs.
ERROR_CODES: dict[int, str] = {
    0: "No error",
    1: "Side wheel is stuck",
    2: "Side brush is stuck",
    3: "Suction motor failed",
    4: "Brushroll stuck",
    5: "Side wheel is stuck",
    6: "Bumper is stuck",
    7: "Too close to a drop: move away from the edge (or cliff sensor blocked)",  # RV3023XEUK app: "too close to a cliff"
    8: "Battery power is low",
    9: "No dustbin",
    10: "Not level: move to a flat surface (or fall sensor blocked)",  # RV3023XEUK app: "move me to a level surface"
    11: "Front wheel is stuck",
    12: "Wrong power adapter",
    13: "Switched off",
    14: "Magnetic strip error",
    16: "Top bumper is stuck",
    18: "Wheel encoder error",
    21: "Boot error",
    23: "Base placement error",
    24: "Critical low battery",
    26: "Dustbin blockage",
    40: "Dustbin is blocked",
    48: "Mop pad missing",  # reported on RV2820YEUS (issue #27)
    63: "Could not start: dock has no power?",  # RV3023XEUK, schedule fired with the dock unpowered
}
