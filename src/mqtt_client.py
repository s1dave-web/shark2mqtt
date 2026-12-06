"""MQTT client with Home Assistant autodiscovery and command handling."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
from typing import TYPE_CHECKING, Any

import aiomqtt

from .clean_log import RESULTS as CLEAN_RESULTS
from .const import SETTING_SELECTS, SETTING_SWITCHES
from .map_render_app import svg_to_png
from .shark_device import SharkVacuum

if TYPE_CHECKING:
    from .config import Settings

logger = logging.getLogger(__name__)

# Wet/dry models' Clean Mode options (named as in the SharkClean app) ->
# AreasToClean cleantype. Older option names are still accepted.
WET_DRY_CLEAN_TYPES = {"Vacuum + Mop": "deep", "Vacuum": "dry", "Mop": "wet"}
LEGACY_CLEAN_MODES = {
    "Dry": "Vacuum", "Wet": "Mop",
    "Vacuum only": "Vacuum", "Mop only": "Mop", "Vacuum & Mop": "Vacuum + Mop",
}
LEVELS = ["Eco", "Normal", "Max"]  # suction power / water flow, as in the app

# Sensors announced only when the robot reports their data
READABLE_SENSOR_KEYS = (
    "battery_health", "recharge_resume_suggested", "mop_pad",
    "robot_water_tank", "cleaning_phase", "total_cleans", "total_clean_minutes",
    "total_clean_area_sqft", "do_not_disturb",
)

# HA discovery prefix (standard)
HA_DISCOVERY_PREFIX = "homeassistant"


class MqttClient:
    """Async MQTT client for shark2mqtt."""

    def __init__(self, config: Settings) -> None:
        self._config = config
        self._prefix = config.mqtt_prefix
        self._client: aiomqtt.Client | None = None
        # device_id -> clean mode: "Normal"/"Matrix" for dry-only models,
        # "Vacuum & Mop"/"Vacuum only"/"Mop only" for wet/dry-capable models
        self._clean_modes: dict[str, str] = {}
        self._fan_speed_overrides: dict[str, str] = {}  # device_id -> user-set speed
        self._water_flow_overrides: dict[str, str] = {}  # device_id -> user-set flow level
        # device_id -> {setting key: "ON"/"OFF" or select option} set from HA, shown until the
        # robot reports the same value (its shadow can lag a poll or two)
        self._setting_overrides: dict[str, dict[str, str]] = {}
        self._published_rooms: dict[str, set[str]] = {}  # device_id -> room slugs
        self._discovery_sigs: dict[str, str] = {}  # device_id -> last published signature
        self._map_sigs: dict[str, str] = {}  # device_id -> hash of last published floor plan
        self._map_kind: dict[str, str] = {}  # device_id -> "image"/"camera" announced this session
        self._warned_no_cairosvg = False

    async def __aenter__(self) -> MqttClient:
        will = aiomqtt.Will(
            topic=f"{self._prefix}/status",
            payload=json.dumps({"state": "offline"}),
            qos=1,
            retain=True,
        )
        self._client = aiomqtt.Client(
            hostname=self._config.mqtt_host,
            port=self._config.mqtt_port,
            username=self._config.mqtt_username,
            password=self._config.mqtt_password,
            will=will,
        )
        await self._client.__aenter__()
        # Announce online
        await self._publish(f"{self._prefix}/status", {"state": "online"}, retain=True)
        logger.info("MQTT connected to %s:%d", self._config.mqtt_host, self._config.mqtt_port)
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._client:
            await self._publish(f"{self._prefix}/status", {"state": "offline"}, retain=True)
            await self._client.__aexit__(*args)
            self._client = None

    async def _publish(self, topic: str, payload: Any, retain: bool = False) -> None:
        assert self._client is not None
        msg = json.dumps(payload) if isinstance(payload, dict) else str(payload)
        await self._client.publish(topic, msg, qos=1, retain=retain)

    # --- HA Autodiscovery ---

    async def publish_map(self, device: SharkVacuum, svg: str) -> None:
        """Publish the floor plan as an HA MQTT image (retained SVG) or, with
        ``map_entity: camera``, as a camera (retained base64 PNG).

        The image is only re-sent when the plan actually changes. Switching
        between the two removes the other entity's discovery config.
        """
        dsn = device.dsn
        digest = hashlib.sha256(svg.encode("utf-8")).hexdigest()
        if self._map_sigs.get(dsn) == digest:
            return
        kind = "camera" if getattr(self._config, "map_entity", "image") == "camera" else "image"
        png = None
        if kind == "camera":
            png = await asyncio.to_thread(svg_to_png, svg)
            if png is None:
                if not self._warned_no_cairosvg:
                    logger.warning("map_entity=camera needs the cairosvg package; publishing an image instead")
                    self._warned_no_cairosvg = True
                kind = "image"
        uid = f"shark2mqtt_{dsn}"
        slug = re.sub(r"[^a-z0-9]+", "_", device.product_name.lower()).strip("_")
        topic = f"{self._prefix}/{dsn}/map"
        if self._map_kind.get(dsn) != kind:
            other = "image" if kind == "camera" else "camera"
            await self._publish(f"{HA_DISCOVERY_PREFIX}/{other}/{uid}_map/config", "", retain=True)
            if kind == "image":
                config = {
                    "name": "Floor plan",
                    "unique_id": f"{uid}_map",
                    "object_id": f"{slug}_floor_plan",
                    "image_topic": topic,
                    "content_type": "image/svg+xml",
                    "icon": "mdi:floor-plan",
                    "device": device.device_info,
                }
            else:
                config = {
                    "name": "Map",
                    "unique_id": f"{uid}_map_camera",
                    "object_id": f"{slug}_map",
                    "topic": f"{topic}/camera",
                    "image_encoding": "b64",
                    "icon": "mdi:map",
                    "device": device.device_info,
                }
            await self._publish(f"{HA_DISCOVERY_PREFIX}/{kind}/{uid}_map/config", config, retain=True)
            self._map_kind[dsn] = kind
        if kind == "image":
            await self._publish(topic, svg, retain=True)
            size = len(svg)
        else:
            await self._publish(f"{topic}/camera", base64.b64encode(png).decode(), retain=True)
            size = len(png)
        self._map_sigs[dsn] = digest
        logger.debug("Published %s map for %s (%s), %d bytes", kind, device.product_name, dsn, size)

    def _availability(self, dsn: str, mop_only: bool = False) -> dict[str, Any]:
        """Availability config; ``mop_only`` entities are also unavailable
        while the Clean Mode doesn't mop (the app hides those settings)."""
        topics = [{"topic": f"{self._prefix}/{dsn}/available",
                   "payload_available": "online", "payload_not_available": "offline"}]
        if mop_only:
            topics.append({"topic": f"{self._prefix}/{dsn}/mop_settings",
                           "payload_available": "online", "payload_not_available": "offline"})
        return {"availability": topics, "availability_mode": "all"}

    async def _publish_clean_mode(self, dsn: str, mode: str) -> None:
        """Clean Mode state, plus whether the mop-only settings apply."""
        await self._publish(f"{self._prefix}/{dsn}/clean_mode/state", mode, retain=True)
        mops = WET_DRY_CLEAN_TYPES.get(mode) in ("wet", "deep")
        await self._publish(f"{self._prefix}/{dsn}/mop_settings", "online" if mops else "offline", retain=True)

    async def _publish_text_sensor(
        self, device: SharkVacuum, key: str, name: str, options: list[str], icon: str,
        enabled: bool = True, diagnostic: bool = False, enum: bool = True,
    ) -> None:
        """A sensor that reads as words (HA enum), from the attributes payload.

        Retracted when ``enabled`` is false, so models without the data don't
        get an entity stuck on "unknown".
        """
        dsn = device.dsn
        uid = f"shark2mqtt_{dsn}"
        slug = re.sub(r"[^a-z0-9]+", "_", device.product_name.lower()).strip("_")
        topic = f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_{key}/config"
        if not enabled:
            await self._publish(topic, "", retain=True)
            return
        config = {
            "name": name,
            "unique_id": f"{uid}_{key}",
            "object_id": f"{slug}_{key}",
            "state_topic": f"{self._prefix}/{dsn}/attributes",
            "value_template": f"{{{{ value_json.{key} }}}}",
            "icon": icon,
            "availability_topic": f"{self._prefix}/{dsn}/available",
            "payload_available": "online",
            "payload_not_available": "offline",
            "device": device.device_info,
        }
        if enum:
            config["device_class"] = "enum"
            config["options"] = options
        if diagnostic:
            config["entity_category"] = "diagnostic"
        await self._publish(topic, config, retain=True)

    async def publish_discovery(self, device: SharkVacuum) -> None:
        """Publish HA MQTT autodiscovery configs for a vacuum and its sensors."""
        dsn = device.dsn
        uid = f"shark2mqtt_{dsn}"
        slug = re.sub(r"[^a-z0-9]+", "_", device.product_name.lower()).strip("_")

        # Discovery configs are retained, so republishing every poll cycle
        # is pure noise (issue #29). Skip unless something that feeds the
        # configs (device info or room list) actually changed.
        sig = json.dumps(
            {
                "device": device.device_info,
                "rooms": device.rooms,
                "has_flow_mode": device.has_flow_mode,
                "has_dock_tanks": device.has_dock_tanks,
                "has_wet_dry": device.has_wet_dry,
                # readable/lifetime sensors are only announced once their
                # data shows up, so a late value must trigger a re-publish
                "readable": sorted(k for k in READABLE_SENSOR_KEYS
                                   if device.to_attributes_payload().get(k) is not None),
                "settings": sorted([*device.settings, *device.setting_selects]),
                "has_schedule": bool(device.schedule),
                "pad_dry": device.reports_pad_dry,
                "has_sys_st": device.sys_st is not None,
                "has_job": device.job_active is not None,
            },
            sort_keys=True,
        )
        if self._discovery_sigs.get(dsn) == sig:
            logger.debug("Discovery unchanged for %s (%s), skipping", device.product_name, dsn)
            return

        # Vacuum entity
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/vacuum/{uid}/config",
            {
                "name": None,
                "unique_id": uid,
                "object_id": slug,
                "state_topic": f"{self._prefix}/{dsn}/state",
                "json_attributes_topic": f"{self._prefix}/{dsn}/attributes",
                "command_topic": f"{self._prefix}/{dsn}/command",
                "send_command_topic": f"{self._prefix}/{dsn}/send_command",
                "set_fan_speed_topic": f"{self._prefix}/{dsn}/set_fan_speed",
                "fan_speed_list": ["eco", "normal", "max"],
                "supported_features": [
                    "start", "stop", "pause", "return_home",
                    "locate", "fan_speed", "status", "send_command",
                ],
                "availability_topic": f"{self._prefix}/{dsn}/available",
                "payload_available": "online",
                "payload_not_available": "offline",
                "value_template": "{{ value_json.state }}",
                "device": device.device_info,
            },
            retain=True,
        )

        # Suction power level select (the vacuum's fan speed), as in the app
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/select/{uid}_suction/config",
            {
                "name": "Suction power level",
                "unique_id": f"{uid}_suction",
                "object_id": f"{slug}_suction_power_level",
                "command_topic": f"{self._prefix}/{dsn}/set_fan_speed",
                "state_topic": f"{self._prefix}/{dsn}/state",
                "value_template": "{{ value_json.fan_speed | title }}",
                "options": LEVELS,
                "icon": "mdi:fan",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        # Water flow level select — only for models that actually have a mop
        # tank. Publishing it unconditionally gave vac-only owners a control
        # that looked real but wrote a property their hardware ignores.
        if device.has_flow_mode:
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/select/{uid}_water_flow/config",
                {
                    "name": "Water flow level",
                    "unique_id": f"{uid}_water_flow",
                    "object_id": f"{slug}_water_flow",
                    "command_topic": f"{self._prefix}/{dsn}/set_water_flow",
                    "state_topic": f"{self._prefix}/{dsn}/attributes",
                    "value_template": "{{ value_json.water_flow | title }}",
                    "options": LEVELS,
                    "icon": "mdi:water-percent",
                    # like the app, only offered when the clean mode mops
                    **self._availability(dsn, mop_only=device.has_wet_dry),
                    "device": device.device_info,
                },
                retain=True,
            )
        else:
            # Discovery configs are retained, so simply not publishing one
            # leaves any previously-published entity sitting in HA forever.
            # An empty retained payload is autodiscovery's delete.
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/select/{uid}_water_flow/config",
                "",
                retain=True,
            )

        # Battery sensor
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_battery/config",
            {
                "name": "Battery",
                "unique_id": f"{uid}_battery",
                "object_id": f"{slug}_battery",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.battery_level }}",
                "unit_of_measurement": "%",
                "device_class": "battery",
                "state_class": "measurement",
                "availability_topic": f"{self._prefix}/{dsn}/available",
                "payload_available": "online",
                "payload_not_available": "offline",
                "device": device.device_info,
            },
            retain=True,
        )

        # RSSI sensor
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_rssi/config",
            {
                "name": "WiFi Signal",
                "unique_id": f"{uid}_rssi",
                "object_id": f"{slug}_rssi",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.rssi }}",
                "unit_of_measurement": "dBm",
                "device_class": "signal_strength",
                "state_class": "measurement",
                "entity_category": "diagnostic",
                "availability_topic": f"{self._prefix}/{dsn}/available",
                "payload_available": "online",
                "payload_not_available": "offline",
                "device": device.device_info,
            },
            retain=True,
        )

        # Charging binary sensor
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_charging/config",
            {
                "name": "Charging",
                "unique_id": f"{uid}_charging",
                "object_id": f"{slug}_charging",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.is_charging }}",
                "payload_on": True,
                "payload_off": False,
                "device_class": "battery_charging",
                "availability_topic": f"{self._prefix}/{dsn}/available",
                "payload_available": "online",
                "payload_not_available": "offline",
                "device": device.device_info,
            },
            retain=True,
        )

        # Error Status (text) and the error device trigger cover what the old
        # OK/Problem "Error alert" binary sensor did; retract that one.
        await self._publish(f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_error/config", "", retain=True)

        # Error text sensor (shows error description)
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_error_text/config",
            {
                "name": "Error Status",
                "unique_id": f"{uid}_error_text",
                "object_id": f"{slug}_error_text",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.error_text }}",
                "entity_category": "diagnostic",
                "icon": "mdi:alert-circle-outline",
                "availability_topic": f"{self._prefix}/{dsn}/available",
                "payload_available": "online",
                "payload_not_available": "offline",
                "device": device.device_info,
            },
            retain=True,
        )

        # Status code: the robot's Warning_Code, which reads like a "last
        # robot message" (it changes during normal cleans), in words where
        # known, else "Code N". Replaces the old "Warning" sensor.
        await self._publish(f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_warning_text/config", "", retain=True)
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_status_code/config",
            {
                "name": "Status code",
                "unique_id": f"{uid}_status_code",
                "object_id": f"{slug}_status_code",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.warning_text }}",
                "entity_category": "diagnostic",
                "icon": "mdi:message-badge-outline",
                "availability_topic": f"{self._prefix}/{dsn}/available",
                "payload_available": "online",
                "payload_not_available": "offline",
                "device": device.device_info,
            },
            retain=True,
        )

        # Emptying bin binary sensor (self-empty dock actively evacuating)
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_evacuating/config",
            {
                "name": "Emptying Bin",
                "unique_id": f"{uid}_evacuating",
                "object_id": f"{slug}_evacuating",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.is_evacuating }}",
                "payload_on": True,
                "payload_off": False,
                "device_class": "running",
                "availability_topic": f"{self._prefix}/{dsn}/available",
                "payload_available": "online",
                "payload_not_available": "offline",
                "device": device.device_info,
            },
            retain=True,
        )

        # The Warning text sensor (below) carries the same information as the
        # old OK/Problem "Warning alert" binary sensor; retract that one.
        await self._publish(f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_warning/config", "", retain=True)

        # Dock error in words ("No dock error" / "Code N"), like Warning. It replaces
        # the bare-number "Dock Error Code" sensor (..._dock_error), whose
        # config is retracted; the number stays in the vacuum's attributes.
        await self._publish(f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_dock_error/config", "", retain=True)
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_dock_error_status/config",
            {
                "name": "Dock error",
                "unique_id": f"{uid}_dock_error_status",
                "object_id": f"{slug}_dock_error",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.dock_error_text }}",
                "entity_category": "diagnostic",
                "icon": "mdi:home-alert-outline",
                "availability_topic": f"{self._prefix}/{dsn}/available",
                "payload_available": "online",
                "payload_not_available": "offline",
                "device": device.device_info,
            },
            retain=True,
        )

        # Base water tanks (mop-washing docks only), as readable text
        # sensors. Retract the old binary sensors, which HA could only label
        # OK/Problem, and the new ones on models without tanks.
        for key in ("clean_tank_empty", "dirty_tank_full"):
            await self._publish(f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_{key}/config", "", retain=True)
        for key, name, options, icon in (
            ("clean_tank_status", "Clean water tank", ["OK", "Empty"], "mdi:water"),
            ("dirty_tank_status", "Dirty water tank", ["OK", "Full"], "mdi:water-alert"),
        ):
            await self._publish_text_sensor(device, key, name, options, icon,
                                            enabled=device.has_dock_tanks)

        # Lifetime runtime sensor (unit unconfirmed upstream, exposed raw)
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_runtime/config",
            {
                "name": "Total Runtime",
                "unique_id": f"{uid}_runtime",
                "object_id": f"{slug}_runtime",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.run_time_cumulative }}",
                "entity_category": "diagnostic",
                "icon": "mdi:history",
                "availability_topic": f"{self._prefix}/{dsn}/available",
                "payload_available": "online",
                "payload_not_available": "offline",
                "device": device.device_info,
            },
            retain=True,
        )

        # Maintenance / status sensors in words (the old binary sensors read
        # "OK" for everything; retract them)
        for key in ("replace_battery", "recommend_randr"):
            await self._publish(f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_{key}/config", "", retain=True)
        # Dock settings (pad wash frequency, pad dry duration) as selects
        reported_selects = device.setting_selects
        for key, (_prop, name, icon, options, _zero) in SETTING_SELECTS.items():
            topic = f"{HA_DISCOVERY_PREFIX}/select/{uid}_{key}/config"
            if key not in reported_selects:
                await self._publish(topic, "", retain=True)
                continue
            await self._publish(
                topic,
                {
                    "name": name,
                    "unique_id": f"{uid}_{key}",
                    "object_id": f"{slug}_{key}",
                    "state_topic": f"{self._prefix}/{dsn}/attributes",
                    "value_template": f"{{{{ value_json.settings.{key} }}}}",
                    "command_topic": f"{self._prefix}/{dsn}/setting/{key}",
                    "options": list(options),
                    "entity_category": "config",
                    "icon": icon,
                    **self._availability(dsn),
                    "device": device.device_info,
                },
                retain=True,
            )

        # Do Not Disturb, read-only for now ("Off" / "22:00–07:00"): the app
        # writes it as a packed binary value we haven't decoded
        await self._publish_text_sensor(
            device, "do_not_disturb", "Do not disturb", [], "mdi:sleep",
            enabled=device.do_not_disturb is not None, diagnostic=False, enum=False,
        )

        # the read-only Recharge & resume sensor is now a switch (below)
        await self._publish(f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_recharge_resume/config", "", retain=True)

        # Robot settings from the app's Settings page, as switches. Only the
        # ones this robot reports; the rest are retracted.
        reported = device.settings
        for key, (_prop, name, icon) in SETTING_SWITCHES.items():
            topic = f"{HA_DISCOVERY_PREFIX}/switch/{uid}_{key}/config"
            if key not in reported:
                await self._publish(topic, "", retain=True)
                continue
            await self._publish(
                topic,
                {
                    "name": name,
                    "unique_id": f"{uid}_{key}",
                    "object_id": f"{slug}_{key}",
                    "state_topic": f"{self._prefix}/{dsn}/attributes",
                    "value_template": f"{{{{ value_json.settings.{key} }}}}",
                    "command_topic": f"{self._prefix}/{dsn}/setting/{key}",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "entity_category": "config",
                    "icon": icon,
                    **self._availability(dsn),
                    "device": device.device_info,
                },
                retain=True,
            )
        attrs = device.to_attributes_payload()
        for key, name, options, icon, diagnostic in (
            ("battery_health", "Battery health", ["Good", "Replace"], "mdi:battery-heart-variant", True),
            ("recharge_resume_suggested", "Recharge & resume suggested", ["No", "Yes"],
             "mdi:battery-sync-outline", True),
            ("mop_pad", "Mop pad", ["Attached", "Removed"], "mdi:water-outline", False),
            ("robot_water_tank", "Robot water tank", ["OK", "Empty", "Removed"], "mdi:cup-water", False),
            ("cleaning_phase", "Cleaning phase",
             ["Docked", "Starting clean", "Vacuuming", "Mopping", "Cleaning", "UV stain check", "Returning", "Emptying bin", "Preparing to mop", "Washing mop pad",
              "Drying mop pad", "Paused",
              "Idle", "Error"],
             "mdi:robot-vacuum", False),
        ):
            await self._publish_text_sensor(device, key, name, options, icon,
                                            enabled=attrs.get(key) is not None, diagnostic=diagnostic)

        # Last clean: when it started, how long it ran and how it ended
        # (tracked by CleanLog across the whole run, dock stops included)
        await self._publish_text_sensor(
            device, "last_clean_result", "Last clean result", CLEAN_RESULTS, "mdi:clipboard-check-outline")
        for key, name, extra in (
            ("last_clean_start", "Last clean",
             {"device_class": "timestamp", "icon": "mdi:history"}),
            ("last_clean_minutes", "Last clean duration",
             {"device_class": "duration", "unit_of_measurement": "min", "icon": "mdi:timer-outline"}),
        ):
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_{key}/config",
                {
                    "name": name,
                    "unique_id": f"{uid}_{key}",
                    "object_id": f"{slug}_{key}",
                    "state_topic": f"{self._prefix}/{dsn}/attributes",
                    "value_template": f"{{{{ value_json.{key} }}}}",
                    **extra,
                    **self._availability(dsn),
                    "device": device.device_info,
                },
                retain=True,
            )

        # Schedule: the next scheduled clean (timestamp, so HA shows "in 3
        # hours" and automations can use it) and a readable summary.
        has_schedule = bool(attrs.get("schedule"))
        for key, name, extra in (
            ("next_scheduled_clean", "Next scheduled clean",
             {"device_class": "timestamp", "icon": "mdi:calendar-clock",
              "json_attributes_topic": f"{self._prefix}/{dsn}/attributes",
              "json_attributes_template": '{{ {"clean_type": value_json.next_scheduled_clean_type} | tojson }}'}),
            ("schedule_summary", "Schedule", {"icon": "mdi:calendar-sync"}),
        ):
            topic = f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_{key}/config"
            if not has_schedule:
                await self._publish(topic, "", retain=True)
                continue
            await self._publish(
                topic,
                {
                    "name": name,
                    "unique_id": f"{uid}_{key}",
                    "object_id": f"{slug}_{key}",
                    "state_topic": f"{self._prefix}/{dsn}/attributes",
                    "value_template": f"{{{{ value_json.{key} }}}}",
                    **extra,
                    **self._availability(dsn),
                    "device": device.device_info,
                },
                retain=True,
            )

        # When the dock finishes drying the mop pad (unknown when not drying);
        # only for robots that report pad_dry.
        topic = f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_pad_dry_finishes/config"
        if device.reports_pad_dry:
            await self._publish(
                topic,
                {
                    "name": "Pad dry finishes",
                    "unique_id": f"{uid}_pad_dry_finishes",
                    "object_id": f"{slug}_pad_dry_finishes",
                    "state_topic": f"{self._prefix}/{dsn}/attributes",
                    "value_template": "{{ value_json.pad_dry_finishes }}",
                    "device_class": "timestamp",
                    "icon": "mdi:fan-clock",
                    **self._availability(dsn),
                    "device": device.device_info,
                },
                retain=True,
            )
        else:
            await self._publish(topic, "", retain=True)

        # Clean progress (live_progress) was always 0, even with the app open
        # (the app shows no progress either); retract it.
        await self._publish(f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_clean_progress/config", "", retain=True)

        # Lifetime statistics (numbers)
        for key, name, unit, device_class, state_class, icon in (
            ("total_cleans", "Total cleans", None, None, "total_increasing", "mdi:counter"),
            ("total_clean_minutes", "Total cleaning time", "min", "duration", "total_increasing", "mdi:timer-outline"),
            ("total_clean_area_sqft", "Total area cleaned", "ft²", "area", "total_increasing", "mdi:texture-box"),
        ):
            topic = f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_{key}/config"
            if attrs.get(key) is None:
                await self._publish(topic, "", retain=True)
                continue
            config = {
                "name": name,
                "unique_id": f"{uid}_{key}",
                "object_id": f"{slug}_{key}",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": f"{{{{ value_json.{key} }}}}",
                "state_class": state_class,
                "icon": icon,
                "entity_category": "diagnostic",
                "availability_topic": f"{self._prefix}/{dsn}/available",
                "payload_available": "online",
                "payload_not_available": "offline",
                "device": device.device_info,
            }
            if unit:
                config["unit_of_measurement"] = unit
            if device_class:
                config["device_class"] = device_class
            await self._publish(topic, {k: v for k, v in config.items() if v is not None}, retain=True)

        # Find robot: the vacuum entity supports locate, but HA only shows it in
        # the vacuum's dialog; a button puts it on the device page and makes it
        # usable on dashboards and in automations. The robot plays its locator
        # sound (Find_Device=1).
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/button/{uid}_locate/config",
            {
                "name": "Find robot",
                "unique_id": f"{uid}_locate",
                "object_id": f"{slug}_find_robot",
                "command_topic": f"{self._prefix}/{dsn}/command",
                "payload_press": "locate",
                "icon": "mdi:map-marker-radius",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        # System state code sensor — only for models whose shadow carries
        # Operating_Mode_Ex, so other models don't get an always-empty entity.
        if device.sys_st is not None:
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_sys_st/config",
                {
                    "name": "System Status Code",
                    "unique_id": f"{uid}_sys_st",
                    "object_id": f"{slug}_sys_st",
                    "state_topic": f"{self._prefix}/{dsn}/attributes",
                    "value_template": "{{ value_json.sys_st }}",
                    "entity_category": "diagnostic",
                    "icon": "mdi:state-machine",
                    "availability_topic": f"{self._prefix}/{dsn}/available",
                    "payload_available": "online",
                    "payload_not_available": "offline",
                    "device": device.device_info,
                },
                retain=True,
            )

        # Clean job assigned binary sensor — only for models reporting
        # AreasToClean_V3 in a readable form.
        if device.job_active is not None:
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_job_active/config",
                {
                    "name": "Job Active",
                    "unique_id": f"{uid}_job_active",
                    "object_id": f"{slug}_job_active",
                    "state_topic": f"{self._prefix}/{dsn}/attributes",
                    "value_template": "{{ value_json.job_active }}",
                    "payload_on": True,
                    "payload_off": False,
                    "device_class": "running",
                    "entity_category": "diagnostic",
                    "availability_topic": f"{self._prefix}/{dsn}/available",
                    "payload_available": "online",
                    "payload_not_available": "offline",
                    "device": device.device_info,
                },
                retain=True,
            )

        # Device trigger for error events (fires in HA automation UI)
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/device_automation/{uid}_error_trigger/config",
            {
                "automation_type": "trigger",
                "type": "action",
                "subtype": "error",
                "topic": f"{self._prefix}/{dsn}/error_event",
                "device": device.device_info,
            },
            retain=True,
        )

        # Per-room clean buttons (only when room data is available)
        current_room_slugs: set[str] = set()
        if device.rooms:
            for room in device.rooms:
                room_slug = re.sub(r"[^a-z0-9]+", "_", room.lower()).strip("_")
                current_room_slugs.add(room_slug)
                await self._publish(
                    f"{HA_DISCOVERY_PREFIX}/button/{uid}_clean_{room_slug}/config",
                    {
                        "name": f"Clean {room}",
                        "unique_id": f"{uid}_clean_{room_slug}",
                        "object_id": f"{slug}_clean_{room_slug}",
                        "command_topic": f"{self._prefix}/{dsn}/clean_room",
                        "payload_press": json.dumps({"room": room}),
                        "icon": "mdi:robot-vacuum",
                        "availability_topic": f"{self._prefix}/{dsn}/available",
                        "payload_available": "online",
                        "payload_not_available": "offline",
                        "device": device.device_info,
                    },
                    retain=True,
                )

            # Clean mode select. Wet/dry-capable models (CleaningParameters
            # present) get the app's modes: "Vacuum + Mop" (default; the robot
            # vacuums, then mops hard floor only, leaving detected carpet dry;
            # cleantype "deep", as the app's schedules use), "Vacuum" (dry)
            # and "Mop" (wet). Other models use the legacy Normal vs Matrix
            # single-stage modes.
            if device.has_wet_dry:
                options = list(WET_DRY_CLEAN_TYPES)
                default_mode = "Vacuum + Mop"
            else:
                options = ["Normal", "Matrix"]
                default_mode = "Normal"
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/select/{uid}_clean_mode/config",
                {
                    "name": "Clean Mode",
                    "unique_id": f"{uid}_clean_mode",
                    "object_id": f"{slug}_clean_mode",
                    "command_topic": f"{self._prefix}/{dsn}/clean_mode",
                    "state_topic": f"{self._prefix}/{dsn}/clean_mode/state",
                    "options": options,
                    "icon": "mdi:broom",
                    "availability_topic": f"{self._prefix}/{dsn}/available",
                    "payload_available": "online",
                    "payload_not_available": "offline",
                    "device": device.device_info,
                },
                retain=True,
            )

            # "Clean All Areas" (wet/dry models only), named like the
            # "Clean <room>" buttons and, like them, following the Clean Mode
            # (see _handle_clean_all). It was published as "Deep" (..._deep)
            # before; retract that config.
            await self._publish(f"{HA_DISCOVERY_PREFIX}/button/{uid}_deep/config", "", retain=True)
            topic = f"{HA_DISCOVERY_PREFIX}/button/{uid}_clean_all_areas/config"
            if device.has_wet_dry:
                await self._publish(
                    topic,
                    {
                        "name": "Clean All Areas",
                        "unique_id": f"{uid}_clean_all_areas",
                        "object_id": f"{slug}_clean_all_areas",
                        "command_topic": f"{self._prefix}/{dsn}/clean_all",
                        "payload_press": "clean_all",
                        "icon": "mdi:home",
                        "availability_topic": f"{self._prefix}/{dsn}/available",
                        "payload_available": "online",
                        "payload_not_available": "offline",
                        "device": device.device_info,
                    },
                    retain=True,
                )
            else:
                await self._publish(topic, "", retain=True)

            # Publish current clean mode state
            mode = self._clean_modes.get(dsn, default_mode)
            mode = LEGACY_CLEAN_MODES.get(mode, mode) if device.has_wet_dry else mode
            if mode not in options:
                mode = default_mode
            await self._publish_clean_mode(dsn, mode)

        # Remove stale room buttons that no longer exist
        prev_rooms = self._published_rooms.get(dsn, set())
        stale_rooms = prev_rooms - current_room_slugs
        for room_slug in stale_rooms:
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/button/{uid}_clean_{room_slug}/config",
                "", retain=True,
            )
            logger.info("Removed stale room button %s for %s", room_slug, dsn)
        self._published_rooms[dsn] = current_room_slugs
        self._discovery_sigs[dsn] = sig

        logger.info("Published HA discovery for %s (%s)", device.product_name, dsn)

    # --- State publishing ---

    async def publish_state(
        self, device: SharkVacuum, prev_error: dict[str, int] | None = None,
    ) -> None:
        """Publish device state, attributes, and availability.

        If prev_error is provided, fire a device trigger event when a NEW
        error is detected (error_code transitions from 0 to non-zero).
        """
        dsn = device.dsn
        available = "online"

        state_payload = device.to_state_payload()
        # When docked, the device reports eco — use the user's last-set speed instead
        if device.is_docked and dsn in self._fan_speed_overrides:
            state_payload["fan_speed"] = self._fan_speed_overrides[dsn]

        attributes_payload = device.to_attributes_payload()
        # Same dock-reports-eco quirk applies to water_flow (mop flow level),
        # but only reinstate the override on models that report the property
        # at all — otherwise it reintroduces water_flow on vac-only models.
        if device.has_flow_mode and device.is_docked and dsn in self._water_flow_overrides:
            attributes_payload["water_flow"] = self._water_flow_overrides[dsn]

        pending = self._setting_overrides.get(dsn)
        if pending and "settings" in attributes_payload:
            settings = attributes_payload["settings"]
            for key, wanted in list(pending.items()):
                if settings.get(key) == wanted:
                    del pending[key]  # the robot has caught up
                else:
                    settings[key] = wanted

        await self._publish(f"{self._prefix}/{dsn}/state", state_payload, retain=True)
        await self._publish(f"{self._prefix}/{dsn}/attributes", attributes_payload, retain=True)
        await self._publish(f"{self._prefix}/{dsn}/available", available, retain=True)

        # Fire error event if error_code changed to non-zero
        if prev_error is not None and device.error_code != 0:
            old_code = prev_error.get(dsn, 0)
            if old_code != device.error_code:
                await self._publish(
                    f"{self._prefix}/{dsn}/error_event",
                    {
                        "error_code": device.error_code,
                        "error_text": device.error_text,
                        "device_name": device.product_name,
                    },
                )
                logger.warning(
                    "Error on %s: %s (code %d)",
                    device.product_name, device.error_text, device.error_code,
                )

    async def publish_unavailable(self, devices: list[SharkVacuum]) -> None:
        """Mark all devices as unavailable."""
        for device in devices:
            await self._publish(f"{self._prefix}/{device.dsn}/available", "offline", retain=True)

    async def publish_status(self, status: dict[str, Any]) -> None:
        """Publish auth/system status."""
        await self._publish(f"{self._prefix}/status", status, retain=True)

    # --- Command handling ---

    async def command_listener(
        self,
        command_handler: Any,
        devices: dict[str, SharkVacuum],
        command_event: asyncio.Event | None = None,
    ) -> None:
        """Subscribe to command topics and dispatch via handler.

        command_handler must implement:
          send_command(device_id, command) -> None
          set_fan_speed(device_id, speed) -> None
        """
        assert self._client is not None

        await self._client.subscribe(f"{self._prefix}/+/command")
        await self._client.subscribe(f"{self._prefix}/+/set_fan_speed")
        await self._client.subscribe(f"{self._prefix}/+/set_water_flow")
        await self._client.subscribe(f"{self._prefix}/+/send_command")
        await self._client.subscribe(f"{self._prefix}/+/clean_room")
        await self._client.subscribe(f"{self._prefix}/+/clean_all")
        await self._client.subscribe(f"{self._prefix}/+/setting/+")
        await self._client.subscribe(f"{self._prefix}/+/clean_mode")

        async for message in self._client.messages:
            topic = message.topic.value
            payload = message.payload.decode() if isinstance(message.payload, bytes) else str(message.payload)
            device_id = self._extract_dsn(topic)

            if not device_id:
                continue

            if device_id not in devices:
                logger.warning("Command for unknown device: %s", device_id)
                continue

            try:
                if topic.endswith("/command"):
                    command = payload.strip().lower()
                    logger.info("Command received: %s for %s", command, device_id)
                    await command_handler.send_command(device_id, command)
                elif topic.endswith("/set_fan_speed"):
                    speed = payload.strip().lower()
                    logger.info("Fan speed received: %s for %s", speed, device_id)
                    self._fan_speed_overrides[device_id] = speed
                    await command_handler.set_fan_speed(device_id, speed)
                elif topic.endswith("/set_water_flow"):
                    level = payload.strip().lower()
                    logger.info("Water flow level received: %s for %s", level, device_id)
                    self._water_flow_overrides[device_id] = level
                    await command_handler.set_water_flow(device_id, level)
                elif topic.endswith("/send_command"):
                    logger.info("send_command received for %s", device_id)
                    await self._handle_send_command(
                        command_handler, device_id, payload, devices,
                    )
                elif "/setting/" in topic:
                    key = topic.rsplit("/", 1)[-1]
                    value = payload.strip().upper()
                    if key in SETTING_SWITCHES and value in ("ON", "OFF"):
                        prop = SETTING_SWITCHES[key][0]
                        logger.info("Setting %s=%s for %s", prop, value, device_id)
                        await command_handler.set_setting(device_id, prop, 1 if value == "ON" else 0)
                        self._setting_overrides.setdefault(device_id, {})[key] = value
                    elif key in SETTING_SELECTS and payload.strip() in SETTING_SELECTS[key][3]:
                        prop, options = SETTING_SELECTS[key][0], SETTING_SELECTS[key][3]
                        option = payload.strip()
                        logger.info("Setting %s=%s (%s) for %s", prop, options[option], option, device_id)
                        await command_handler.set_setting(device_id, prop, options[option])
                        self._setting_overrides.setdefault(device_id, {})[key] = option
                    else:
                        logger.warning("Unknown setting command: %s %r", topic, payload)
                elif topic.endswith("/clean_all"):
                    logger.info("clean_all button pressed for %s", device_id)
                    await self._handle_clean_all(command_handler, device_id, devices)
                elif topic.endswith("/clean_room"):
                    logger.info("clean_room button pressed for %s", device_id)
                    await self._handle_clean_room(
                        command_handler, device_id, payload, devices,
                    )
                elif topic.endswith("/clean_mode"):
                    # older wet/dry option names are still accepted
                    mode = LEGACY_CLEAN_MODES.get(payload.strip(), payload.strip())
                    valid_modes = ("Normal", "Matrix", *WET_DRY_CLEAN_TYPES)
                    if mode in valid_modes:
                        self._clean_modes[device_id] = mode
                        await self._publish_clean_mode(device_id, mode)
                        logger.info("Clean mode set to %s for %s", mode, device_id)
                    else:
                        logger.warning("Unknown clean mode: %s", mode)
                if command_event is not None:
                    command_event.set()
            except Exception:
                logger.exception("Failed to handle command on %s", topic)

    async def _handle_clean_all(self, handler: Any, device_id: str, devices: dict[str, Any]) -> None:
        """Clean All Areas: the whole home in the current Clean Mode.

        Vacuum + Mop uses operating mode 8 (what the app starts). Vacuum and
        Mop send every room with cleantype dry / wet, the same way the room
        buttons do.
        """
        stored = self._clean_modes.get(device_id)
        mode = LEGACY_CLEAN_MODES.get(stored, stored)
        if mode not in WET_DRY_CLEAN_TYPES:
            mode = "Vacuum + Mop"
        device = devices.get(device_id)
        rooms = list(getattr(device, "rooms", None) or [])
        floor_id = getattr(device, "floor_id", "") if device else ""
        if mode == "Vacuum + Mop" or not rooms or not floor_id:
            await handler.send_command(device_id, "vacuum_and_mop")
            logger.info("Clean all areas started on %s (Vacuum + Mop)", device_id)
            return
        api_rooms = (device.to_robot_room_names(rooms)
                     if hasattr(device, "to_robot_room_names") else rooms)
        await handler.clean_rooms(
            device_id, rooms=api_rooms, floor_id=floor_id,
            clean_type=WET_DRY_CLEAN_TYPES[mode], clean_count=1, mode="UserRoom",
            use_v3=getattr(device, "has_areas_v3", False),
        )
        logger.info("Clean all areas started on %s (%s: %s)", device_id, mode, api_rooms)

    async def _handle_clean_room(
        self, handler: Any, device_id: str, payload: str,
        devices: dict[str, Any],
    ) -> None:
        """Handle room button press — dispatches clean_rooms with current mode."""
        data = json.loads(payload)
        room = data.get("room", "")
        if not room:
            logger.warning("clean_room button: no room in payload: %r", payload)
            return

        device = devices.get(device_id)
        floor_id = ""
        if device and hasattr(device, "floor_id"):
            floor_id = device.floor_id
        if not floor_id:
            logger.warning("clean_room button: no floor_id for %s", device_id)
            return

        wet_dry = bool(device and getattr(device, "has_wet_dry", False))
        if wet_dry:
            # Wet/dry models: the select drives clean_type. "Vacuum + Mop"
            # (the default) is "deep": vacuum, then mop hard floor only.
            mode = LEGACY_CLEAN_MODES.get(self._clean_modes.get(device_id), self._clean_modes.get(device_id))
            if mode not in WET_DRY_CLEAN_TYPES:
                mode = "Vacuum + Mop"
            clean_type = WET_DRY_CLEAN_TYPES[mode]
            api_mode, clean_count = "UserRoom", 1
        else:
            mode = self._clean_modes.get(device_id, "Normal")
            if mode not in ("Normal", "Matrix"):
                mode = "Normal"
            clean_type = "dry"
            if mode == "Matrix":
                api_mode, clean_count = "UltraClean", 2
            else:
                api_mode, clean_count = "UserRoom", 1

        use_v3 = getattr(device, "has_areas_v3", False)
        api_rooms = (
            device.to_robot_room_names([room])
            if device and hasattr(device, "to_robot_room_names")
            else [room]
        )
        await handler.clean_rooms(
            device_id, rooms=api_rooms, floor_id=floor_id,
            clean_type=clean_type, clean_count=clean_count, mode=api_mode,
            use_v3=use_v3,
        )
        logger.info(
            "Room clean started: %s (api=%s) on %s (mode=%s)",
            room, api_rooms, device_id, mode,
        )

    @staticmethod
    async def _handle_send_command(
        handler: Any, device_id: str, payload: str,
        devices: dict[str, Any],
    ) -> None:
        """Handle vacuum.send_command from HA.

        HA publishes JSON: {"command": "...", "params": {...}}

        Supported commands:
          clean_room:    {room: "Kitchen"}
          matrix_clean:  {room: "Kitchen"}
          clean_rooms:   {rooms: ["Kitchen", "Den"], mode: "UserRoom",
                          clean_count: 1, clean_type: "dry"}
        """
        import json as _json
        # HA may publish the command as raw JSON ({"command": "..."}) or as a
        # plain command string (e.g. "vacuum_and_mop"). Accept both.
        try:
            data = _json.loads(payload)
        except (_json.JSONDecodeError, TypeError):
            data = {"command": payload.strip(), "params": {}}
        if not isinstance(data, dict):
            data = {"command": str(data).strip(), "params": {}}
        logger.debug("send_command raw data: %r", data)
        command = data.get("command", "")
        params = data.get("params", data.get("param", {}))
        # HA may send params as a JSON string — unwrap it
        if isinstance(params, str):
            try:
                params = _json.loads(params)
            except (ValueError, TypeError):
                logger.warning("send_command params not valid JSON: %r", params)
                params = {}
        if not isinstance(params, dict):
            params = {}
        # HA puts service data keys at top level (not nested under "params")
        # so merge any top-level keys (except "command") as fallback
        for key, val in data.items():
            if key not in ("command", "params", "param") and key not in params:
                params[key] = val

        # Get device attributes
        device = devices.get(device_id)
        use_v3 = getattr(device, "has_areas_v3", False)

        def get_floor_id() -> str:
            fid = params.get("floor_id", "")
            if not fid and device and hasattr(device, "floor_id"):
                fid = device.floor_id
            return fid

        def to_api_rooms(display_rooms: list[str]) -> list[str]:
            if device and hasattr(device, "to_robot_room_names"):
                return device.to_robot_room_names(display_rooms)
            return list(display_rooms)

        if command == "set_property":
            # Advanced: write one robot property as the app would, for
            # mapping settings we don't have a control for yet. Logged.
            name, value = params.get("name"), params.get("value")
            if not isinstance(name, str) or not name or value is None:
                logger.warning("set_property requires 'name' and 'value' in params")
                return
            logger.info("set_property %s=%s on %s", name, value, device_id)
            await handler.set_setting(device_id, name, value)
            return

        if command == "clean_room":
            room = params.get("room", "")
            if not room:
                logger.warning("clean_room requires 'room' in params")
                return
            floor_id = get_floor_id()
            if not floor_id:
                logger.warning("clean_room: no floor_id available")
                return
            await handler.clean_rooms(
                device_id, rooms=to_api_rooms([room]), floor_id=floor_id,
                clean_type=params.get("clean_type", "dry"),
                clean_count=1, mode="UserRoom", use_v3=use_v3,
            )

        elif command == "matrix_clean":
            room = params.get("room", "")
            if not room:
                logger.warning("matrix_clean requires 'room' in params")
                return
            floor_id = get_floor_id()
            if not floor_id:
                logger.warning("matrix_clean: no floor_id available")
                return
            await handler.clean_rooms(
                device_id, rooms=to_api_rooms([room]), floor_id=floor_id,
                clean_type=params.get("clean_type", "dry"),
                clean_count=2, mode="UltraClean", use_v3=use_v3,
            )

        elif command == "clean_rooms":
            rooms = params.get("rooms", [])
            if not rooms:
                logger.warning("clean_rooms requires 'rooms' in params")
                return
            floor_id = get_floor_id()
            if not floor_id:
                logger.warning("clean_rooms: no floor_id available")
                return
            await handler.clean_rooms(
                device_id, rooms=to_api_rooms(rooms), floor_id=floor_id,
                clean_type=params.get("clean_type", "dry"),
                clean_count=params.get("clean_count", 1),
                mode=params.get("mode", "UserRoom"), use_v3=use_v3,
            )

        else:
            logger.info("Forwarding send_command '%s' as generic command", command)
            await handler.send_command(device_id, command)

    def _extract_dsn(self, topic: str) -> str | None:
        """Extract DSN from topic like 'shark2mqtt/{dsn}/command'."""
        parts = topic.split("/")
        if len(parts) >= 3 and parts[0] == self._prefix:
            return parts[1]
        return None
