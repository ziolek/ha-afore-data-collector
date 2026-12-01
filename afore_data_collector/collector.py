#!/usr/bin/env python3
"""Afore data collector: local LSW-3 (Server B) V5 TCP listener -> MQTT Discovery.

Receives pushed binary V5 telemetry frames from an LSW-3 datalogger attached to
an Afore 3-phase inverter (tested on Afore BNT010KTL T4 with LSW3_15_1E03_1.33)
and publishes entities to Home Assistant via MQTT Auto-Discovery.
"""

import asyncio
import base64
import json
import logging
import os
import re
import signal
import socket
import struct
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import paho.mqtt.client as mqtt

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
LOG = logging.getLogger("afore_data_collector")


def env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name, "").strip().lower()
    if not val:
        return default
    return val in ("1", "true", "yes", "on")


def build_v5_ack(ctrl_req: int, seq_bytes: bytes, logger_sn: int, payload_req: bytes) -> bytes:
    """Build a V5 server acknowledgment frame."""
    ctrl_ack = (ctrl_req - 0x3000) & 0xFFFF
    frame_type = payload_req[0] if payload_req else 0x00
    ack_payload = struct.pack("<BBII", frame_type, 0x01, int(time.time()), 0x00000078)
    body = (
        struct.pack("<HH", len(ack_payload), ctrl_ack)
        + seq_bytes[:2]
        + struct.pack("<I", logger_sn)
        + ack_payload
    )
    checksum = sum(body) & 0xFF
    return bytes([0xA5]) + body + bytes([checksum, 0x15])


def decode_handshake_0x4110(logger_sn: int, payload: bytes) -> Dict[str, Any]:
    """Extract LSW-3 logger metadata from a 0x4110 handshake frame."""
    info: Dict[str, Any] = {
        "logger_sn": str(logger_sn),
        "online": "ON",
        "last_update": datetime.now(timezone.utc).isoformat(),
    }
    if len(payload) >= 60:
        fw = payload[19:59].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
        if fw:
            info["firmware"] = fw
    if len(payload) >= 82:
        info["mac"] = ":".join(f"{b:02X}" for b in payload[59:65])
        ip = payload[65:81].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
        if ip:
            info["ip"] = ip
    if len(payload) >= 212:
        ssid = payload[172:212].split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()
        if ssid:
            info["wifi_ssid"] = ssid
    return info


def decode_afore_t4_0x4210(payload: bytes) -> Optional[Dict[str, Any]]:
    """Decode a 159-byte Afore BNTxxxKTL (T4) 0x4210 data payload.

    Returns None for cached/historical frames (frame_type bit 7 set, e.g. 0x81)
    or truncated payloads.
    """
    if len(payload) < 80:
        LOG.warning("Ignoring truncated 0x4210 frame (%d bytes)", len(payload))
        return None

    frame_type = payload[0]
    if frame_type & 0x80:
        LOG.info("Skipping cached historical 0x4210 frame (frame_type=0x%02x)", frame_type)
        return None

    inv_sn = payload[21:37].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
    inverter_temp = round(struct.unpack("<h", payload[37:39])[0] / 10.0, 1)
    pv1_voltage = round(struct.unpack("<H", payload[39:41])[0] / 10.0, 1)
    pv2_voltage = round(struct.unpack("<H", payload[41:43])[0] / 10.0, 1)
    pv1_current = round(struct.unpack("<H", payload[43:45])[0] / 10.0, 1)
    pv2_current = round(struct.unpack("<H", payload[45:47])[0] / 10.0, 1)
    ac_current_l1 = round(struct.unpack("<H", payload[47:49])[0] / 10.0, 1)
    ac_current_l2 = round(struct.unpack("<H", payload[49:51])[0] / 10.0, 1)
    ac_current_l3 = round(struct.unpack("<H", payload[51:53])[0] / 10.0, 1)
    ac_voltage_l1 = round(struct.unpack("<H", payload[53:55])[0] / 10.0, 1)
    ac_voltage_l2 = round(struct.unpack("<H", payload[55:57])[0] / 10.0, 1)
    ac_voltage_l3 = round(struct.unpack("<H", payload[57:59])[0] / 10.0, 1)
    ac_frequency = round(struct.unpack("<H", payload[59:61])[0] / 100.0, 2)
    ac_power = struct.unpack("<I", payload[61:65])[0]
    energy_daily = round(struct.unpack("<I", payload[65:69])[0] / 100.0, 2)
    energy_total = round(struct.unpack("<I", payload[69:73])[0] / 10.0, 1)
    module_temp = round(struct.unpack("<h", payload[77:79])[0] / 10.0, 1)

    pv1_power = round(pv1_voltage * pv1_current, 1)
    pv2_power = round(pv2_voltage * pv2_current, 1)

    data: Dict[str, Any] = {
        "inverter_sn": inv_sn,
        "online": "ON",
        "ac_power": ac_power,
        "energy_daily": energy_daily,
        "energy_total": energy_total,
        "pv1_voltage": pv1_voltage,
        "pv1_current": pv1_current,
        "pv1_power": pv1_power,
        "pv2_voltage": pv2_voltage,
        "pv2_current": pv2_current,
        "pv2_power": pv2_power,
        "ac_voltage_l1": ac_voltage_l1,
        "ac_current_l1": ac_current_l1,
        "ac_voltage_l2": ac_voltage_l2,
        "ac_current_l2": ac_current_l2,
        "ac_voltage_l3": ac_voltage_l3,
        "ac_current_l3": ac_current_l3,
        "ac_frequency": ac_frequency,
        "inverter_temperature": inverter_temp,
        "module_temperature": module_temp,
        "last_update": datetime.now(timezone.utc).isoformat(),
    }

    if len(payload) >= 138:
        fw1 = payload[96:116].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
        fw2 = payload[116:136].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
        if fw1 or fw2:
            data["firmware"] = " / ".join(p for p in (fw1, fw2) if p)

    if len(payload) >= 153:
        yy, mo, dd, hh, mi, ss = payload[145:151]
        if 20 <= yy <= 99 and 1 <= mo <= 12 and 1 <= dd <= 31:
            data["inverter_time"] = f"20{yy:02d}-{mo:02d}-{dd:02d} {hh:02d}:{mi:02d}:{ss:02d}"
        pf_raw = struct.unpack(">H", payload[151:153])[0]
        if 0 <= pf_raw <= 1000:
            data["power_factor"] = round(pf_raw / 1000.0, 3)

    return data


INVERTER_SENSORS: List[Dict[str, Any]] = [
    {
        "key": "ac_power",
        "name": "AC Power",
        "device_class": "power",
        "state_class": "measurement",
        "unit_of_measurement": "W",
        "icon": "mdi:solar-power",
    },
    {
        "key": "energy_daily",
        "name": "Daily Energy",
        "device_class": "energy",
        "state_class": "total_increasing",
        "unit_of_measurement": "kWh",
        "icon": "mdi:solar-power-variant",
    },
    {
        "key": "energy_total",
        "name": "Total Energy",
        "device_class": "energy",
        "state_class": "total_increasing",
        "unit_of_measurement": "kWh",
        "icon": "mdi:counter",
    },
    {
        "key": "pv1_voltage",
        "name": "PV1 Voltage",
        "device_class": "voltage",
        "state_class": "measurement",
        "unit_of_measurement": "V",
    },
    {
        "key": "pv1_current",
        "name": "PV1 Current",
        "device_class": "current",
        "state_class": "measurement",
        "unit_of_measurement": "A",
    },
    {
        "key": "pv1_power",
        "name": "PV1 Power",
        "device_class": "power",
        "state_class": "measurement",
        "unit_of_measurement": "W",
    },
    {
        "key": "pv2_voltage",
        "name": "PV2 Voltage",
        "device_class": "voltage",
        "state_class": "measurement",
        "unit_of_measurement": "V",
    },
    {
        "key": "pv2_current",
        "name": "PV2 Current",
        "device_class": "current",
        "state_class": "measurement",
        "unit_of_measurement": "A",
    },
    {
        "key": "pv2_power",
        "name": "PV2 Power",
        "device_class": "power",
        "state_class": "measurement",
        "unit_of_measurement": "W",
    },
    {
        "key": "ac_voltage_l1",
        "name": "AC Voltage L1",
        "device_class": "voltage",
        "state_class": "measurement",
        "unit_of_measurement": "V",
    },
    {
        "key": "ac_current_l1",
        "name": "AC Current L1",
        "device_class": "current",
        "state_class": "measurement",
        "unit_of_measurement": "A",
    },
    {
        "key": "ac_voltage_l2",
        "name": "AC Voltage L2",
        "device_class": "voltage",
        "state_class": "measurement",
        "unit_of_measurement": "V",
    },
    {
        "key": "ac_current_l2",
        "name": "AC Current L2",
        "device_class": "current",
        "state_class": "measurement",
        "unit_of_measurement": "A",
    },
    {
        "key": "ac_voltage_l3",
        "name": "AC Voltage L3",
        "device_class": "voltage",
        "state_class": "measurement",
        "unit_of_measurement": "V",
    },
    {
        "key": "ac_current_l3",
        "name": "AC Current L3",
        "device_class": "current",
        "state_class": "measurement",
        "unit_of_measurement": "A",
    },
    {
        "key": "ac_frequency",
        "name": "AC Frequency",
        "device_class": "frequency",
        "state_class": "measurement",
        "unit_of_measurement": "Hz",
    },
    {
        "key": "inverter_temperature",
        "name": "Inverter Temperature",
        "device_class": "temperature",
        "state_class": "measurement",
        "unit_of_measurement": "°C",
    },
    {
        "key": "module_temperature",
        "name": "Module Temperature",
        "device_class": "temperature",
        "state_class": "measurement",
        "unit_of_measurement": "°C",
    },
    {
        "key": "power_factor",
        "name": "Power Factor",
        "device_class": "power_factor",
        "state_class": "measurement",
    },
    {
        "key": "last_update",
        "name": "Last Update",
        "device_class": "timestamp",
        "entity_category": "diagnostic",
    },
]

LOGGER_SENSORS: List[Dict[str, Any]] = [
    {"key": "ip", "name": "IP Address", "icon": "mdi:ip-network", "entity_category": "diagnostic"},
    {"key": "wifi_ssid", "name": "Wi-Fi SSID", "icon": "mdi:wifi", "entity_category": "diagnostic"},
    {"key": "firmware", "name": "Firmware", "icon": "mdi:chip", "entity_category": "diagnostic"},
    {
        "key": "last_update",
        "name": "Last Update",
        "device_class": "timestamp",
        "entity_category": "diagnostic",
    },
]


class AforeCollector:
    def __init__(self) -> None:
        proto = os.getenv("LISTEN_PROTOCOL", "tcp").strip().lower()
        if proto not in ("tcp", "udp"):
            LOG.warning("Unsupported LISTEN_PROTOCOL '%s', falling back to 'tcp'", proto)
            proto = "tcp"
        self.listen_protocol = proto
        self.listen_port = int(os.getenv("LISTEN_PORT", "10000"))
        self.prefix = os.getenv("MQTT_TOPIC_PREFIX", "afore").strip("/")
        self.discovery_prefix = os.getenv("MQTT_DISCOVERY_PREFIX", "homeassistant").strip("/")
        self.inverter_name = os.getenv("INVERTER_NAME", "Afore Inverter").strip() or "Afore Inverter"
        self.inverter_model = os.getenv("INVERTER_MODEL", "BNTxxxKTL (T4)").strip() or "BNTxxxKTL (T4)"
        self.offline_timeout = int(os.getenv("OFFLINE_TIMEOUT_SECONDS", "600"))
        self.logger_auto_restart = env_bool("LOGGER_AUTO_RESTART", False)
        self.logger_host = (
            os.getenv("LOGGER_HOST", "")
            .strip()
            .removeprefix("http://")
            .removeprefix("https://")
            .rstrip("/")
        )
        self.logger_username = os.getenv("LOGGER_USERNAME", "").strip() or "admin"
        self.logger_password = os.getenv("LOGGER_PASSWORD", "") or "admin"
        self.logger_restart_cooldown = max(300, int(os.getenv("LOGGER_RESTART_COOLDOWN_SECONDS", "900")))
        self.logger_check_interval = 120.0
        self.log_raw = env_bool("LOG_RAW_FRAMES", False)

        self.mqtt_host = os.environ["MQTT_HOST"]
        self.mqtt_port = int(os.getenv("MQTT_PORT", "1883"))
        self.mqtt_user = os.getenv("MQTT_USERNAME", "")
        self.mqtt_pass = os.getenv("MQTT_PASSWORD", "")

        self.bridge_status_topic = f"{self.prefix}/bridge/status"

        self.started_at: float = time.monotonic()
        self.last_inverter_seen: float = 0.0
        self.last_v5_frame_seen: float = 0.0
        self.last_logger_check: float = 0.0
        self.last_logger_restart_attempt: float = 0.0
        self.is_offline_published: bool = False

        if self.logger_auto_restart:
            if self.logger_host:
                LOG.info(
                    "LSW-3 auto-restart enabled for %s (cooldown=%ds)",
                    self.logger_host,
                    self.logger_restart_cooldown,
                )
            else:
                LOG.warning("LOGGER_AUTO_RESTART is enabled but LOGGER_HOST is empty — auto-restart disabled")
        self.logger_sn: Optional[str] = None
        self.inverter_sn: Optional[str] = None
        self.logger_state: Dict[str, Any] = {}
        self.inverter_state: Dict[str, Any] = {}
        self.discovery_published_logger: bool = False
        self.discovery_published_inverter: bool = False

        if hasattr(mqtt, "CallbackAPIVersion"):
            self.mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="afore_data_collector")
        else:
            self.mqtt_client = mqtt.Client(client_id="afore_data_collector")

        if self.mqtt_user:
            self.mqtt_client.username_pw_set(self.mqtt_user, self.mqtt_pass)

        self.mqtt_client.will_set(self.bridge_status_topic, "offline", qos=1, retain=True)
        self.mqtt_client.on_connect = self._on_mqtt_connect
        self.mqtt_client.on_disconnect = self._on_mqtt_disconnect
        self.mqtt_client.on_message = self._on_mqtt_message
        self.mqtt_client.reconnect_delay_set(min_delay=2, max_delay=30)

    def _on_mqtt_connect(self, client, userdata, flags, reason_code, properties=None):
        LOG.info("Connected to MQTT broker %s:%d (code: %s)", self.mqtt_host, self.mqtt_port, reason_code)
        client.publish(self.bridge_status_topic, "online", qos=1, retain=True)
        client.subscribe(f"{self.discovery_prefix}/status", qos=1)
        self._republish_all_discovery()

    def _on_mqtt_disconnect(self, client, userdata, *args):
        LOG.warning("Disconnected from MQTT broker, reconnecting automatically...")

    def _on_mqtt_message(self, client, userdata, msg):
        if msg.topic == f"{self.discovery_prefix}/status":
            payload = msg.payload.decode("utf-8", errors="ignore").strip().lower()
            if payload == "online":
                LOG.info("Home Assistant reported online — republishing MQTT Discovery configs")
                self._republish_all_discovery()

    def pub_raw(self, topic: str, payload: Any, retain: bool = True) -> None:
        msg = json.dumps(payload, ensure_ascii=False) if isinstance(payload, (dict, list)) else str(payload)
        res = self.mqtt_client.publish(topic, msg, qos=1, retain=retain)
        if res.rc != mqtt.MQTT_ERR_SUCCESS:
            LOG.warning("Failed to publish MQTT message to %s (rc=%s)", topic, res.rc)

    def _logger_state_topic(self, sn: str) -> str:
        return f"{self.prefix}/logger/{sn}/state"

    def _inverter_state_topic(self, sn: str) -> str:
        return f"{self.prefix}/inverter/{sn}/state"

    def _origin_block(self) -> Dict[str, str]:
        return {
            "name": "Afore data collector",
            "sw_version": "1.3.3",
        }

    def _logger_device_block(self, sn: str) -> Dict[str, Any]:
        dev: Dict[str, Any] = {
            "identifiers": [f"afore_logger_{sn}"],
            "name": "Afore LSW-3",
            "manufacturer": "Afore",
            "model": "LSW-3",
            "serial_number": sn,
        }
        if self.logger_state.get("firmware"):
            dev["sw_version"] = self.logger_state["firmware"]
        if self.logger_state.get("mac"):
            dev["connections"] = [["mac", self.logger_state["mac"]]]
        return dev

    def _inverter_device_block(self, sn: str) -> Dict[str, Any]:
        dev: Dict[str, Any] = {
            "identifiers": [f"afore_inverter_{sn}"],
            "name": self.inverter_name,
            "manufacturer": "Afore",
            "model": self.inverter_model,
            "serial_number": sn,
        }
        if self.inverter_state.get("firmware"):
            dev["sw_version"] = self.inverter_state["firmware"]
        if self.logger_sn:
            dev["via_device"] = f"afore_logger_{self.logger_sn}"
        return dev

    def publish_logger_discovery(self, sn: str) -> None:
        device = self._logger_device_block(sn)
        state_topic = self._logger_state_topic(sn)
        origin = self._origin_block()
        availability = [{"topic": self.bridge_status_topic}]

        self.pub_raw(
            f"{self.discovery_prefix}/binary_sensor/afore_logger_{sn}/connectivity/config",
            {
                "name": "Connectivity",
                "unique_id": f"afore_logger_{sn}_connectivity",
                "state_topic": state_topic,
                "value_template": "{{ value_json.online }}",
                "payload_on": "ON",
                "payload_off": "OFF",
                "device_class": "connectivity",
                "entity_category": "diagnostic",
                "availability": availability,
                "device": device,
                "origin": origin,
            },
            retain=True,
        )

        for spec in LOGGER_SENSORS:
            key = spec["key"]
            cfg: Dict[str, Any] = {
                "name": spec["name"],
                "unique_id": f"afore_logger_{sn}_{key}",
                "state_topic": state_topic,
                "value_template": f"{{{{ value_json.{key} if value_json.{key} is defined else None }}}}",
                "availability": availability,
                "device": device,
                "origin": origin,
            }
            for opt in ("device_class", "icon", "entity_category"):
                if opt in spec:
                    cfg[opt] = spec[opt]
            self.pub_raw(
                f"{self.discovery_prefix}/sensor/afore_logger_{sn}/{key}/config",
                cfg,
                retain=True,
            )

        self.discovery_published_logger = True
        LOG.info("Published MQTT Discovery config for logger Afore LSW-3 (SN=%s)", sn)

    def publish_inverter_discovery(self, sn: str) -> None:
        device = self._inverter_device_block(sn)
        state_topic = self._inverter_state_topic(sn)
        origin = self._origin_block()
        availability = [{"topic": self.bridge_status_topic}]

        self.pub_raw(
            f"{self.discovery_prefix}/binary_sensor/afore_inverter_{sn}/connectivity/config",
            {
                "name": "Operating Status",
                "unique_id": f"afore_inverter_{sn}_connectivity",
                "state_topic": state_topic,
                "value_template": "{{ value_json.online }}",
                "payload_on": "ON",
                "payload_off": "OFF",
                "device_class": "connectivity",
                "availability": availability,
                "device": device,
                "origin": origin,
            },
            retain=True,
        )

        for spec in INVERTER_SENSORS:
            key = spec["key"]
            cfg: Dict[str, Any] = {
                "name": spec["name"],
                "unique_id": f"afore_inverter_{sn}_{key}",
                "state_topic": state_topic,
                "value_template": (
                    f"{{{{ value_json.{key} if value_json.{key} is defined "
                    f"and value_json.{key} is not none else None }}}}"
                ),
                "availability": availability,
                "device": device,
                "origin": origin,
            }
            for opt in ("device_class", "state_class", "unit_of_measurement", "icon", "entity_category"):
                if opt in spec:
                    cfg[opt] = spec[opt]
            self.pub_raw(
                f"{self.discovery_prefix}/sensor/afore_inverter_{sn}/{key}/config",
                cfg,
                retain=True,
            )

        self.discovery_published_inverter = True
        LOG.info("Published MQTT Discovery config for inverter %s (SN=%s)", self.inverter_name, sn)

    def _republish_all_discovery(self) -> None:
        if self.logger_sn:
            self.publish_logger_discovery(self.logger_sn)
            if self.logger_state:
                self.pub_raw(self._logger_state_topic(self.logger_sn), self.logger_state, retain=True)
        if self.inverter_sn:
            self.publish_inverter_discovery(self.inverter_sn)
            if self.inverter_state:
                self.pub_raw(self._inverter_state_topic(self.inverter_sn), self.inverter_state, retain=True)

    def handle_logger_handshake(self, logger_sn: int, payload: bytes) -> None:
        sn = str(logger_sn)
        self.logger_sn = sn
        self.logger_state.update(decode_handshake_0x4110(logger_sn, payload))
        self.publish_logger_discovery(sn)
        self.pub_raw(self._logger_state_topic(sn), self.logger_state, retain=True)
        LOG.info("LSW-3 handshake SN=%s (FW=%s)", sn, self.logger_state.get("firmware"))

    def handle_inverter_data(self, logger_sn: int, parsed: Dict[str, Any]) -> None:
        self.last_inverter_seen = time.monotonic()
        self.is_offline_published = False

        lsn = str(logger_sn)
        if self.logger_sn != lsn or not self.discovery_published_logger:
            self.logger_sn = lsn
            self.logger_state.setdefault("logger_sn", lsn)
            self.logger_state["online"] = "ON"
            self.logger_state["last_update"] = datetime.now(timezone.utc).isoformat()
            self.publish_logger_discovery(lsn)
            self.pub_raw(self._logger_state_topic(lsn), self.logger_state, retain=True)

        inv_sn = parsed.get("inverter_sn") or f"LSW3_{lsn}"
        need_disc = (self.inverter_sn != inv_sn) or (not self.discovery_published_inverter)
        if parsed.get("firmware") and parsed.get("firmware") != self.inverter_state.get("firmware"):
            need_disc = True

        self.inverter_sn = inv_sn
        if parsed.get("energy_total", 0) <= 0 and self.inverter_state.get("energy_total"):
            parsed["energy_total"] = self.inverter_state["energy_total"]

        self.inverter_state.update(parsed)

        if need_disc:
            self.publish_inverter_discovery(inv_sn)

        self.pub_raw(self._inverter_state_topic(inv_sn), self.inverter_state, retain=True)
        LOG.info(
            "Inverter data [%s]: power=%s W, daily=%s kWh, total=%s kWh, PV1=%sV/%sA, PV2=%sV/%sA, temp=%s°C",
            inv_sn,
            parsed["ac_power"],
            parsed["energy_daily"],
            parsed["energy_total"],
            parsed["pv1_voltage"],
            parsed["pv1_current"],
            parsed["pv2_voltage"],
            parsed["pv2_current"],
            parsed["inverter_temperature"],
        )

    def publish_offline(self) -> None:
        if self.is_offline_published:
            return
        self.is_offline_published = True
        now_iso = datetime.now(timezone.utc).isoformat()

        if self.logger_sn and self.logger_state:
            self.logger_state["online"] = "OFF"
            self.pub_raw(self._logger_state_topic(self.logger_sn), self.logger_state, retain=True)

        if self.inverter_sn and self.inverter_state:
            offline_state = dict(self.inverter_state)
            offline_state.update(
                {
                    "online": "OFF",
                    "ac_power": 0,
                    "pv1_voltage": 0.0,
                    "pv1_current": 0.0,
                    "pv1_power": 0.0,
                    "pv2_voltage": 0.0,
                    "pv2_current": 0.0,
                    "pv2_power": 0.0,
                    "ac_current_l1": 0.0,
                    "ac_current_l2": 0.0,
                    "ac_current_l3": 0.0,
                    "ac_voltage_l1": None,
                    "ac_voltage_l2": None,
                    "ac_voltage_l3": None,
                    "ac_frequency": None,
                    "inverter_temperature": None,
                    "module_temperature": None,
                    "power_factor": None,
                    "last_update": now_iso,
                }
            )
            self.inverter_state = offline_state
            self.pub_raw(self._inverter_state_topic(self.inverter_sn), self.inverter_state, retain=True)

        LOG.info(
            "No frames from LSW-3 for %ds -> marked Offline (power=0 W, energy counters preserved)",
            self.offline_timeout,
        )

    def _logger_auth_header(self) -> str:
        """Build HTTP Basic Auth header value for the LSW-3 web interface."""
        creds = f"{self.logger_username}:{self.logger_password}".encode("utf-8")
        return "Basic " + base64.b64encode(creds).decode("ascii")

    def _parse_logger_host_port(self) -> Tuple[str, int]:
        """Parse logger_host into (host, port), defaulting to HTTP port 80."""
        if ":" in self.logger_host and not self.logger_host.endswith("]"):
            host_part, port_part = self.logger_host.rsplit(":", 1)
            if port_part.isdigit():
                return host_part.strip("[]"), int(port_part)
        return self.logger_host.strip("[]"), 80

    def _send_single_packet_post(
        self,
        host: str,
        port: int,
        path: str,
        body: bytes,
        headers: Dict[str, str],
        timeout: float = 10.0,
    ) -> int:
        """Send an HTTP/1.1 POST request in one socket.sendall() call for embedded lwIP servers."""
        host_header = f"{host}:{port}" if port != 80 else host
        header_lines = [
            f"POST {path} HTTP/1.1",
            f"Host: {host_header}",
        ]
        if "Authorization" in headers:
            header_lines.append(f"Authorization: {headers['Authorization']}")
        header_lines.extend(
            [
                "User-Agent: afore-data-collector/1.3.2",
                "Accept: */*",
            ]
        )
        for k, v in headers.items():
            if k != "Authorization":
                header_lines.append(f"{k}: {v}")
        header_lines.append(f"Content-Length: {len(body)}")

        raw_req = ("\r\n".join(header_lines) + "\r\n\r\n").encode("ascii") + body
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.sendall(raw_req)
            buf = bytearray()
            header_end = -1
            content_length: Optional[int] = None
            while True:
                try:
                    chunk = sock.recv(4096)
                except (TimeoutError, OSError):
                    if buf:
                        break
                    raise
                if not chunk:
                    break
                buf.extend(chunk)
                if header_end == -1:
                    idx = buf.find(b"\r\n\r\n")
                    if idx != -1:
                        header_end = idx + 4
                        cl_match = re.search(rb"(?im)^Content-Length:\s*(\d+)\r?$", buf[:idx])
                        if cl_match:
                            content_length = int(cl_match.group(1))
                if header_end != -1 and content_length is not None and len(buf) >= header_end + content_length:
                    break
        resp = bytes(buf)
        if not resp:
            raise OSError("Empty response (logger rebooted immediately)")
        status_line = resp.split(b"\r\n", 1)[0].decode("ascii", errors="ignore")
        parts = status_line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            return int(parts[1])
        raise OSError(f"Invalid HTTP status line: {status_line!r}")

    def _check_and_restart_logger_sync(self, stale_seconds: int) -> str:
        """Poll LSW-3 status.html and trigger HTTP restart if online with Server B down."""
        auth = self._logger_auth_header()
        status_url = f"http://{self.logger_host}/status.html"
        get_req = urllib.request.Request(status_url, headers={"Authorization": auth}, method="GET")
        try:
            with urllib.request.urlopen(get_req, timeout=5) as resp:
                html = resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                LOG.warning("LSW-3 HTTP auth failed (401 Unauthorized) for %s", self.logger_host)
                self.last_logger_restart_attempt = time.monotonic()
                return "auth_error"
            LOG.warning("LSW-3 status check HTTP error (%d) for %s", exc.code, self.logger_host)
            return "http_error"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            LOG.debug("LSW-3 HTTP unreachable at %s (%s)", self.logger_host, exc)
            return "unreachable"

        match = re.search(r'var\s+status_b\s*=\s*"([^"]*)"', html)
        if not match:
            LOG.warning("LSW-3 status.html from %s did not contain status_b", self.logger_host)
            return "unknown_status"

        status_b = match.group(1)
        if status_b == "1":
            LOG.info("LSW-3 %s reports status_b=1 (connected), skipping restart", self.logger_host)
            return "connected"

        LOG.warning(
            "LSW-3 %s is online with status_b=%s after %ds without V5 frames — sending HTTP restart",
            self.logger_host,
            status_b,
            stale_seconds,
        )
        self.last_logger_restart_attempt = time.monotonic()

        host, port = self._parse_logger_host_port()
        try:
            status_code = self._send_single_packet_post(
                host=host,
                port=port,
                path="/success.html",
                body=b"HF_PROCESS_CMD=RESTART",
                headers={
                    "Authorization": auth,
                    "Origin": f"http://{self.logger_host}",
                    "Referer": f"http://{self.logger_host}/restart.html",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                timeout=10.0,
            )
            if 200 <= status_code < 300:
                LOG.info("LSW-3 restart accepted (HTTP %d)", status_code)
                return "restarted"
            LOG.warning("LSW-3 restart HTTP error (%d) from %s", status_code, self.logger_host)
            return "restart_http_error"
        except (TimeoutError, OSError) as exc:
            LOG.info("LSW-3 restart command sent (connection closed/timed out during reboot: %s)", exc)
            return "restarted"

    async def watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(30)
            now = time.monotonic()
            if self.last_inverter_seen > 0 and (now - self.last_inverter_seen) > self.offline_timeout:
                self.publish_offline()

            last_activity = self.last_v5_frame_seen if self.last_v5_frame_seen > 0 else self.started_at
            stale_seconds = int(now - last_activity)
            if self.logger_auto_restart and self.logger_host and stale_seconds > self.offline_timeout:
                cooldown_ok = (
                    self.last_logger_restart_attempt == 0.0
                    or (now - self.last_logger_restart_attempt) >= self.logger_restart_cooldown
                )
                if (now - self.last_logger_check) >= self.logger_check_interval and cooldown_ok:
                    self.last_logger_check = now
                    await asyncio.to_thread(self._check_and_restart_logger_sync, stale_seconds)

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        LOG.info("TCP connection from %s", peer)
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if hasattr(socket, "TCP_KEEPIDLE"):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 60)
                if hasattr(socket, "TCP_KEEPINTVL"):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 30)
                if hasattr(socket, "TCP_KEEPCNT"):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 5)
            except OSError as exc:
                LOG.debug("Failed to enable TCP keepalive for %s: %s", peer, exc)
        buf = bytearray()
        try:
            while True:
                data = await asyncio.wait_for(reader.read(4096), timeout=660.0)
                if not data:
                    LOG.info("TCP connection closed by %s", peer)
                    break
                buf.extend(data)
                while len(buf) >= 13:
                    idx = buf.find(b"\xA5")
                    if idx == -1:
                        buf.clear()
                        break
                    if idx > 0:
                        del buf[:idx]
                    if len(buf) < 13:
                        break
                    plen, ctrl = struct.unpack("<HH", buf[1:5])
                    total_len = 1 + 10 + plen + 2
                    if len(buf) < total_len:
                        break
                    frame = bytes(buf[:total_len])
                    del buf[:total_len]

                    ack = self.process_v5_frame(frame)
                    if ack:
                        writer.write(ack)
                        await writer.drain()
        except asyncio.TimeoutError:
            LOG.info("Idle timeout for %s (closing socket)", peer)
        except (ConnectionResetError, BrokenPipeError):
            LOG.info("TCP connection reset by %s", peer)
        except Exception as exc:
            LOG.exception("Connection error for %s: %s", peer, exc)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    def process_v5_frame(self, frame: bytes) -> Optional[bytes]:
        """Validate, log, and dispatch a single V5 frame; return ACK bytes if requested."""
        if len(frame) < 13 or frame[-1] != 0x15:
            LOG.warning("Invalid V5 frame trailer (0x%02x), skipping", frame[-1] if frame else 0)
            return None

        plen, ctrl = struct.unpack("<HH", frame[1:5])
        seq_bytes = frame[5:7]
        logger_sn = struct.unpack("<I", frame[7:11])[0]
        payload = frame[11:-2]

        if self.log_raw:
            LOG.info(
                "RAW ctrl=0x%04x seq=%s sn=%d plen=%d payload=%s",
                ctrl,
                seq_bytes.hex(),
                logger_sn,
                plen,
                payload.hex(),
            )

        ack = build_v5_ack(ctrl, seq_bytes, logger_sn, payload) if (ctrl & 0xF000) == 0x4000 else None

        if ctrl == 0x4110:
            self.last_v5_frame_seen = time.monotonic()
            self.handle_logger_handshake(logger_sn, payload)
        elif ctrl == 0x4210:
            if len(payload) >= 80:
                self.last_v5_frame_seen = time.monotonic()
            parsed = decode_afore_t4_0x4210(payload)
            if parsed is not None:
                self.handle_inverter_data(logger_sn, parsed)
        elif ctrl == 0x4710:
            self.last_v5_frame_seen = time.monotonic()
            if self.logger_sn:
                self.logger_state["online"] = "ON"
                self.logger_state["last_update"] = datetime.now(timezone.utc).isoformat()
                self.pub_raw(self._logger_state_topic(self.logger_sn), self.logger_state, retain=True)

        return ack

    async def run(self) -> None:
        self.mqtt_client.connect_async(self.mqtt_host, self.mqtt_port, keepalive=60)
        self.mqtt_client.loop_start()

        loop = asyncio.get_running_loop()
        server: Optional[asyncio.AbstractServer] = None
        udp_transport: Optional[asyncio.DatagramTransport] = None

        if self.listen_protocol == "udp":
            udp_transport, _ = await loop.create_datagram_endpoint(
                lambda: V5UDPProtocol(self),
                local_addr=("0.0.0.0", self.listen_port),
            )
            LOG.info("Listening for LSW-3 (Server B) V5 frames on UDP 0.0.0.0:%d", self.listen_port)
        else:
            server = await asyncio.start_server(self.handle_client, "0.0.0.0", self.listen_port)
            LOG.info("Listening for LSW-3 (Server B) V5 frames on TCP 0.0.0.0:%d", self.listen_port)

        watchdog = asyncio.create_task(self.watchdog_loop())
        stop_event = asyncio.Event()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

        await stop_event.wait()
        LOG.info("Stopping Afore data collector...")
        watchdog.cancel()
        if udp_transport is not None:
            udp_transport.close()
        if server is not None:
            server.close()
            await server.wait_closed()
        self.mqtt_client.publish(self.bridge_status_topic, "offline", qos=1, retain=True)
        self.mqtt_client.loop_stop()
        self.mqtt_client.disconnect()


class V5UDPProtocol(asyncio.DatagramProtocol):
    """UDP datagram handler forwarding V5 frames from LSW-3 to AforeCollector."""

    def __init__(self, collector: AforeCollector) -> None:
        self.collector = collector
        self.transport: Optional[asyncio.DatagramTransport] = None
        self.seen_peers: set[str] = set()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: Tuple[str, int]) -> None:
        if addr[0] not in self.seen_peers:
            self.seen_peers.add(addr[0])
            LOG.info("UDP datagrams received from %s", addr)

        pos = 0
        while pos + 13 <= len(data):
            idx = data.find(b"\xA5", pos)
            if idx == -1 or idx + 13 > len(data):
                break
            plen = struct.unpack("<H", data[idx + 1 : idx + 3])[0]
            total_len = 1 + 10 + plen + 2
            if idx + total_len > len(data):
                LOG.warning("Truncated UDP V5 datagram from %s (%d bytes)", addr, len(data))
                break
            frame = data[idx : idx + total_len]
            pos = idx + total_len
            ack = self.collector.process_v5_frame(frame)
            if ack and self.transport is not None:
                self.transport.sendto(ack, addr)

    def error_received(self, exc: Exception) -> None:
        LOG.warning("UDP socket error: %s", exc)


if __name__ == "__main__":
    asyncio.run(AforeCollector().run())
